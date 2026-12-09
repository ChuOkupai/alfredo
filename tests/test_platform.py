"""Tests for the cross-platform abstraction layer (macOS, Windows, Linux)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from alfredo import platform_support as ps
from alfredo import security
from alfredo.config import AlfredoConfig


@pytest.mark.parametrize(
    ("platform", "expected"),
    [("darwin", "macos"), ("win32", "windows"), ("linux", "linux"), ("freebsd14", "other")],
)
def test_current_os(monkeypatch: pytest.MonkeyPatch, platform: str, expected: str) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    assert ps.current_os() == expected


def test_approval_dispatches_to_native_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(ps, "_approve_macos", lambda *a: calls.append("macos") or True)
    monkeypatch.setattr(ps, "_approve_windows", lambda *a: calls.append("windows") or True)
    monkeypatch.setattr(ps, "_approve_linux", lambda *a: calls.append("linux") or False)

    for platform in ("darwin", "win32", "linux"):
        monkeypatch.setattr(sys, "platform", platform)
        ps.ask_user_approval("t", "m")
    assert calls == ["macos", "windows", "linux"]


def test_approval_denies_without_backend(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "platform", "freebsd14")
    assert ps.ask_user_approval("t", "m") is False
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout is reserved for MCP JSON-RPC
    assert "sensitive access denied" in captured.err
    assert "zenity" in captured.err and "--profile work" in captured.err
    assert "ALFREDO_HITL_AUTO" not in captured.err  # ignored outside test mode, never suggested


def test_linux_approval_needs_display(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert ps._approve_linux("t", "m", 5) is None
    assert ps.ask_user_approval("t", "m") is False


def test_linux_approval_uses_zenity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(ps.shutil, "which", lambda name: "/usr/bin/zenity" if name == "zenity" else None)
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ps.subprocess, "run", fake_run)
    assert ps._approve_linux("Title", "Message", 7) is True
    assert seen["cmd"][0] == "zenity"
    assert "--timeout=7" in seen["cmd"]

    monkeypatch.setattr(
        ps.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "")
    )
    assert ps._approve_linux("Title", "Message", 7) is False


def test_linux_approval_falls_back_to_kdialog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(ps.shutil, "which", lambda name: "/usr/bin/kdialog" if name == "kdialog" else None)
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ps.subprocess, "run", fake_run)
    assert ps._approve_linux("Title", "Message", 7) is True
    assert seen["cmd"][0] == "kdialog"


def test_macos_approval_parses_osascript(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["encoding"] = kwargs.get("encoding")
        return subprocess.CompletedProcess(cmd, 0, "button returned:Approve once\n", "")

    monkeypatch.setattr(ps.subprocess, "run", fake_run)
    assert ps._approve_macos("T", 'Say "hi"', 5) is True
    assert seen["cmd"][0] == "osascript"
    assert seen["encoding"] == "utf-8"
    assert '\\"hi\\"' in seen["cmd"][2]


@pytest.mark.skipif(sys.platform == "win32", reason="Would open a real MessageBox")
def test_windows_approval_without_user32_returns_none() -> None:
    # Off Windows, ctypes.WinDLL does not exist: the backend must report "unavailable".
    assert ps._approve_windows("t", "m", 1) is None


def test_hitl_uses_cross_platform_dialog_and_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALFREDO_HITL_AUTO", raising=False)
    security.clear_hitl_cache()
    answers = iter([True])
    calls: list[tuple] = []

    def fake_ask(title: str, message: str, **kwargs) -> bool:
        calls.append((title, message, kwargs.get("approve_label")))
        return next(answers)

    monkeypatch.setattr(security, "ask_user_approval", fake_ask)
    kwargs = dict(
        profile_name="personal",
        agent_name="claude-code",
        action="search",
        circle="finance",
        sensitivity="sensitive",
    )
    assert security.request_hitl_approval(**kwargs) is True
    assert security.request_hitl_approval(**kwargs) is True  # served from cache
    assert len(calls) == 1
    assert "circle=finance" in calls[0][1]
    assert calls[0][2] == "Approve (5 min)"  # label follows DEFAULT_HITL_TTL_SECONDS
    security.clear_hitl_cache()


def test_secret_approval_label_is_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALFREDO_HITL_AUTO", raising=False)
    security.clear_hitl_cache()
    labels: list[str] = []
    monkeypatch.setattr(
        security,
        "ask_user_approval",
        lambda t, m, **kw: labels.append(kw["approve_label"]) or True,
    )
    security.request_hitl_approval(
        profile_name="personal",
        agent_name="claude-code",
        action="search",
        circle="finance",
        sensitivity="secret",
    )
    assert labels == ["Approve once"]
    security.clear_hitl_cache()


def test_approval_label_matches_ttl() -> None:
    assert security.approval_label(security.DEFAULT_HITL_TTL_SECONDS) == "Approve (5 min)"
    assert security.approval_label(900) == "Approve (15 min)"
    assert security.approval_label(45) == "Approve (45 s)"
    assert security.approval_label(0) == "Approve once"
    assert security.approval_label(300, cacheable=False) == "Approve once"


def test_linux_dialog_uses_given_label(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(ps.shutil, "which", lambda name: "/usr/bin/zenity" if name == "zenity" else None)
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ps.subprocess, "run", fake_run)
    ps._approve_linux("T", "M", 5, "Approve (5 min)")
    assert "--ok-label=Approve (5 min)" in seen["cmd"]


@pytest.mark.skipif(sys.platform == "win32", reason="chmod modes are not meaningful on Windows")
def test_restrict_permissions_posix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    f = tmp_path / "secret.db"
    f.write_text("x", encoding="utf-8")
    f.chmod(0o644)
    ps.restrict_permissions(f)
    assert f.stat().st_mode & 0o777 == 0o600
    ps.restrict_permissions(tmp_path)
    assert tmp_path.stat().st_mode & 0o777 == 0o700


def test_restrict_permissions_is_noop_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "secret.db"
    f.write_text("x", encoding="utf-8")
    before = f.stat().st_mode
    monkeypatch.setattr(sys, "platform", "win32")
    ps.restrict_permissions(f)
    assert f.stat().st_mode == before
    ps.restrict_permissions(tmp_path / "missing")  # must not raise


def test_default_cloud_backup_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    mac = ps.default_cloud_backup_dir()
    assert mac is not None and "com~apple~CloudDocs" in mac.parts

    monkeypatch.setattr(sys, "platform", "win32")
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        monkeypatch.delenv(var, raising=False)
    assert ps.default_cloud_backup_dir() == Path.home() / "OneDrive" / "AlfredoBackups"
    monkeypatch.setenv("OneDriveCommercial", str(tmp_path / "OneDrive - Corp"))
    assert ps.default_cloud_backup_dir() == tmp_path / "OneDrive - Corp" / "AlfredoBackups"
    monkeypatch.setenv("OneDrive", str(tmp_path / "OneDrive"))
    assert ps.default_cloud_backup_dir() == tmp_path / "OneDrive" / "AlfredoBackups"

    monkeypatch.setattr(sys, "platform", "linux")
    assert ps.default_cloud_backup_dir() is None


def test_backup_dir_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    cfg = AlfredoConfig(home_dir=tmp_path / ".alfredo")
    monkeypatch.delenv("ALFREDO_BACKUP_DIR", raising=False)
    assert cfg.cloud_backup_dir is None
    monkeypatch.setenv("ALFREDO_BACKUP_DIR", str(tmp_path / "sync"))
    assert cfg.cloud_backup_dir == tmp_path / "sync"
    assert cfg.icloud_backup_dir == cfg.cloud_backup_dir


def test_missing_keyring_backend_gives_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from keyring.errors import NoKeyringError

    monkeypatch.delenv("ALFREDO_DB_KEY", raising=False)

    def boom(*_a, **_k):
        raise NoKeyringError("No recommended backend was available.")

    monkeypatch.setattr(security.keyring, "get_password", boom)
    with pytest.raises(security.KeyStoreUnavailableError, match="ALFREDO_DB_KEY"):
        security.get_or_create_db_key()


def test_db_key_created_once_in_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[tuple[str, str], str] = {}
    monkeypatch.delenv("ALFREDO_DB_KEY", raising=False)
    monkeypatch.setattr(security.keyring, "get_password", lambda s, a: store.get((s, a)))
    monkeypatch.setattr(
        security.keyring, "set_password", lambda s, a, v: store.__setitem__((s, a), v)
    )
    first = security.get_or_create_db_key()
    assert len(first) == 64
    assert security.get_or_create_db_key() == first
    assert list(store) == [(security.KEYCHAIN_SERVICE, security.KEYCHAIN_ACCOUNT)]


def test_backup_copies_to_configured_cloud_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from alfredo.service import MemoryService

    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    cfg = AlfredoConfig(home_dir=tmp_path / ".alfredo", embedding_backend="hash")
    svc = MemoryService(config=cfg, db_key="test-secret-master-key-12345")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("ALFREDO_BACKUP_DIR", raising=False)
    res = svc.create_backup(copy_to_cloud=True)
    assert Path(res["local_backup"]).exists()
    assert res["cloud_backup"] is None
    assert "ALFREDO_BACKUP_DIR" in res["cloud_error"]

    sync_dir = tmp_path / "Sync Folder" / "AlfredoBackups"
    monkeypatch.setenv("ALFREDO_BACKUP_DIR", str(sync_dir))
    res = svc.create_backup(copy_to_icloud=True)  # legacy keyword still works
    assert Path(res["cloud_backup"]).parent == sync_dir
    assert res["icloud_backup"] == res["cloud_backup"]

    explicit = tmp_path / "explicit"
    res = svc.create_backup(copy_to_cloud=True, cloud_dir=explicit)
    assert Path(res["cloud_backup"]).parent == explicit


def test_static_js_served_with_javascript_mime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Guards against the Windows registry mapping ".js" to "text/plain".
    from fastapi.testclient import TestClient

    from alfredo.web.api import create_web_app

    monkeypatch.setenv("ALFREDO_EMBEDDING_BACKEND", "hash")
    monkeypatch.setenv("ALFREDO_DB_KEY", "test-secret-master-key-12345")
    monkeypatch.setenv("ALFREDO_HOME", str(tmp_path / ".alfredo"))
    client = TestClient(create_web_app(), base_url="http://127.0.0.1:8777")
    res = client.get("/app.js")
    assert res.status_code == 200
    assert "javascript" in res.headers["content-type"]


def test_native_extensions_available() -> None:
    """SQLCipher wheel must ship FTS5 and allow loading sqlite-vec on every OS."""
    import sqlcipher3
    import sqlite_vec

    conn = sqlcipher3.connect(":memory:")
    try:
        conn.execute("PRAGMA key = 'k'")
        assert conn.execute("PRAGMA cipher_version").fetchone()[0]
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        assert conn.execute("SELECT vec_version()").fetchone()[0]
        conn.execute("CREATE VIRTUAL TABLE f USING fts5(x)")
    finally:
        conn.close()


def test_lmstudio_requests_bypass_system_proxy_for_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from alfredo import embedding_providers as ep

    seen: list[bool] = []
    real_client = ep.httpx.Client

    def fake_client(*args, **kwargs):
        seen.append(kwargs.get("trust_env", True))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(ep.httpx, "Client", fake_client)
    ep.build_provider(ep.EmbeddingSettings(provider="lmstudio"))
    ep.build_provider(ep.EmbeddingSettings(provider="ollama"))
    ep.build_provider(
        ep.EmbeddingSettings(
            provider="openai-compatible",
            base_url="http://lmstudio.lan:1234/v1",
            model="m",
            dimensions=512,
            allow_remote=True,
        )
    )
    assert seen == [False, False, True]


def test_ensure_utf8_stdio_only_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    def make_stream() -> io.TextIOWrapper:
        return io.TextIOWrapper(io.BytesIO(), encoding="cp1252")

    out, err = make_stream(), make_stream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(sys, "platform", "darwin")
    ps.ensure_utf8_stdio()
    assert out.encoding == "cp1252"
    monkeypatch.setattr(sys, "platform", "win32")
    ps.ensure_utf8_stdio()
    assert out.encoding == "utf-8" and err.encoding == "utf-8"
    out.write("✓")  # must not raise
