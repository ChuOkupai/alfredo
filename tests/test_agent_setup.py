"""Tests for `alfredo setup-agent`: skills install, Codex config.toml merge, Claude Code CLI calls."""

from __future__ import annotations

import asyncio
import subprocess
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from alfredo import agent_setup
from alfredo.agent_setup import (
    install_skill,
    iter_skill_dirs,
    merge_codex_config,
    render_codex_block,
    setup_agents,
)

UV = "/fake/bin/uv"


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    return fake_home


def _read_toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_skills_have_portable_frontmatter() -> None:
    skills = iter_skill_dirs()
    assert {s.name for s in skills} >= {"alfredo-listen", "alfredo-dream"}
    for skill in skills:
        text = (skill / "SKILL.md").read_text(encoding="utf-8")
        assert text.startswith("---\n")
        front = text.split("---", 2)[1]
        fields = dict(line.split(":", 1) for line in front.strip().splitlines())
        name = fields["name"].strip()
        assert name == skill.name
        assert name.islower() and len(name) <= 64
        assert 0 < len(fields["description"].strip()) <= 1024
        # Agent-neutral: no hardcoded Claude-only tool identifiers as instructions.
        assert "AskUserQuestion`)" not in text
        assert "\u2014" not in text


def test_codex_setup_writes_config_and_skills(home: Path) -> None:
    report = setup_agents(["codex"], profile="work", uv_path=UV, home=home)
    cfg = _read_toml(home / ".codex" / "config.toml")
    server = cfg["mcp_servers"]["alfredo"]
    assert server["command"] == UV
    assert server["args"][-4:] == ["--profile", "work", "--agent-name", "codex"]
    assert server["args"][:2] == ["--directory", str(agent_setup.project_root())]
    assert server["startup_timeout_sec"] >= 30
    assert server["tool_timeout_sec"] >= 120
    for name in ("alfredo-listen", "alfredo-dream"):
        assert (home / ".agents" / "skills" / name / "SKILL.md").is_file()
    assert all(a.done for a in report.actions)


def test_codex_merge_preserves_other_entries_and_is_idempotent(home: Path) -> None:
    path = home / ".codex" / "config.toml"
    path.parent.mkdir(parents=True)
    original = (
        '# my settings\nmodel = "gpt-5.5"\n\n'
        "[mcp_servers.context7]\n"
        'command = "npx"\nargs = ["-y", "@upstash/context7-mcp"]\n\n'
        "[mcp_servers.alfredo]\n"
        'command = "old"\n\n'
        "[mcp_servers.alfredo.env]\n"
        'FOO = "bar"\n\n'
        "[profiles.fast]\n"
        'model = "gpt-5.5-mini"\n'
    )
    path.write_text(original, encoding="utf-8")

    for _ in range(2):
        setup_agents(["codex"], skills=False, uv_path=UV, home=home)

    text = path.read_text(encoding="utf-8")
    cfg = tomllib.loads(text)
    assert "# my settings" in text
    assert cfg["model"] == "gpt-5.5"
    assert cfg["profiles"]["fast"]["model"] == "gpt-5.5-mini"
    assert cfg["mcp_servers"]["context7"]["command"] == "npx"
    assert cfg["mcp_servers"]["alfredo"]["command"] == UV
    assert "env" not in cfg["mcp_servers"]["alfredo"]
    assert text.count("[mcp_servers.alfredo]") == 1
    assert text.count("Managed by `alfredo setup-agent") == 1
    assert (path.parent / "config.toml.alfredo.bak").is_file()


def test_codex_merge_refuses_invalid_or_inline_config() -> None:
    block = render_codex_block("alfredo", UV, ["run"])
    with pytest.raises(tomllib.TOMLDecodeError):
        merge_codex_config("not = [valid", "alfredo", block)
    with pytest.raises(ValueError):
        merge_codex_config('mcp_servers = { alfredo = { command = "x" } }\n', "alfredo", block)


def test_codex_block_escapes_windows_paths() -> None:
    block = render_codex_block(
        "alfredo", r"C:\Users\me\.local\bin\uv.exe", ["--directory", r"C:\code\alfredo"]
    )
    cfg = tomllib.loads(block)
    assert cfg["mcp_servers"]["alfredo"]["command"] == r"C:\Users\me\.local\bin\uv.exe"
    assert cfg["mcp_servers"]["alfredo"]["args"][1] == r"C:\code\alfredo"


def test_codex_home_env_is_respected(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex_home = home / "custom-codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    setup_agents(["codex"], skills=False, uv_path=UV, home=home)
    assert (codex_home / "config.toml").is_file()


def test_dry_run_writes_nothing(home: Path) -> None:
    report = setup_agents(["codex", "claude", "agy"], dry_run=True, uv_path=UV, home=home,
                          which=lambda _: "/usr/bin/claude")
    assert not (home / ".codex").exists()
    assert not (home / ".agents").exists()
    assert not (home / ".claude").exists()
    assert not any(a.done for a in report.actions)


def test_claude_setup_calls_cli_with_user_scope(home: Path) -> None:
    calls: list[list[str]] = []

    def runner(cmd):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    setup_agents(["claude"], profile="full", uv_path=UV, home=home, runner=runner,
                 which=lambda _: "/usr/local/bin/claude")
    assert calls[0] == ["/usr/local/bin/claude", "mcp", "remove", "--scope", "user", "alfredo"]
    add = calls[1]
    assert add[:7] == ["/usr/local/bin/claude", "mcp", "add", "--scope", "user", "--transport", "stdio"]
    assert add[7:10] == ["alfredo", "--", UV]
    assert add[-4:] == ["--profile", "full", "--agent-name", "claude-code"]
    assert (home / ".claude" / "skills" / "alfredo-listen" / "SKILL.md").is_file()


def test_claude_setup_without_cli_prints_manual_command(home: Path) -> None:
    report = setup_agents(["claude"], skills=False, uv_path=UV, home=home, which=lambda _: None)
    (mcp_action,) = [a for a in report.actions if a.kind == "mcp"]
    assert not mcp_action.done
    assert "claude mcp add --scope user" in mcp_action.description


def test_claude_cli_failure_raises(home: Path) -> None:
    def runner(cmd):
        rc = 1 if "add" in cmd else 0
        return subprocess.CompletedProcess(cmd, rc, "", "boom")

    with pytest.raises(RuntimeError, match="boom"):
        setup_agents(["claude"], skills=False, uv_path=UV, home=home, runner=runner,
                     which=lambda _: "claude")


def test_install_skill_copy_and_symlink_replace_existing(tmp_path: Path) -> None:
    src = iter_skill_dirs()[0]
    dest = tmp_path / "skills"
    copied = install_skill(src, dest, mode="copy")
    assert copied.is_dir() and not copied.is_symlink()
    with pytest.raises(agent_setup.SkillExistsError):
        install_skill(src, dest, mode="symlink")  # a real folder needs force
    try:
        linked = install_skill(src, dest, mode="symlink", force=True)
    except OSError:
        pytest.skip("symlinks not permitted on this platform")
    assert linked.is_symlink() and linked.resolve() == src.resolve()
    again = install_skill(src, dest, mode="copy")  # replacing a symlink needs no force
    assert not again.is_symlink() and (again / "SKILL.md").is_file()


def test_setup_agent_skips_existing_skill_folder_without_force(home: Path) -> None:
    skill = iter_skill_dirs()[0]
    target = home / ".agents" / "skills" / skill.name
    target.mkdir(parents=True)
    (target / "MY_EDITS.md").write_text("keep me", encoding="utf-8")
    report = setup_agents(["codex"], register_mcp=False, uv_path=UV, home=home)
    assert (target / "MY_EDITS.md").exists()
    assert any("skipped" in a.description and not a.done for a in report.actions)
    setup_agents(["codex"], register_mcp=False, uv_path=UV, home=home, force_skills=True)
    assert not (target / "MY_EDITS.md").exists()


def test_auto_mode_copies_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_setup, "_is_windows", lambda: True)
    target = install_skill(iter_skill_dirs()[0], tmp_path / "skills", mode="auto")
    assert target.is_dir() and not target.is_symlink()


def test_all_agents_share_agents_skills_dir_once(home: Path) -> None:
    report = setup_agents(["codex", "agy"], register_mcp=False, uv_path=UV, home=home)
    agy_skills = [a for a in report.actions if a.agent == "agy" and a.kind == "skill"]
    assert agy_skills and all("shared with a previous agent" in a.description for a in agy_skills)


def test_cli_setup_agent_dry_run(home: Path) -> None:
    from alfredo.cli import app

    result = CliRunner().invoke(app, ["setup-agent", "--agent", "codex", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "mcp_servers.alfredo" in result.output
    bad = CliRunner().invoke(app, ["setup-agent", "--agent", "cursor"])
    assert bad.exit_code != 0


def test_mcp_server_audits_codex_agent_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastmcp import Client

    from alfredo.config import AlfredoConfig
    from alfredo.mcp_server import create_mcp_server
    from alfredo.security import clear_hitl_cache

    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    monkeypatch.setenv("ALFREDO_DB_KEY", "test-secret-master-key-12345")
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "deny")
    clear_hitl_cache()
    cfg = AlfredoConfig(home_dir=tmp_path / ".alfredo", embedding_backend="hash")
    server = create_mcp_server(profile_name="work", agent_name="codex", config=cfg)

    async def run() -> None:
        async with Client(server) as client:
            await client.call_tool(
                "memory_log_episode",
                {"title": "Codex test", "content": "Set up Alfredo for Codex.", "circle": "pro"},
            )
            prompts = await client.list_prompts()
            assert {p.name for p in prompts} >= {"alfredo_listen", "alfredo_dream"}

    asyncio.run(run())

    from alfredo.service import MemoryService

    svc = MemoryService(config=cfg, db_key="test-secret-master-key-12345")
    with svc.db.session() as conn:
        agents = {row[0] for row in conn.execute("SELECT agent_name FROM audit_log")}
    assert "codex" in agents


def test_codex_block_forwards_alfredo_env_vars_but_never_secrets(home: Path) -> None:
    environ = {
        "ALFREDO_HOME": "/tmp/alfredo-home",
        "ALFREDO_LMSTUDIO_URL": "http://127.0.0.1:1234/v1",
        "ALFREDO_DB_KEY": "do-not-leak",
        "ALFREDO_HITL_AUTO": "approve",
    }
    setup_agents(["codex"], skills=False, uv_path=UV, home=home, environ=environ)
    text = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    server = tomllib.loads(text)["mcp_servers"]["alfredo"]
    assert server["env_vars"] == ["ALFREDO_HOME", "ALFREDO_LMSTUDIO_URL"]
    assert server["startup_timeout_sec"] == 30
    assert server["tool_timeout_sec"] == 600
    assert "ALFREDO_DB_KEY" not in text
    assert "do-not-leak" not in text
    assert "ALFREDO_HITL_AUTO" not in text
    assert "env" not in server


def test_codex_block_omits_env_vars_when_none_set(home: Path) -> None:
    setup_agents(["codex"], skills=False, uv_path=UV, home=home, environ={})
    server = _read_toml(home / ".codex" / "config.toml")["mcp_servers"]["alfredo"]
    assert "env_vars" not in server


def test_embedding_privacy_settings_are_forwarded(home: Path) -> None:
    environ = {
        "ALFREDO_EMBEDDING_PROMPT_PRESET": "gemma",
        "ALFREDO_EMBEDDING_ALLOW_REMOTE": "1",
        "ALFREDO_EMBEDDING_REMOTE_MAX_SENSITIVITY": "public",
        "ALFREDO_EMBEDDING_API_KEY": "sk-fictitious-do-not-leak",
        "ALFREDO_TEST_MODE": "1",
    }
    assert agent_setup.codex_env_vars(environ) == [
        "ALFREDO_EMBEDDING_PROMPT_PRESET",
        "ALFREDO_EMBEDDING_ALLOW_REMOTE",
        "ALFREDO_EMBEDDING_REMOTE_MAX_SENSITIVITY",
    ]
    env = agent_setup.forwarded_env(environ)
    assert "ALFREDO_EMBEDDING_API_KEY" not in env and "ALFREDO_TEST_MODE" not in env


def test_cli_setup_agent_accepts_configured_profile(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alfredo.cli import app

    alfredo_home = tmp_path / "alfredo-home"
    alfredo_home.mkdir()
    (alfredo_home / "config.toml").write_text(
        '[profiles.coach]\ncircles = ["health"]\nmax_sensitivity = "private"\n', encoding="utf-8"
    )
    monkeypatch.setenv("ALFREDO_HOME", str(alfredo_home))
    runner = CliRunner()
    ok = runner.invoke(
        app, ["setup-agent", "--agent", "codex", "--profile", "coach", "--dry-run", "--no-skills"]
    )
    assert ok.exit_code == 0, ok.output
    assert "coach" in ok.output
    for bad in ("ui", "nobody"):
        res = runner.invoke(app, ["setup-agent", "--agent", "codex", "--profile", bad, "--dry-run"])
        assert res.exit_code != 0, res.output
