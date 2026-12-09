"""CLI developer experience: errors, version, guided init, doctor, key recovery, export, restore, uninstall.

Every test runs with a temporary HOME, an empty PATH and an in-memory fake keyring, so the
real ~/.alfredo, the real OS keyring and the real client configs are never touched.
"""

from __future__ import annotations

import json
import os
import stat
import tomllib
from pathlib import Path

import keyring
import pytest
from keyring.errors import NoKeyringError, PasswordDeleteError
from typer.testing import CliRunner

from alfredo import __version__, agent_setup, security
from alfredo.cli import app
from alfredo.config import AlfredoConfig
from alfredo.security import clear_hitl_cache
from alfredo.service import MemoryService

KEY = "test-secret-master-key-12345"
UV = "/fake/bin/uv"
POSIX = os.name != "nt"
runner = CliRunner()


def _flat(text: str) -> str:
    """Collapse whitespace: Rich wraps long lines (temp paths) at the terminal width."""
    return " ".join(text.split())


@pytest.fixture()
def fake_keyring(monkeypatch: pytest.MonkeyPatch) -> dict:
    store: dict[tuple[str, str], str] = {}

    def delete(service: str, account: str) -> None:
        if (service, account) not in store:
            raise PasswordDeleteError("absent")
        del store[(service, account)]

    monkeypatch.setattr(keyring, "get_password", lambda s, a: store.get((s, a)))
    monkeypatch.setattr(keyring, "set_password", lambda s, a, v: store.__setitem__((s, a), v))
    monkeypatch.setattr(keyring, "delete_password", delete)
    return store


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_keyring: dict) -> dict:
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    alfredo_home = home / ".alfredo"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("ALFREDO_HOME", str(alfredo_home))
    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    monkeypatch.setenv("ALFREDO_DB_KEY", KEY)
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "deny")
    for name in ("CODEX_HOME", "ALFREDO_KEY_FILE", "ALFREDO_BACKUP_DIR", "ALFREDO_DEBUG",
                 "ALFREDO_EMBEDDING_PROVIDER", "ALFREDO_EMBEDDING_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    clear_hitl_cache()
    return {"home": home, "alfredo_home": alfredo_home, "keyring": fake_keyring, "tmp": tmp_path}


def _svc(env: dict) -> MemoryService:
    return MemoryService(config=AlfredoConfig(home_dir=env["alfredo_home"], embedding_backend="hash"), db_key=KEY)


def _unreachable_lmstudio(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALFREDO_EMBEDDING_BACKEND", raising=False)
    monkeypatch.setenv("ALFREDO_EMBEDDING_PROVIDER", "lmstudio")
    monkeypatch.setenv("ALFREDO_EMBEDDING_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("ALFREDO_EMBEDDING_DIMENSIONS", "512")


# ----------------------------------------------------------------------
# 1-3: errors, no false success, version
# ----------------------------------------------------------------------
def test_version_flag() -> None:
    res = runner.invoke(app, ["--version"])
    assert res.exit_code == 0
    assert res.output.strip() == f"alfredo {__version__}"


def test_reindex_fails_with_friendly_message_when_provider_unreachable(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _svc(env)
    _unreachable_lmstudio(monkeypatch)
    res = runner.invoke(app, ["reindex", "--yes"])
    assert res.exit_code == 1
    assert "Embedding provider unavailable" in _flat(res.output)
    assert "lms server start" in _flat(res.output)
    assert "alfredo embeddings set" in _flat(res.output)
    assert "Traceback" not in _flat(res.output)


def test_debug_flag_shows_traceback(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _svc(env)
    _unreachable_lmstudio(monkeypatch)
    res = runner.invoke(app, ["--debug", "reindex", "--yes"])
    assert res.exit_code == 1
    assert "Traceback" in _flat(res.output)
    monkeypatch.setenv("ALFREDO_DEBUG", "1")
    res = runner.invoke(app, ["reindex", "--yes"])
    assert "Traceback" in _flat(res.output)


def test_wrong_key_is_reported_as_wrong_key(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _svc(env)
    monkeypatch.setenv("ALFREDO_DB_KEY", "another-key-entirely")
    res = runner.invoke(app, ["status"])
    assert res.exit_code == 1
    assert "wrong key or not an Alfredo database" in _flat(res.output)
    assert "Traceback" not in _flat(res.output)


def test_missing_keyring_backend_is_friendly(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALFREDO_DB_KEY")

    def boom(*_a, **_k):
        raise NoKeyringError("No recommended backend was available.")

    monkeypatch.setattr(keyring, "get_password", boom)
    res = runner.invoke(app, ["status"])
    assert res.exit_code == 1
    assert "No usable OS credential store" in _flat(res.output)
    assert "alfredo key import" in _flat(res.output)


def test_backup_dir_oserror_is_friendly(env: dict) -> None:
    _svc(env)
    blocker = env["tmp"] / "a-file"
    blocker.write_text("x")
    res = runner.invoke(app, ["backup", "--cloud-dir", str(blocker / "sub")])
    assert res.exit_code == 1
    assert "File system error" in _flat(res.output)
    assert "Traceback" not in _flat(res.output)


def test_backup_cloud_without_default_folder_explains_and_fails(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    import alfredo.config as config_module

    monkeypatch.setattr(config_module, "default_cloud_backup_dir", lambda: None)
    _svc(env)
    res = runner.invoke(app, ["backup", "--cloud"])
    assert res.exit_code == 1
    assert "ALFREDO_BACKUP_DIR" in _flat(res.output)
    assert "--cloud-dir" in _flat(res.output)
    assert "Local encrypted backup" in _flat(res.output)


def test_init_reports_embeddings_not_ready(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _unreachable_lmstudio(monkeypatch)
    res = runner.invoke(app, ["init", "--no-interactive"])
    assert res.exit_code == 0, res.output
    assert "Initialized, embeddings NOT ready" in _flat(res.output)
    assert "Alfredo initialized" not in _flat(res.output)
    assert "lms server start" in _flat(res.output)


def test_init_ready_with_working_provider(env: dict) -> None:
    res = runner.invoke(app, ["init", "--no-interactive"])
    assert res.exit_code == 0, res.output
    assert "Alfredo initialized" in _flat(res.output)


def test_deprecated_backend_env_warns_outside_test_mode(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALFREDO_TEST_MODE")
    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "lmstudio")
    res = runner.invoke(app, ["config"])
    assert "ALFREDO_EMBEDDING_BACKEND=lmstudio is deprecated" in _flat(res.output)
    monkeypatch.setenv("ALFREDO_TEST_MODE", "1")
    res = runner.invoke(app, ["config"])
    assert "is deprecated" not in _flat(res.output)


# ----------------------------------------------------------------------
# 4: guided init
# ----------------------------------------------------------------------
def test_init_flags_validate_language_and_circles(env: dict) -> None:
    bad = runner.invoke(app, ["init", "--no-interactive", "--conversation-lang", "english"])
    assert bad.exit_code != 0
    assert "ISO 639-1" in bad.output
    bad = runner.invoke(app, ["init", "--no-interactive", "--circles", "pro,Bad Name"])
    assert bad.exit_code != 0
    ok = runner.invoke(app, ["init", "--no-interactive", "--circles", "pro, family,pro"])
    assert ok.exit_code == 0, ok.output
    data = tomllib.loads((env["alfredo_home"] / "config.toml").read_text(encoding="utf-8"))
    assert data["circles"] == ["pro", "family"]


def test_init_guided_flow(env: dict) -> None:
    answers = "\n".join(
        [
            "Alice",  # name
            "english",  # invalid language, asked again
            "fr",  # conversation language
            "",  # storage language (keep en)
            "pro, family, health",  # circles
            "travel",  # default circle: not a circle, asked again
            "family",  # default circle
            "pro",  # remote circles (web chats)
            "skip",  # embeddings: keep current
        ]
    ) + "\n"
    res = runner.invoke(app, ["init", "--interactive"], input=answers)
    assert res.exit_code == 0, res.output
    assert "not a 2-letter ISO 639-1 code" in _flat(res.output)
    assert "Keep the current embedding settings" in _flat(res.output)
    data = tomllib.loads((env["alfredo_home"] / "config.toml").read_text(encoding="utf-8"))
    assert data["user_name"] == "Alice"
    assert data["conversation_lang"] == "fr"
    assert data["storage_lang"] == "en"
    assert data["circles"] == ["pro", "family", "health"]
    assert data["default_circle"] == "family"
    assert data["remote_circles"] == ["pro"]
    assert "unknown circle 'travel'" in _flat(res.output)
    assert "No AI client detected" in _flat(res.output)


def test_init_guided_embedding_choice_runs_set_and_test(env: dict) -> None:
    res = runner.invoke(app, ["init", "--interactive"], input="\n\n\n\n\n\n2\n\n")
    assert res.exit_code == 0, res.output
    saved = json.loads((env["alfredo_home"] / "embeddings.json").read_text(encoding="utf-8"))
    assert saved["provider"] == "ollama"
    assert "Testing the embedding provider" in _flat(res.output)


def test_init_guided_remote_provider_needs_explicit_opt_in(env: dict) -> None:
    # openai (3), keep default model, do not store the key, then decline the privacy warning.
    res = runner.invoke(app, ["init", "--interactive"], input="\n\n\n\n\n\n3\n\nn\nn\n")
    assert res.exit_code == 0, res.output
    assert "Privacy warning" in _flat(res.output)
    assert "Remote provider declined" in _flat(res.output)
    assert not (env["alfredo_home"] / "embeddings.json").exists()


def test_init_remote_provider_flag_requires_allow_remote(env: dict) -> None:
    res = runner.invoke(app, ["init", "--no-interactive", "--embeddings", "openai"])
    assert res.exit_code == 2
    assert "--allow-remote" in _flat(res.output)
    res = runner.invoke(app, ["init", "--no-interactive", "--embeddings", "cohere"])
    assert res.exit_code != 0


def test_init_offers_key_backup_and_detected_clients(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALFREDO_DB_KEY")
    (env["home"] / ".lmstudio").mkdir()
    key_out = env["tmp"] / "key.txt"
    answers = "\n".join(["", "", "", "", "", "", "skip", "y", str(key_out), "n"]) + "\n"
    res = runner.invoke(app, ["init", "--interactive"], input=answers)
    assert res.exit_code == 0, res.output
    stored = env["keyring"][(security.KEYCHAIN_SERVICE, security.KEYCHAIN_ACCOUNT)]
    assert key_out.read_text(encoding="utf-8").strip() == stored
    if POSIX:
        assert stat.S_IMODE(key_out.stat().st_mode) == 0o600
    assert "Detected clients: lmstudio" in _flat(res.output)
    assert not (env["home"] / ".lmstudio" / "mcp.json").exists()


# ----------------------------------------------------------------------
# 5: doctor
# ----------------------------------------------------------------------
def test_doctor_healthy_install_exits_zero(env: dict) -> None:
    svc = _svc(env)
    svc.add_fact(content="Alice likes tea.", circle="friends", profile_name="full", agent_name="t")
    res = runner.invoke(app, ["doctor"])
    assert res.exit_code == 0, res.output
    for name in ("sqlcipher", "master key", "database", "schema", "embeddings", "audit chain", "clients"):
        assert name in _flat(res.output)
    assert "FAIL" not in _flat(res.output)


def test_doctor_fails_on_wrong_key(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _svc(env)
    monkeypatch.setenv("ALFREDO_DB_KEY", "not-the-right-key")
    res = runner.invoke(app, ["doctor"])
    assert res.exit_code == 1
    assert "wrong key" in _flat(res.output)
    assert "fix:" in _flat(res.output)


def test_doctor_flags_client_with_missing_uv(env: dict) -> None:
    from alfredo.doctor import FAIL, run_checks

    _svc(env)
    agent_setup.setup_agents(["codex"], skills=False, uv_path=UV, home=env["home"], environ={})
    checks = run_checks(AlfredoConfig(home_dir=env["alfredo_home"]), home=env["home"], which=lambda _n: None)
    codex = next(c for c in checks if c.name == "client codex")
    assert codex.status == FAIL
    assert "command not found" in codex.detail
    assert "setup-agent --agent codex" in codex.fix


def test_doctor_invalid_config_toml(env: dict) -> None:
    from alfredo.doctor import FAIL, run_checks

    env["alfredo_home"].mkdir(parents=True)
    (env["alfredo_home"] / "config.toml").write_text('circles = "not a list"\n', encoding="utf-8")
    checks = run_checks(AlfredoConfig(home_dir=env["alfredo_home"]), home=env["home"], which=lambda _n: None)
    cfg_check = next(c for c in checks if c.name == "config.toml")
    assert cfg_check.status == FAIL


# ----------------------------------------------------------------------
# 6: key recovery
# ----------------------------------------------------------------------
@pytest.mark.skipif(not POSIX, reason="POSIX permission bits")
def test_key_file_requires_private_permissions(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    key_file = env["tmp"] / "k"
    key_file.write_text("file-key\n", encoding="utf-8")
    key_file.chmod(0o644)
    monkeypatch.delenv("ALFREDO_DB_KEY")
    monkeypatch.setenv("ALFREDO_KEY_FILE", str(key_file))
    with pytest.raises(security.KeyFileError, match="chmod 600"):
        security.get_or_create_db_key()
    key_file.chmod(0o600)
    assert security.get_or_create_db_key() == "file-key"
    assert env["keyring"] == {}  # a key file never creates a keyring entry


def test_key_precedence_env_then_file_then_keyring(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    key_file = env["tmp"] / "k"
    key_file.write_text("file-key", encoding="utf-8")
    key_file.chmod(0o600)
    env["keyring"][(security.KEYCHAIN_SERVICE, security.KEYCHAIN_ACCOUNT)] = "ring-key"
    monkeypatch.setenv("ALFREDO_KEY_FILE", str(key_file))
    assert security.read_db_key() == KEY
    monkeypatch.delenv("ALFREDO_DB_KEY")
    assert security.read_db_key() == "file-key"
    monkeypatch.delenv("ALFREDO_KEY_FILE")
    assert security.read_db_key() == "ring-key"


def test_key_export_requires_typed_confirmation(env: dict) -> None:
    bad = runner.invoke(app, ["key", "export"], input="yes\n")
    assert bad.exit_code == 1
    assert KEY not in bad.output
    ok = runner.invoke(app, ["key", "export"], input="export my key\n")
    assert ok.exit_code == 0
    assert KEY in ok.output
    out = env["tmp"] / "backup-key.txt"
    res = runner.invoke(app, ["key", "export", "--out", str(out)], input="export my key\n")
    assert res.exit_code == 0, res.output
    assert out.read_text(encoding="utf-8").strip() == KEY
    if POSIX:
        assert stat.S_IMODE(out.stat().st_mode) == 0o600
    again = runner.invoke(app, ["key", "export", "--out", str(out)], input="export my key\n")
    assert again.exit_code == 1


def test_key_import_validates_against_database(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _svc(env)
    monkeypatch.delenv("ALFREDO_DB_KEY")
    ring = env["keyring"]
    res = runner.invoke(app, ["key", "import"], input="wrong-key\n")
    assert res.exit_code == 1
    assert "does not open" in _flat(res.output)
    assert ring == {}
    res = runner.invoke(app, ["key", "import"], input=KEY + "\n")
    assert res.exit_code == 0, res.output
    assert ring[(security.KEYCHAIN_SERVICE, security.KEYCHAIN_ACCOUNT)] == KEY
    # A different key already stored is only replaced after confirmation.
    ring[(security.KEYCHAIN_SERVICE, security.KEYCHAIN_ACCOUNT)] = "older"
    res = runner.invoke(app, ["key", "import"], input=KEY + "\n")
    assert res.exit_code == 1
    assert ring[(security.KEYCHAIN_SERVICE, security.KEYCHAIN_ACCOUNT)] == "older"
    res = runner.invoke(app, ["key", "import", "--yes"], input=KEY + "\n")
    assert res.exit_code == 0
    assert ring[(security.KEYCHAIN_SERVICE, security.KEYCHAIN_ACCOUNT)] == KEY


def test_key_import_without_database_needs_force(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALFREDO_DB_KEY")
    res = runner.invoke(app, ["key", "import"], input="k\n")
    assert res.exit_code == 1
    res = runner.invoke(app, ["key", "import", "--force"], input="k\n")
    assert res.exit_code == 0
    assert env["keyring"][(security.KEYCHAIN_SERVICE, security.KEYCHAIN_ACCOUNT)] == "k"


# ----------------------------------------------------------------------
# 7: export and restore
# ----------------------------------------------------------------------
def _seed(svc: MemoryService) -> dict:
    ent = svc.upsert_entity(name="Bob", entity_type="person", circle="friends",
                            profile_name="full", agent_name="t", summary="A friend.")
    old = svc.add_fact(content="Bob lives in Springfield.", title="Home", entity_id=ent["id"],
                       circle="friends", profile_name="full", agent_name="t")
    svc.supersede_fact(old_fact_id=old["id"], new_content="Bob lives in Shelbyville.",
                       profile_name="full", agent_name="t")
    svc.add_fact(content="Work badge code 1234.", circle="pro", sensitivity="secret",
                 profile_name="ui", agent_name="t")
    svc.log_episode(title="Lunch", content="Lunch with Bob.", circle="journal",
                    profile_name="full", agent_name="t")
    return ent


def test_export_json_and_markdown(env: dict) -> None:
    _seed(_svc(env))
    res = runner.invoke(app, ["export", "--format", "json"])
    assert res.exit_code == 0, res.output
    assert "PLAINTEXT" in _flat(res.output)
    payload = res.output[res.output.index("{"):]
    data = json.loads(payload)
    contents = {f["content"] for f in data["facts"]}
    assert "Bob lives in Springfield." in contents  # history included by default in JSON
    assert "Work badge code 1234." not in contents  # secret excluded by default
    assert data["entities"][0]["circles"] == ["friends"]

    out = env["tmp"] / "export.md"
    res = runner.invoke(app, ["export", "--format", "markdown", "--out", str(out), "--include-secret"])
    assert res.exit_code == 0, res.output
    md = out.read_text(encoding="utf-8")
    assert "## friends" in md and "### Bob (person)" in md
    assert "Shelbyville" in md and "Springfield" not in md  # no history by default in Markdown
    assert "Work badge code 1234." in md
    assert "## journal" in md and "Lunch with Bob." in md
    if POSIX:
        assert stat.S_IMODE(out.stat().st_mode) == 0o600

    out2 = env["tmp"] / "export-history.md"
    res = runner.invoke(app, ["export", "-f", "markdown", "-o", str(out2), "--history"])
    assert "superseded" in out2.read_text(encoding="utf-8")


def test_export_respects_profile_scope(env: dict) -> None:
    _seed(_svc(env))
    res = runner.invoke(app, ["export", "--profile", "work"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output[res.output.index("{"):])
    assert data["entities"] == []
    assert all(f["circle"] in ("pro", "identity", "contacts") for f in data["facts"])
    assert runner.invoke(app, ["export", "--format", "csv"]).exit_code != 0


def test_restore_replaces_database_and_keeps_previous(env: dict) -> None:
    svc = _svc(env)
    svc.add_fact(content="Before backup.", circle="friends", profile_name="full", agent_name="t")
    backup = Path(svc.create_backup()["local_backup"])
    svc.add_fact(content="After backup.", circle="friends", profile_name="full", agent_name="t")

    res = runner.invoke(app, ["restore", str(backup)], input="n\n")
    assert res.exit_code == 1
    res = runner.invoke(app, ["restore", str(backup), "--yes"])
    assert res.exit_code == 0, res.output
    assert "Previous database saved" in _flat(res.output)
    with _svc(env).db.session() as conn:
        contents = {r[0] for r in conn.execute("SELECT content FROM facts")}
    assert contents == {"Before backup."}
    previous = list((env["alfredo_home"] / "backups").glob("alfredo-pre-restore-*.db"))
    assert len(previous) == 1


def test_restore_refuses_backup_with_wrong_key(env: dict) -> None:
    svc = _svc(env)
    backup = Path(svc.create_backup()["local_backup"])
    key_file = env["tmp"] / "other.key"
    key_file.write_text("some-other-key", encoding="utf-8")
    key_file.chmod(0o600)
    res = runner.invoke(app, ["restore", str(backup), "--key-file", str(key_file), "--yes"])
    assert res.exit_code == 1
    assert "wrong key or not an Alfredo database" in _flat(res.output)


# ----------------------------------------------------------------------
# 8: uninstall
# ----------------------------------------------------------------------
def _install_everything(env: dict) -> None:
    home = env["home"]
    (home / ".lmstudio").mkdir()
    (home / ".lmstudio" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8"
    )
    codex = home / ".codex" / "config.toml"
    codex.parent.mkdir()
    codex.write_text('model = "gpt-5"\n', encoding="utf-8")
    agent_setup.setup_agents(["codex", "lmstudio"], uv_path=UV, home=home, environ={})


def test_uninstall_dry_run_then_apply(env: dict) -> None:
    _install_everything(env)
    home = env["home"]
    codex = home / ".codex" / "config.toml"
    lm = home / ".lmstudio" / "mcp.json"
    skill = home / ".agents" / "skills" / "alfredo-listen"
    assert skill.exists() or skill.is_symlink()

    dry = runner.invoke(app, ["uninstall"])
    assert dry.exit_code == 0, dry.output
    assert "Dry run" in dry.output
    assert "mcp_servers.alfredo" in dry.output
    assert "alfredo" in tomllib.loads(codex.read_text(encoding="utf-8"))["mcp_servers"]

    res = runner.invoke(app, ["uninstall", "--yes"])
    assert res.exit_code == 0, res.output
    data = tomllib.loads(codex.read_text(encoding="utf-8"))
    assert data == {"model": "gpt-5"}
    assert json.loads(lm.read_text(encoding="utf-8")) == {"mcpServers": {"other": {"command": "x"}}}
    assert not skill.exists() and not skill.is_symlink()
    assert runner.invoke(app, ["uninstall"]).output.strip() == "Nothing to remove."


def test_uninstall_purge_deletes_keys_and_data(env: dict) -> None:
    _svc(env)
    ring = env["keyring"]
    ring[(security.KEYCHAIN_SERVICE, security.KEYCHAIN_ACCOUNT)] = "k"
    ring[("alfredo.remote", "mcp-bearer-token")] = "t"
    ring[("unrelated", "entry")] = "keep"
    dry = runner.invoke(app, ["uninstall", "--purge"])
    assert dry.exit_code == 0
    assert "cannot be undone" in dry.output
    assert env["alfredo_home"].exists()
    res = runner.invoke(app, ["uninstall", "--purge", "--yes"])
    assert res.exit_code == 0, res.output
    assert not env["alfredo_home"].exists()
    assert ring == {("unrelated", "entry"): "keep"}


# ----------------------------------------------------------------------
# 9: setup-agent never forwards test-only or secret settings
# ----------------------------------------------------------------------
def test_setup_agent_forwards_key_file_path_but_never_test_switches(env: dict) -> None:
    environ = {
        "ALFREDO_HOME": "/tmp/alfredo-home",
        "ALFREDO_KEY_FILE": "/secure/alfredo.key",
        "ALFREDO_EMBEDDING_BACKEND": "hash",
        "ALFREDO_EMBEDDING_PROVIDER": "hash",
        "ALFREDO_TEST_MODE": "1",
        "ALFREDO_HITL_AUTO": "approve",
        "ALFREDO_DB_KEY": "do-not-leak",
    }
    agent_setup.setup_agents(["codex"], skills=False, uv_path=UV, home=env["home"], environ=environ)
    text = (env["home"] / ".codex" / "config.toml").read_text(encoding="utf-8")
    server = tomllib.loads(text)["mcp_servers"]["alfredo"]
    assert server["env_vars"] == ["ALFREDO_HOME", "ALFREDO_KEY_FILE"]
    for leaked in ("BACKEND", "TEST_MODE", "HITL_AUTO", "DB_KEY", "do-not-leak", "PROVIDER"):
        assert leaked not in text
    assert agent_setup.forwarded_env({**environ, "ALFREDO_EMBEDDING_PROVIDER": "ollama"}) == {
        "ALFREDO_HOME": "/tmp/alfredo-home",
        "ALFREDO_EMBEDDING_PROVIDER": "ollama",
        "ALFREDO_KEY_FILE": "/secure/alfredo.key",
    }


def test_detect_clients(env: dict) -> None:
    home = env["home"]
    assert agent_setup.detect_clients(home, which=lambda _n: None, environ={}) == []
    (home / ".lmstudio").mkdir()
    found = agent_setup.detect_clients(home, which=lambda n: "/bin/claude" if n == "claude" else None, environ={})
    assert found == ["claude", "lmstudio"]


def test_none_provider_offered_only_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    from alfredo import cli
    from alfredo import embedding_providers as ep

    values = [v for v, _ in cli.embedding_choices()]
    assert values[0] == "lmstudio" and values[-1] == "skip"
    assert ("none" in values) == ("none" in ep.PROVIDERS)
    monkeypatch.setitem(ep.PROVIDERS, "none", ep.PROVIDERS["hash"])
    assert "none" in [v for v, _ in cli.embedding_choices()]


# ----------------------------------------------------------------------
# 9: integration with the data model (personal circle, profiles, migrations)
# ----------------------------------------------------------------------
def _set_user_version(path: Path, version: int) -> None:
    from alfredo.db import AlfredoDB

    conn = AlfredoDB(path, KEY).connect()
    try:
        conn.execute(f"PRAGMA user_version = {int(version)}")
        conn.commit()
    finally:
        conn.close()


def test_init_flags_default_and_remote_circles(env: dict) -> None:
    res = runner.invoke(app, [
        "init", "--no-interactive", "--embeddings", "none", "--circles", "pro,perso,health",
        "--default-circle", "perso", "--remote-circles", "pro",
    ])
    assert res.exit_code == 0, res.output
    data = tomllib.loads((env["alfredo_home"] / "config.toml").read_text(encoding="utf-8"))
    assert data["circles"] == ["pro", "personal", "health"]
    assert data["default_circle"] == "personal"
    assert data["remote_circles"] == ["pro"]
    saved = json.loads((env["alfredo_home"] / "embeddings.json").read_text(encoding="utf-8"))
    assert saved["provider"] == "none"

    bad = runner.invoke(app, ["init", "--no-interactive", "--default-circle", "travel"])
    assert bad.exit_code != 0
    bad = runner.invoke(app, ["init", "--no-interactive", "--remote-circles", "travel"])
    assert bad.exit_code != 0

    # Dropping the default circle falls back to the first circle; remote_circles follow.
    res = runner.invoke(app, ["init", "--no-interactive", "--circles", "health"])
    assert res.exit_code == 0, res.output
    data = tomllib.loads((env["alfredo_home"] / "config.toml").read_text(encoding="utf-8"))
    assert "default_circle" not in data and "remote_circles" not in data


def test_doctor_schema_versions(env: dict) -> None:
    from alfredo.db import SCHEMA_VERSION
    from alfredo.doctor import FAIL, WARN, run_checks

    _svc(env)
    db_path = env["alfredo_home"] / "alfredo.db"
    cfg = AlfredoConfig(home_dir=env["alfredo_home"])
    _set_user_version(db_path, SCHEMA_VERSION - 1)
    schema = next(c for c in run_checks(cfg, home=env["home"]) if c.name == "schema")
    assert schema.status == WARN
    assert "pending" in schema.detail and "backup" in schema.fix

    _set_user_version(db_path, SCHEMA_VERSION + 1)
    schema = next(c for c in run_checks(cfg, home=env["home"]) if c.name == "schema")
    assert schema.status == FAIL
    assert "newer" in schema.detail


def test_doctor_settings_legacy_circle_profiles_and_remote_token(env: dict) -> None:
    from alfredo import remote
    from alfredo.doctor import WARN, run_checks

    env["alfredo_home"].mkdir(parents=True)
    (env["alfredo_home"] / "config.toml").write_text(
        'circles = ["pro", "perso"]\n\n[profiles.coach]\ncircles = ["perso"]\n', encoding="utf-8"
    )
    cfg = AlfredoConfig(home_dir=env["alfredo_home"])
    checks = {c.name: c for c in run_checks(cfg, home=env["home"])}
    legacy = checks["legacy circle names"]
    assert legacy.status == WARN
    assert "profiles.coach.circles" in legacy.detail and "'perso' with 'personal'" in legacy.fix
    assert "coach" in checks["profiles"].detail
    assert "remote circles" not in checks  # no remote token: nothing to say

    env["keyring"][(remote.TOKEN_SERVICE, remote.TOKEN_ACCOUNT)] = "tok"
    checks = {c.name: c for c in run_checks(cfg, home=env["home"])}
    assert checks["remote circles"].status == WARN


def test_export_uses_configured_profiles(env: dict) -> None:
    env["alfredo_home"].mkdir(parents=True)
    (env["alfredo_home"] / "config.toml").write_text(
        'circles = ["friends", "pro", "journal"]\n\n[profiles.buddies]\ncircles = ["friends"]\n',
        encoding="utf-8",
    )
    svc = _svc(env)
    svc.add_fact(content="Bob likes chess.", circle="friends", profile_name="full", agent_name="t")
    svc.add_fact(content="Quarterly review.", circle="pro", profile_name="full", agent_name="t")
    res = runner.invoke(app, ["export", "--profile", "buddies"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output[res.output.index("{"):])
    assert {f["content"] for f in data["facts"]} == {"Bob likes chess."}
    assert runner.invoke(app, ["export", "--profile", "nope"]).exit_code != 0


def test_restore_older_backup_migrates_on_next_open(env: dict) -> None:
    from alfredo.db import SCHEMA_VERSION

    svc = _svc(env)
    svc.add_fact(content="Old fact.", circle="friends", profile_name="full", agent_name="t")
    backup = Path(svc.create_backup()["local_backup"])
    _set_user_version(backup, SCHEMA_VERSION - 1)
    res = runner.invoke(app, ["restore", str(backup), "--yes"])
    assert res.exit_code == 0, res.output
    assert f"schema v{SCHEMA_VERSION - 1}" in _flat(res.output)
    assert "pre-migration backup" in _flat(res.output)
    reopened = _svc(env)
    assert reopened.schema_migration["applied"] == [SCHEMA_VERSION]
    assert reopened.schema_migration["backup"]

    _set_user_version(backup, SCHEMA_VERSION + 1)
    res = runner.invoke(app, ["restore", str(backup), "--yes"])
    assert res.exit_code == 1
    assert "newer than this Alfredo" in _flat(res.output)


def test_newer_schema_is_refused_with_friendly_error(env: dict) -> None:
    from alfredo.db import SCHEMA_VERSION, SchemaTooNewError

    _svc(env)
    db_path = env["alfredo_home"] / "alfredo.db"
    _set_user_version(db_path, SCHEMA_VERSION + 1)
    with pytest.raises(SchemaTooNewError):
        _svc(env)
    res = runner.invoke(app, ["status"])
    assert res.exit_code == 1
    assert "newer Alfredo" in _flat(res.output) and "Upgrade Alfredo" in _flat(res.output)
    assert "Traceback" not in _flat(res.output)
