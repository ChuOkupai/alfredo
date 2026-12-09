"""Cross-platform helpers: OS detection, native approval dialogs, file permissions, cloud folders.

Everything that depends on the host operating system lives here so the rest of Alfredo
stays portable across macOS, Windows and Linux.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

DIALOG_TIMEOUT_SECONDS = 60
DEFAULT_APPROVE_LABEL = "Approve once"

NO_DIALOG_GUIDANCE = (
    "Install zenity or kdialog on Linux (and run the MCP server inside a graphical "
    "session), or connect the agent with a less sensitive profile (for example "
    "`--profile work`) so this data is never requested."
)


def current_os() -> str:
    """Return a normalized OS name: 'macos', 'windows', 'linux' or 'other'."""
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    return "other"


def ensure_utf8_stdio() -> None:
    """Force UTF-8 on stdout/stderr on Windows.

    When output is piped (for example when an agent runs `alfredo status`), Windows
    Python falls back to the ANSI code page (cp1252), which cannot encode symbols such
    as the check marks printed by the CLI and would raise UnicodeEncodeError.
    """
    if current_os() != "windows":
        return
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _log(message: str) -> None:
    # stderr only: stdout belongs to JSON-RPC when the MCP server runs over stdio.
    print(f"[alfredo] {message}", file=sys.stderr, flush=True)


# ----------------------------------------------------------------------
# Human-in-the-loop approval dialogs
# ----------------------------------------------------------------------
def _approve_macos(
    title: str, message: str, timeout: int, approve_label: str = DEFAULT_APPROVE_LABEL
) -> bool | None:
    safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')
    safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
    safe_label = approve_label.replace("\\", "\\\\").replace('"', '\\"')
    script = (
        f'display dialog "{safe_msg}" '
        f'with title "{safe_title}" '
        f'buttons {{"Deny", "{safe_label}"}} default button "Deny" '
        f"with icon caution giving up after {timeout}"
    )
    try:
        res = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout + 5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return res.returncode == 0 and f"button returned:{approve_label}" in res.stdout


def _approve_windows(
    title: str, message: str, timeout: int, approve_label: str = DEFAULT_APPROVE_LABEL
) -> bool | None:
    try:
        import ctypes
    except ImportError:
        return None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return None

    MB_YESNO = 0x00000004
    MB_ICONWARNING = 0x00000030
    MB_DEFBUTTON2 = 0x00000100  # default to "No" (deny)
    MB_SYSTEMMODAL = 0x00001000
    MB_SETFOREGROUND = 0x00010000
    MB_TOPMOST = 0x00040000
    IDYES = 6
    flags = (
        MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_SYSTEMMODAL | MB_SETFOREGROUND | MB_TOPMOST
    )
    text = f"{message}\n\nYes: {approve_label}. No: Deny."

    # MessageBoxTimeoutW is exported by user32 since Windows XP (undocumented but stable);
    # it auto-dismisses after `timeout` seconds, which counts as a denial.
    timeout_fn = getattr(user32, "MessageBoxTimeoutW", None)
    try:
        if timeout_fn is not None:
            timeout_fn.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_uint,
                ctypes.c_ushort,
                ctypes.c_uint,
            ]
            timeout_fn.restype = ctypes.c_int
            result = timeout_fn(None, text, title, flags, 0, timeout * 1000)
        else:
            box = user32.MessageBoxW
            box.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
            box.restype = ctypes.c_int
            result = box(None, text, title, flags)
    except OSError:
        return None
    return result == IDYES


def _approve_linux(
    title: str, message: str, timeout: int, approve_label: str = DEFAULT_APPROVE_LABEL
) -> bool | None:
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return None
    if shutil.which("zenity"):
        cmd = [
            "zenity",
            "--question",
            f"--title={title}",
            f"--text={message}",
            f"--ok-label={approve_label}",
            "--cancel-label=Deny",
            f"--timeout={timeout}",
        ]
    elif shutil.which("kdialog"):
        cmd = [
            "kdialog",
            "--title",
            title,
            "--warningyesno",
            message,
            "--yes-label",
            approve_label,
            "--no-label",
            "Deny",
        ]
    else:
        return None
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout + 5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0


def ask_user_approval(
    title: str,
    message: str,
    timeout: int = DIALOG_TIMEOUT_SECONDS,
    approve_label: str = DEFAULT_APPROVE_LABEL,
) -> bool:
    """Show a native blocking Approve/Deny dialog. Any failure or timeout means deny.

    Backends: osascript (macOS), user32 MessageBox (Windows), zenity/kdialog (Linux).
    `approve_label` is the text of the approve button (for example "Approve (5 min)"
    when the approval is cached, "Approve once" otherwise). When no dialog backend is
    available the request is denied and actionable guidance is logged to stderr.
    """
    os_name = current_os()
    backend = {
        "macos": _approve_macos,
        "windows": _approve_windows,
        "linux": _approve_linux,
    }.get(os_name)
    result = backend(title, message, timeout, approve_label) if backend else None
    if result is None:
        _log(
            f"No approval dialog available on this system ({os_name}); "
            f"sensitive access denied. {NO_DIALOG_GUIDANCE}"
        )
        return False
    return result


# ----------------------------------------------------------------------
# File permissions
# ----------------------------------------------------------------------
def restrict_permissions(path: Path) -> None:
    """Make a file or directory accessible to the current user only.

    POSIX: chmod 0o700 for directories, 0o600 for files.
    Windows: chmod cannot express ACLs, so this is a no-op. Files under the user
    profile (%USERPROFILE%) already inherit an ACL restricted to the user, SYSTEM and
    Administrators. The SQLCipher database stays encrypted at rest either way.
    """
    if current_os() == "windows" or not path.exists():
        return
    try:
        path.chmod(0o700 if path.is_dir() else 0o600)
    except OSError:
        pass


# ----------------------------------------------------------------------
# Cloud backup folders
# ----------------------------------------------------------------------
def default_cloud_backup_dir() -> Path | None:
    """Return the default synced folder for encrypted backups, or None if none is known.

    macOS: iCloud Drive (~/Library/Mobile Documents/com~apple~CloudDocs/AlfredoBackups).
    Windows: OneDrive (%OneDrive%, %OneDriveConsumer%, %OneDriveCommercial% or ~/OneDrive).
    Linux: no default, set ALFREDO_BACKUP_DIR explicitly.
    """
    os_name = current_os()
    if os_name == "macos":
        return (
            Path.home()
            / "Library"
            / "Mobile Documents"
            / "com~apple~CloudDocs"
            / "AlfredoBackups"
        )
    if os_name == "windows":
        for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            value = os.environ.get(var)
            if value:
                return Path(value) / "AlfredoBackups"
        return Path.home() / "OneDrive" / "AlfredoBackups"
    return None
