"""Tests for chat-app setup (JSON configs), MCP tool annotations, and opt-in remote access."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from alfredo import agent_setup, remote
from alfredo.agent_setup import merge_mcp_json, setup_agents
from alfredo.config import AlfredoConfig, get_profile
from alfredo.mcp_server import TOOL_ANNOTATIONS, create_mcp_server
from alfredo.security import clear_hitl_cache
from alfredo.service import MemoryService, PermissionDeniedError

UV = "/fake/bin/uv"
DB_KEY = "test-secret-master-key-12345"


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    return fake_home


@pytest.fixture()
def fake_keyring(monkeypatch: pytest.MonkeyPatch) -> dict:
    store: dict = {}
    monkeypatch.setattr(remote.keyring, "get_password", lambda s, a: store.get((s, a)))
    monkeypatch.setattr(remote.keyring, "set_password", lambda s, a, v: store.__setitem__((s, a), v))
    return store


@pytest.fixture()
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AlfredoConfig:
    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    monkeypatch.setenv("ALFREDO_DB_KEY", DB_KEY)
    monkeypatch.setenv("ALFREDO_HITL_AUTO", "approve")  # remote must deny even when approval is automatic
    clear_hitl_cache()
    return AlfredoConfig(home_dir=tmp_path / ".alfredo", embedding_backend="hash")


# ----------------------------------------------------------------------
# Chat apps: JSON merges
# ----------------------------------------------------------------------
def test_merge_mcp_json_keeps_other_servers_and_keys() -> None:
    existing = json.dumps({"globalShortcut": "Ctrl+Space", "mcpServers": {"other": {"command": "x"}}})
    merged = json.loads(merge_mcp_json(existing, "alfredo", {"command": UV, "args": ["a"]}))
    assert merged["globalShortcut"] == "Ctrl+Space"
    assert merged["mcpServers"]["other"] == {"command": "x"}
    assert merged["mcpServers"]["alfredo"] == {"command": UV, "args": ["a"]}
    again = json.loads(merge_mcp_json(json.dumps(merged), "alfredo", {"command": UV, "args": ["b"]}))
    assert again["mcpServers"]["alfredo"]["args"] == ["b"]
    assert set(again["mcpServers"]) == {"other", "alfredo"}


@pytest.mark.parametrize("bad", ["not json", "[]", '{"mcpServers": []}'])
def test_merge_mcp_json_refuses_invalid(bad: str) -> None:
    with pytest.raises(ValueError):
        merge_mcp_json(bad, "alfredo", {"command": UV, "args": []})


def test_claude_desktop_merge_with_backup(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_setup, "current_os", lambda: "macos")
    path = home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"mcpServers": {"fs": {"command": "npx"}}, "theme": "dark"}), encoding="utf-8")

    report = setup_agents(["claude-desktop"], uv_path=UV, home=home, environ={"ALFREDO_HOME": "/data/a", "ALFREDO_DB_KEY": "nope"})
    data = json.loads(path.read_text(encoding="utf-8"))
    server = data["mcpServers"]["alfredo"]
    assert data["theme"] == "dark" and data["mcpServers"]["fs"] == {"command": "npx"}
    assert server["command"] == UV
    assert server["args"][-4:] == ["--profile", "personal", "--agent-name", "claude-desktop"]
    assert server["env"] == {"ALFREDO_HOME": "/data/a"}  # never secrets
    assert (path.parent / "claude_desktop_config.json.alfredo.bak").exists()
    assert not list(path.parent.glob("*.alfredo.tmp"))
    assert any(a.done and a.kind == "mcp" for a in report.actions)
    # No skills are installed for chat apps.
    assert not (home / ".claude").exists() and not (home / ".agents").exists()


def test_lmstudio_writes_only_when_installed(home: Path) -> None:
    report = setup_agents(["lmstudio"], uv_path=UV, home=home, environ={})
    assert not (home / ".lmstudio").exists()
    assert report.actions[0].kind == "info" and '"mcpServers"' in report.actions[0].description

    (home / ".lmstudio").mkdir()
    setup_agents(["lmstudio"], uv_path=UV, home=home, environ={})
    data = json.loads((home / ".lmstudio" / "mcp.json").read_text(encoding="utf-8"))
    assert data["mcpServers"]["alfredo"]["args"][-1] == "lmstudio"


def test_chat_app_dry_run_writes_nothing(home: Path) -> None:
    (home / ".lmstudio").mkdir()
    report = setup_agents(["lmstudio"], uv_path=UV, home=home, environ={}, dry_run=True)
    assert not (home / ".lmstudio" / "mcp.json").exists()
    assert "would merge" in report.actions[0].description


def test_anythingllm_path_and_merge(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_setup, "current_os", lambda: "linux")
    storage = home / ".config" / "anythingllm-desktop" / "storage"
    storage.mkdir(parents=True)
    setup_agents(["anythingllm"], uv_path=UV, home=home, environ={})
    data = json.loads((storage / "plugins" / "anythingllm_mcp_servers.json").read_text(encoding="utf-8"))
    assert data["mcpServers"]["alfredo"]["command"] == UV


def test_windows_paths_use_appdata(home: Path) -> None:
    env = {"APPDATA": r"C:\Users\alice\AppData\Roaming"}
    path = agent_setup.claude_desktop_config_path(home, "windows", env)
    assert path == Path(env["APPDATA"]) / "Claude" / "claude_desktop_config.json"
    assert agent_setup.claude_desktop_config_path(home, "linux", {}) is None


def test_jan_and_cherry_print_snippets(home: Path) -> None:
    report = setup_agents(["jan", "cherry"], uv_path=UV, home=home, environ={})
    jan, cherry = report.actions
    assert "Settings > MCP Servers" in jan.description and UV in jan.description
    assert '"mcpServers"' in cherry.description and "cherry-studio" in cherry.description
    assert not any(a.done for a in report.actions)


def test_fnm_multishell_uv_is_refused(home: Path) -> None:
    with pytest.raises(ValueError, match="fnm"):
        setup_agents(["lmstudio"], uv_path="/Users/x/.local/state/fnm_multishells/123/bin/uv", home=home, environ={})


def test_all_still_means_coding_agents_only() -> None:
    assert agent_setup.expand_agents("all") == ["codex", "claude", "agy"]


def test_cli_setup_agent_chat_app_dry_run(home: Path) -> None:
    from alfredo.cli import app

    (home / ".lmstudio").mkdir()
    result = CliRunner().invoke(app, ["setup-agent", "--agent", "lmstudio", "--dry-run", "--uv-path", UV])
    assert result.exit_code == 0, result.output
    assert not (home / ".lmstudio" / "mcp.json").exists()


# ----------------------------------------------------------------------
# Tool annotations
# ----------------------------------------------------------------------
def test_every_tool_has_annotations(cfg: AlfredoConfig) -> None:
    server = create_mcp_server(profile_name="personal", agent_name="t", config=cfg)

    async def tools() -> dict:
        from fastmcp import Client

        async with Client(server) as client:
            # Wire format (camelCase), as MCP clients receive it.
            return {
                t.name: t.annotations.model_dump(by_alias=True, exclude_none=True)
                for t in await client.list_tools()
            }

    found = asyncio.run(tools())
    assert set(found) == set(TOOL_ANNOTATIONS)
    for name in ("memory_search", "memory_get_core", "memory_get_entity", "memory_stats", "memory_get_profile"):
        assert found[name]["readOnlyHint"] is True
    assert found["memory_supersede_fact"]["destructiveHint"] is True
    assert found["memory_upsert_entity"]["idempotentHint"] is True
    assert found["memory_add_fact"]["readOnlyHint"] is False
    assert all(a["openWorldHint"] is False and a["title"] for a in found.values())


# ----------------------------------------------------------------------
# Remote transport, token, and remote profile
# ----------------------------------------------------------------------
def test_token_store_rotate_and_constant_time_verify(fake_keyring: dict) -> None:
    token = remote.get_or_create_token()
    assert len(token) >= 40 and remote.get_or_create_token() == token
    assert fake_keyring[(remote.TOKEN_SERVICE, remote.TOKEN_ACCOUNT)] == token
    new = remote.rotate_token()
    assert new != token and remote.load_token() == new
    verifier = remote.BearerTokenVerifier(new)
    assert asyncio.run(verifier.verify_token(new)).client_id == remote.token_id(new)
    assert asyncio.run(verifier.verify_token(token)) is None
    assert asyncio.run(verifier.verify_token("")) is None
    with pytest.raises(remote.RemoteSetupError):
        remote.BearerTokenVerifier("short")


@pytest.mark.parametrize(
    ("host", "auth", "profile", "allowed", "ok"),
    [
        ("127.0.0.1", "token", "remote", [], True),
        ("127.0.0.1", "none", "remote", [], True),
        ("0.0.0.0", "none", "remote", [], False),
        ("192.168.1.10", "none", "remote", [], False),
        ("127.0.0.1", "none", "remote", ["*.trycloudflare.com"], False),
        ("0.0.0.0", "token", "remote", [], True),
        ("127.0.0.1", "token", "personal", [], False),
    ],
)
def test_http_options_validation(host, auth, profile, allowed, ok) -> None:
    if ok:
        remote.validate_http_options(host=host, auth=auth, profile=profile, allowed_hosts=allowed)
    else:
        with pytest.raises(remote.RemoteSetupError):
            remote.validate_http_options(host=host, auth=auth, profile=profile, allowed_hosts=allowed)


def test_cli_http_refuses_missing_auth(fake_keyring: dict) -> None:
    from alfredo.cli import app

    result = CliRunner().invoke(app, ["mcp", "--transport", "http", "--host", "0.0.0.0"])
    assert result.exit_code == 1
    assert "without --auth token" in " ".join(result.output.split())
    result = CliRunner().invoke(app, ["mcp", "--transport", "http", "--allowed-host", "x.ts.net"])
    assert result.exit_code == 1


def test_http_app_requires_bearer_token(cfg: AlfredoConfig, fake_keyring: dict) -> None:
    from starlette.testclient import TestClient

    token = remote.get_or_create_token()
    verifier = remote.BearerTokenVerifier(token)
    server = create_mcp_server(
        profile_name="remote", agent_name="claude-ai", config=cfg,
        transport="http", auth=verifier, token_id=verifier.token_id,
    )
    app = server.http_app(path="/mcp")
    init = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
    }
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.post("/mcp", json=init, headers=headers).status_code == 401
        bad = {**headers, "Authorization": "Bearer " + "x" * 43}
        assert client.post("/mcp", json=init, headers=bad).status_code == 401
        good = {**headers, "Authorization": f"Bearer {token}"}
        assert client.post("/mcp", json=init, headers=good).status_code == 200


def test_probe_check_refuses_unauthenticated_server() -> None:
    open_server = remote.ProbeResult(True, 200, 200, 200)
    with pytest.raises(remote.RemoteSetupError, match="without a bearer token"):
        remote.check_probe(open_server, port=8765, public_host=None, allowed_host_hint="x")
    with pytest.raises(remote.RemoteSetupError, match="No Alfredo server"):
        remote.check_probe(remote.ProbeResult(False), port=8765, public_host=None, allowed_host_hint="x")
    with pytest.raises(remote.RemoteSetupError, match="--allowed-host"):
        remote.check_probe(remote.ProbeResult(True, 401, 406, 421), port=8765, public_host="a.ts.net", allowed_host_hint="a.ts.net")
    remote.check_probe(remote.ProbeResult(True, 401, 406, 406), port=8765, public_host="a.ts.net", allowed_host_hint="a.ts.net")


def test_tunnel_refuses_missing_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    from alfredo.cli import app

    monkeypatch.setattr(remote.shutil, "which", lambda name: None)
    result = CliRunner().invoke(app, ["tunnel", "--provider", "cloudflared"])
    assert result.exit_code == 1 and "not found on PATH" in " ".join(result.output.split())


def test_remote_profile_scope() -> None:
    profile = get_profile("remote")
    assert profile.max_sensitivity == "private" and not profile.interactive_hitl
    assert profile.can_write("log_episode") and profile.can_write("add_fact")
    assert not profile.can_write("supersede_fact") and not profile.can_write("upsert_entity")


def _allow_remote_circles(cfg: AlfredoConfig, circles: list[str]) -> None:
    from alfredo.user_settings import UserSettings, write_user_settings

    write_user_settings(UserSettings(remote_circles=circles), cfg)


def test_remote_profile_denies_sensitive_and_hitl(cfg: AlfredoConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_remote_circles(cfg, ["personal", "journal"])
    svc = MemoryService(config=cfg, db_key=DB_KEY)
    secret_fact = svc.add_fact(content="Alice's bank PIN hint", circle="finance", sensitivity="sensitive", profile_name="full")
    svc.upsert_entity(name="Dr Bob", entity_type="person", circle="health", sensitivity="sensitive", profile_name="full")
    ok = svc.add_fact(content="Alice likes tea", circle="personal", sensitivity="private", profile_name="remote", agent_name="r")
    assert ok["sensitivity"] == "private"
    svc.log_episode(title="Walk", content="Walked in Springfield", circle="journal", profile_name="remote", agent_name="r")

    with pytest.raises(PermissionDeniedError, match="include_sensitive=False"):
        svc.search(query="bank", profile_name="remote", include_sensitive=True)
    with pytest.raises(PermissionDeniedError):
        svc.add_fact(content="x", sensitivity="sensitive", profile_name="remote")
    with pytest.raises(PermissionDeniedError, match="not allowed"):
        svc.supersede_fact(old_fact_id=ok["id"], new_content="Alice likes coffee", profile_name="remote")
    with pytest.raises(PermissionDeniedError, match="not allowed"):
        svc.upsert_entity(name="Acme Corp", entity_type="org", circle="pro", profile_name="remote")
    with pytest.raises(PermissionDeniedError, match="not allowed"):
        svc.link_entities(from_entity_id="ent_x", to_entity_id="ent_y", relation_type="knows", profile_name="remote")
    with pytest.raises(ValueError):
        svc.add_fact(content="z", circle="not-a-configured-circle", profile_name="remote")
    assert svc.get_entity_context(name="Dr Bob", profile_name="remote") is None
    hits = svc.search(query="bank PIN", profile_name="remote")
    assert all(h.get("sensitivity") in ("public", "private") for h in hits)
    assert secret_fact["id"] not in {h.get("id") for h in hits}
    core = svc.get_core_memory(profile_name="remote")
    assert all(f["sensitivity"] in ("public", "private") for f in core["facts"])

    # A non-interactive profile that would need HITL is denied at once, never prompted,
    # even though ALFREDO_HITL_AUTO=approve would grant a local approval.
    calls: list = []
    monkeypatch.setattr("alfredo.service.request_hitl_decision", lambda **kw: calls.append(kw) or True)
    wide = dataclasses.replace(get_profile("personal"), name="remote-wide", interactive_hitl=False)
    monkeypatch.setitem(svc.profiles, "remote-wide", wide)
    with pytest.raises(PermissionDeniedError, match="nobody at the machine"):
        svc.get_entity_context(name="Dr Bob", profile_name="remote-wide")
    with pytest.raises(PermissionDeniedError, match="nobody at the machine"):
        svc.add_fact(content="y", circle="health", sensitivity="sensitive", profile_name="remote-wide")
    assert calls == []


def test_remote_mcp_server_hides_forbidden_writes_and_audits_transport(cfg: AlfredoConfig) -> None:
    from fastmcp import Client

    _allow_remote_circles(cfg, ["journal"])
    server = create_mcp_server(
        profile_name="remote", agent_name="claude-ai", config=cfg, transport="http", token_id="tok_abc"
    )

    async def run() -> set[str]:
        async with Client(server) as client:
            names = {t.name for t in await client.list_tools()}
            await client.call_tool("memory_log_episode", {"title": "t", "content": "Remote note", "circle": "journal"})
            return names

    names = asyncio.run(run())
    assert "memory_log_episode" in names and "memory_add_fact" in names
    assert not names & {"memory_supersede_fact", "memory_upsert_entity", "memory_link_entities"}
    svc = MemoryService(config=cfg, db_key=DB_KEY)
    with svc.db.session() as conn:
        agents = {row[0] for row in conn.execute("SELECT agent_name FROM audit_log")}
    assert "claude-ai [transport=http token=tok_abc]" in agents
    # The transport suffix is part of the hashed agent_name: the audit chain stays valid.
    assert svc.verify_audit_log()["ok"]


def test_mcp_server_refuses_studio_profile(cfg: AlfredoConfig) -> None:
    with pytest.raises(ValueError, match="reserved for Alfredo Studio"):
        create_mcp_server(profile_name="ui", config=cfg)
