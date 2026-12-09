"""Install Alfredo skills and register its MCP server for coding agents.

Supported agents:

- ``codex``: OpenAI Codex (CLI and IDE extension). Skills go to ``~/.agents/skills`` and the
  MCP server is written to ``~/.codex/config.toml`` (``[mcp_servers.alfredo]``).
- ``claude``: Claude Code. Skills go to ``~/.claude/skills`` and the MCP server is registered
  with ``claude mcp add --scope user`` (user scope, stored in ``~/.claude.json``).
- ``agy``: Antigravity. Skills go to ``~/.agents/skills``; the MCP command is printed so it can
  be pasted in the Antigravity MCP settings.

Chat apps (local stdio, no skills: the listen/dream flows are exposed as MCP prompts):

- ``claude-desktop``: Claude Desktop. ``mcpServers`` is merged into
  ``claude_desktop_config.json`` (macOS and Windows; a snippet is printed on Linux).
- ``lmstudio``: LM Studio >= 0.3.17. ``mcpServers`` is merged into ``~/.lmstudio/mcp.json``
  (Cursor notation) when LM Studio's home folder exists.
- ``anythingllm``: AnythingLLM Desktop >= 1.8.0. ``mcpServers`` is merged into
  ``<storage>/plugins/anythingllm_mcp_servers.json`` when the storage folder exists.
- ``jan`` and ``cherry``: Jan and Cherry Studio keep MCP servers in app settings, so the exact
  values to paste (or JSON to import) are printed instead.

Everything here is cross-platform: symlinks are used on POSIX systems and plain copies on
Windows (where creating symlinks usually needs extra privileges).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Sequence

from alfredo.platform_support import current_os

CODING_AGENTS: tuple[str, ...] = ("codex", "claude", "agy")
CHAT_APPS: tuple[str, ...] = ("claude-desktop", "lmstudio", "jan", "cherry", "anythingllm")
AGENTS: tuple[str, ...] = CODING_AGENTS + CHAT_APPS
DEFAULT_SERVER_NAME = "alfredo"
DEFAULT_AGENT_NAMES = {
    "codex": "codex",
    "claude": "claude-code",
    "agy": "agy",
    "claude-desktop": "claude-desktop",
    "lmstudio": "lmstudio",
    "jan": "jan",
    "cherry": "cherry-studio",
    "anythingllm": "anythingllm",
}

# The native human approval dialog for sensitive memories can block a tool call for a while,
# and the first start may open the encrypted DB and warm up the embedding provider, so we pin
# explicit values (older Codex releases defaulted to 10 s / 60 s; recent ones use 30 s / 300 s).
CODEX_STARTUP_TIMEOUT_SEC = 30
CODEX_TOOL_TIMEOUT_SEC = 600

# Codex only forwards a small whitelist of environment variables (HOME, PATH, LANG, USER,
# TMPDIR, ...) to stdio MCP servers. These Alfredo settings are forwarded by name through
# `env_vars` when they are set at setup time. Secrets (ALFREDO_DB_KEY) and test switches
# (ALFREDO_TEST_MODE, ALFREDO_HITL_AUTO, ALFREDO_EMBEDDING_BACKEND=hash) are never forwarded.
# ALFREDO_KEY_FILE is a path, never the key itself, so it is safe to forward.
CODEX_FORWARDED_ENV_VARS: tuple[str, ...] = (
    "ALFREDO_HOME",
    "ALFREDO_LMSTUDIO_URL",
    "ALFREDO_LMSTUDIO_MODEL",
    "ALFREDO_EMBEDDING_PROVIDER",
    "ALFREDO_EMBEDDING_MODEL",
    "ALFREDO_EMBEDDING_BASE_URL",
    "ALFREDO_EMBEDDING_DIMENSIONS",
    "ALFREDO_EMBEDDING_PROMPT_PRESET",
    "ALFREDO_EMBEDDING_ALLOW_REMOTE",
    "ALFREDO_EMBEDDING_REMOTE_MAX_SENSITIVITY",
    "ALFREDO_BACKUP_DIR",
    "ALFREDO_KEY_FILE",
)
# Never written into a client config, whatever their value.
NEVER_FORWARDED_ENV_VARS: frozenset[str] = frozenset(
    {
        "ALFREDO_DB_KEY",
        "ALFREDO_TEST_MODE",
        "ALFREDO_HITL_AUTO",
        "ALFREDO_EMBEDDING_BACKEND",
        "ALFREDO_EMBEDDING_API_KEY",
    }
)
# Provider values that only make sense inside the test suite.
TEST_ONLY_PROVIDERS: frozenset[str] = frozenset({"hash"})

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


@dataclass
class SetupAction:
    """One planned or executed step, used for --dry-run output and tests."""

    agent: str
    kind: str  # "skill" | "mcp" | "info"
    description: str
    done: bool = False


@dataclass
class SetupReport:
    actions: list[SetupAction] = field(default_factory=list)

    def add(self, agent: str, kind: str, description: str, done: bool) -> None:
        self.actions.append(SetupAction(agent, kind, description, done))


# ----------------------------------------------------------------------
# Paths and command line
# ----------------------------------------------------------------------
def project_root() -> Path:
    """Root of the Alfredo checkout (the directory holding pyproject.toml)."""
    return Path(__file__).resolve().parents[2]


def skills_source_dir() -> Path:
    return project_root() / "skills"


def iter_skill_dirs(src: Path | None = None) -> list[Path]:
    src = src or skills_source_dir()
    if not src.is_dir():
        return []
    return sorted(p for p in src.iterdir() if p.is_dir() and (p / "SKILL.md").is_file())


def skills_target_dir(agent: str, home: Path | None = None) -> Path:
    home = home or Path.home()
    if agent == "claude":
        return home / ".claude" / "skills"
    # Codex reads user skills from $HOME/.agents/skills; agy uses the same shared folder.
    return home / ".agents" / "skills"


def codex_config_path(home: Path | None = None) -> Path:
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        return Path(codex_home) / "config.toml"
    return (home or Path.home()) / ".codex" / "config.toml"


def resolve_uv() -> str:
    """Absolute path to uv so agents started from a GUI (minimal PATH) still find it."""
    # Keep the PATH entry as is (e.g. /opt/homebrew/bin/uv): resolving symlinks would pin a
    # versioned Cellar path that breaks on the next upgrade.
    found = shutil.which("uv")
    return str(Path(found).absolute()) if found else "uv"


def mcp_command(
    *,
    profile: str,
    agent_name: str,
    uv_path: str | None = None,
    root: Path | None = None,
) -> tuple[str, list[str]]:
    """Command and args that start Alfredo's stdio MCP server from any working directory."""
    uv = uv_path or resolve_uv()
    if "fnm_multishells" in uv:
        raise ValueError(
            f"uv resolved to an ephemeral fnm shell path ({uv}); pass a stable path with --uv-path."
        )
    root = root or project_root()
    args = [
        "--directory",
        str(root),
        "run",
        "alfredo",
        "mcp",
        "--profile",
        profile,
        "--agent-name",
        agent_name,
    ]
    return uv, args


# ----------------------------------------------------------------------
# Skills
# ----------------------------------------------------------------------
def _remove_existing(target: Path) -> None:
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)


def _is_windows() -> bool:
    return os.name == "nt"


class SkillExistsError(FileExistsError):
    """The skill target is a real folder or file (possibly with local edits) and force is off."""

    def __init__(self, target: Path) -> None:
        super().__init__(f"{target} already exists (use --force to replace it)")
        self.target = target


def install_skill(src: Path, dest_root: Path, *, mode: str = "auto", force: bool = False) -> Path:
    """Install one skill folder into dest_root. mode: auto | copy | symlink.

    An existing symlink is always replaced (removing a link deletes no data). An existing real
    folder or file may hold local edits, so it is only replaced when force is True; otherwise
    SkillExistsError is raised and nothing is touched.
    """
    if mode not in {"auto", "copy", "symlink"}:
        raise ValueError(f"Unknown skill install mode: {mode}")
    use_symlink = mode == "symlink" or (mode == "auto" and not _is_windows())
    dest_root.mkdir(parents=True, exist_ok=True)
    target = dest_root / src.name
    if target.is_symlink() and use_symlink and target.resolve() == src.resolve():
        return target
    if target.exists() and not target.is_symlink() and not force:
        raise SkillExistsError(target)
    _remove_existing(target)
    if use_symlink:
        try:
            target.symlink_to(src.resolve(), target_is_directory=True)
            return target
        except OSError:
            if mode == "symlink":
                raise
    shutil.copytree(src, target)
    return target


# ----------------------------------------------------------------------
# Codex config.toml merging (no external TOML writer needed)
# ----------------------------------------------------------------------
def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _toml_key(key: str) -> str:
    bare = key.replace("-", "").replace("_", "")
    return key if bare.isalnum() and key.isascii() else _toml_str(key)


def codex_env_vars(environ: Mapping[str, str]) -> list[str]:
    """Names of the Alfredo variables to forward to the Codex MCP server (never secrets)."""
    out: list[str] = []
    for name in CODEX_FORWARDED_ENV_VARS:
        value = environ.get(name)
        if not value or name in NEVER_FORWARDED_ENV_VARS:
            continue
        if name == "ALFREDO_EMBEDDING_PROVIDER" and value.strip().lower() in TEST_ONLY_PROVIDERS:
            continue
        out.append(name)
    return out


def render_codex_block(
    server_name: str,
    command: str,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    env_vars: Sequence[str] | None = None,
    startup_timeout_sec: int = CODEX_STARTUP_TIMEOUT_SEC,
    tool_timeout_sec: int = CODEX_TOOL_TIMEOUT_SEC,
) -> str:
    key = _toml_key(server_name)
    lines = [
        "# Managed by `alfredo setup-agent --agent codex`.",
        f"[mcp_servers.{key}]",
        f"command = {_toml_str(command)}",
        "args = [" + ", ".join(_toml_str(a) for a in args) + "]",
        f"startup_timeout_sec = {startup_timeout_sec}",
        f"tool_timeout_sec = {tool_timeout_sec}",
    ]
    if env_vars:
        lines.append("env_vars = [" + ", ".join(_toml_str(v) for v in env_vars) + "]")
    if env:
        lines.append("")
        lines.append(f"[mcp_servers.{key}.env]")
        for k, v in sorted(env.items()):
            lines.append(f"{_toml_key(k)} = {_toml_str(v)}")
    return "\n".join(lines) + "\n"


def _header_name(line: str) -> str | None:
    """Return the dotted table name of a `[table]` header line, else None."""
    stripped = line.strip()
    if not stripped.startswith("[") or stripped.startswith("[["):
        return None
    end = stripped.find("]")
    if end == -1:
        return None
    parts = [p.strip().strip('"').strip("'") for p in stripped[1:end].split(".")]
    return ".".join(parts)


def strip_codex_server(text: str, server_name: str) -> str:
    """Remove `[mcp_servers.<name>]` and its sub-tables, keeping everything else verbatim."""
    prefix = f"mcp_servers.{server_name}"
    marker = "# Managed by `alfredo setup-agent"
    out: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        name = _header_name(line)
        if name is not None or line.lstrip().startswith("[["):
            skipping = name is not None and (name == prefix or name.startswith(prefix + "."))
            if skipping:
                # Drop our own marker comment that precedes the block.
                while out and out[-1].strip() == "":
                    out.pop()
                if out and out[-1].startswith(marker):
                    out.pop()
                continue
        if not skipping:
            out.append(line)
    return "".join(out)


def merge_codex_config(existing: str, server_name: str, block: str) -> str:
    """Return the new config.toml text with our server block replaced or appended."""
    # Refuse to touch a file that is not valid TOML.
    before = tomllib.loads(existing) if existing.strip() else {}
    stripped = strip_codex_server(existing, server_name)
    leftover = tomllib.loads(stripped) if stripped.strip() else {}
    if server_name in leftover.get("mcp_servers", {}):
        raise ValueError(
            f"`mcp_servers.{server_name}` is defined inline in config.toml; "
            "remove it manually and run setup again."
        )
    body = stripped.rstrip("\n")
    merged = (body + "\n\n" if body else "") + block
    after = tomllib.loads(merged)
    # Safety net: every other setting must survive the merge untouched.
    before.get("mcp_servers", {}).pop(server_name, None)
    after.get("mcp_servers", {}).pop(server_name, None)
    if not before.get("mcp_servers"):
        before.pop("mcp_servers", None)
    if not after.get("mcp_servers"):
        after.pop("mcp_servers", None)
    if before != after:
        raise ValueError("Refusing to write config.toml: merging would alter unrelated settings.")
    return merged


def write_codex_config(path: Path, server_name: str, block: str) -> Path | None:
    """Merge the block into path atomically. Returns the backup path if a file existed."""
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    merged = merge_codex_config(existing, server_name, block)
    return _atomic_write_with_backup(path, merged)


def _atomic_write_with_backup(path: Path, text: str) -> Path | None:
    """Back up an existing file next to it, then replace it atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if path.exists():
        backup = path.with_name(path.name + ".alfredo.bak")
        shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".alfredo.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return backup


# ----------------------------------------------------------------------
# Chat apps: `mcpServers` JSON configs (Claude Desktop, LM Studio, AnythingLLM)
# ----------------------------------------------------------------------
def _appdata(home: Path, environ: Mapping[str, str]) -> Path:
    return Path(environ["APPDATA"]) if environ.get("APPDATA") else home / "AppData" / "Roaming"


def claude_desktop_config_path(
    home: Path, os_name: str | None = None, environ: Mapping[str, str] | None = None
) -> Path | None:
    """Official locations on macOS and Windows; None elsewhere (no official Linux build)."""
    os_name = os_name or current_os()
    environ = os.environ if environ is None else environ
    if os_name == "macos":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if os_name == "windows":
        return _appdata(home, environ) / "Claude" / "claude_desktop_config.json"
    return None


def lmstudio_mcp_path(home: Path) -> Path:
    return home / ".lmstudio" / "mcp.json"


def anythingllm_mcp_path(
    home: Path, os_name: str | None = None, environ: Mapping[str, str] | None = None
) -> Path:
    os_name = os_name or current_os()
    environ = os.environ if environ is None else environ
    if os_name == "macos":
        storage = home / "Library" / "Application Support" / "anythingllm-desktop" / "storage"
    elif os_name == "windows":
        storage = _appdata(home, environ) / "anythingllm-desktop" / "storage"
    else:
        storage = home / ".config" / "anythingllm-desktop" / "storage"
    return storage / "plugins" / "anythingllm_mcp_servers.json"


def mcp_json_entry(command: str, args: list[str], env: Mapping[str, str] | None = None) -> dict:
    entry: dict = {"command": command, "args": list(args)}
    if env:
        entry["env"] = dict(sorted(env.items()))
    return entry


def forwarded_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Non-secret Alfredo settings to pin in a GUI app config (GUI apps get a minimal env)."""
    return {name: environ[name] for name in codex_env_vars(environ)}


def merge_mcp_json(existing: str, server_name: str, entry: dict) -> str:
    """Set `mcpServers.<server_name>`, keeping every other key and server untouched."""
    data = json.loads(existing) if existing.strip() else {}
    if not isinstance(data, dict):
        raise ValueError("Refusing to write: the MCP config is not a JSON object.")
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("Refusing to write: `mcpServers` is not a JSON object.")
    servers[server_name] = entry
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def write_mcp_json(path: Path, server_name: str, entry: dict) -> Path | None:
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    merged = merge_mcp_json(existing, server_name, entry)
    return _atomic_write_with_backup(path, merged)


def mcp_json_snippet(server_name: str, entry: dict) -> str:
    return json.dumps({"mcpServers": {server_name: entry}}, indent=2, ensure_ascii=False)


def _json_config_target(agent: str, home: Path, environ: Mapping[str, str]) -> tuple[Path | None, Path | None]:
    """(config file, folder that must already exist) for the JSON-config chat apps."""
    if agent == "claude-desktop":
        path = claude_desktop_config_path(home, environ=environ)
        return path, path.parent if path else None
    if agent == "lmstudio":
        path = lmstudio_mcp_path(home)
        return path, path.parent
    path = anythingllm_mcp_path(home, environ=environ)
    return path, path.parent.parent  # the storage folder; plugins/ may not exist yet


def _setup_json_app(
    report: "SetupReport",
    agent: str,
    *,
    server_name: str,
    entry: dict,
    home: Path,
    environ: Mapping[str, str],
    dry_run: bool,
) -> None:
    path, required_dir = _json_config_target(agent, home, environ)
    snippet = mcp_json_snippet(server_name, entry)
    if path is None or required_dir is None:
        report.add(agent, "info", f"no known config location on this OS; add this manually:\n{snippet}", False)
        return
    if not required_dir.is_dir():
        report.add(
            agent,
            "info",
            f"{required_dir} not found (is the app installed and started once?); "
            f"add this to {path} manually:\n{snippet}",
            False,
        )
        return
    if dry_run:
        report.add(agent, "mcp", f"would merge `mcpServers.{server_name}` into {path}:\n{snippet}", False)
        return
    backup = write_mcp_json(path, server_name, entry)
    extra = f" (backup: {backup})" if backup else ""
    report.add(agent, "mcp", f"merged `mcpServers.{server_name}` into {path}{extra}", True)
    restart = {
        "claude-desktop": "Quit and reopen Claude Desktop.",
        "lmstudio": "Reload tools in LM Studio (Program tab) and pick a model with tool use support.",
        "anythingllm": "Click Refresh on the Agent Skills page, then use @agent in a chat.",
    }[agent]
    report.add(agent, "info", restart, False)


def jan_instructions(server_name: str, command: str, args: list[str], env: Mapping[str, str]) -> str:
    lines = [
        "In Jan: Settings > MCP Servers > + and fill in:",
        f"  Server Name: {server_name}",
        f"  Command: {command}",
        "  Arguments (one per field, in this order):",
        *[f"    {a}" for a in args],
    ]
    if env:
        lines.append("  Environment Variables:")
        lines.extend(f"    {k}={v}" for k, v in sorted(env.items()))
    else:
        lines.append("  Environment Variables: (leave empty)")
    return "\n".join(lines)


def cherry_instructions(server_name: str, entry: dict) -> str:
    return (
        "In Cherry Studio: Settings > MCP > MCP Servers > Add > Import from JSON, and paste:\n"
        f"{mcp_json_snippet(server_name, entry)}\n"
        "(Or choose a stdio server and copy the command, arguments and environment by hand.)"
    )


# ----------------------------------------------------------------------
# Main entry point
# ----------------------------------------------------------------------
def _default_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), capture_output=True, text=True, check=False)


def _shell_join(cmd: Sequence[str]) -> str:
    if _is_windows():
        return subprocess.list2cmdline(list(cmd))
    import shlex

    return shlex.join(list(cmd))


def setup_agents(
    agents: Sequence[str],
    *,
    profile: str = "personal",
    agent_name: str | None = None,
    server_name: str = DEFAULT_SERVER_NAME,
    skills: bool = True,
    register_mcp: bool = True,
    skill_mode: str = "auto",
    force_skills: bool = False,
    dry_run: bool = False,
    home: Path | None = None,
    uv_path: str | None = None,
    runner: Runner | None = None,
    which: Callable[[str], str | None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> SetupReport:
    home = home or Path.home()
    environ = os.environ if environ is None else environ
    runner = runner or _default_runner
    which = which or shutil.which
    report = SetupReport()
    installed_roots: set[Path] = set()

    for agent in agents:
        if agent not in AGENTS:
            raise ValueError(f"Unknown agent '{agent}'. Choose from: {', '.join(AGENTS)}, all.")
        name = agent_name or DEFAULT_AGENT_NAMES[agent]
        command, args = mcp_command(profile=profile, agent_name=name, uv_path=uv_path)

        if agent in CHAT_APPS:
            # Chat apps have no skills folder: the listen/dream flows are MCP prompts.
            if not register_mcp:
                continue
            env = forwarded_env(environ)
            entry = mcp_json_entry(command, args, env)
            if agent == "jan":
                report.add(agent, "info", jan_instructions(server_name, command, args, env), False)
            elif agent == "cherry":
                report.add(agent, "info", cherry_instructions(server_name, entry), False)
            else:
                _setup_json_app(
                    report, agent, server_name=server_name, entry=entry,
                    home=home, environ=environ, dry_run=dry_run,
                )
            continue

        if skills:
            dest_root = skills_target_dir(agent, home)
            for skill in iter_skill_dirs():
                target = dest_root / skill.name
                if dest_root in installed_roots:
                    report.add(agent, "skill", f"{target} (shared with a previous agent)", not dry_run)
                    continue
                if not dry_run:
                    try:
                        install_skill(skill, dest_root, mode=skill_mode, force=force_skills)
                    except SkillExistsError:
                        report.add(
                            agent, "skill", f"{target} skipped (already exists, use --force)", False
                        )
                        continue
                report.add(agent, "skill", str(target), not dry_run)
            installed_roots.add(dest_root)

        if not register_mcp:
            continue

        if agent == "codex":
            path = codex_config_path(home)
            env_vars = codex_env_vars(environ)
            block = render_codex_block(server_name, command, args, env_vars=env_vars)
            if dry_run:
                report.add(agent, "mcp", f"would write [mcp_servers.{server_name}] to {path}:\n{block}", False)
            else:
                backup = write_codex_config(path, server_name, block)
                extra = f" (backup: {backup})" if backup else ""
                report.add(agent, "mcp", f"wrote [mcp_servers.{server_name}] to {path}{extra}", True)

        elif agent == "claude":
            add_cmd = [
                "claude", "mcp", "add", "--scope", "user", "--transport", "stdio",
                server_name, "--", command, *args,
            ]
            claude_bin = which("claude")
            if dry_run or not claude_bin:
                prefix = "would run" if dry_run else "`claude` not found on PATH, run manually"
                report.add(agent, "mcp", f"{prefix}: {_shell_join(add_cmd)}", False)
                continue
            add_cmd[0] = claude_bin
            # Re-registering is idempotent: drop a previous user-scope entry first.
            runner([claude_bin, "mcp", "remove", "--scope", "user", server_name])
            res = runner(add_cmd)
            if res.returncode != 0:
                raise RuntimeError(
                    f"`claude mcp add` failed ({res.returncode}): {(res.stderr or res.stdout).strip()}"
                )
            report.add(agent, "mcp", f"registered `{server_name}` in Claude Code (user scope)", True)

        elif agent == "agy":
            snippet = _shell_join([command, *args])
            report.add(
                agent,
                "info",
                f"add an MCP server named `{server_name}` in Antigravity with command: {snippet}",
                False,
            )

    return report


def expand_agents(agent: str) -> list[str]:
    """`all` means the coding agents only; chat apps are always chosen one by one."""
    return list(CODING_AGENTS) if agent == "all" else [agent]



# ----------------------------------------------------------------------
# Client detection (used by the guided `alfredo init`)
# ----------------------------------------------------------------------
def detect_clients(
    home: Path | None = None,
    *,
    which: Callable[[str], str | None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Clients that look installed on this machine, in setup-agent naming."""
    home = home or Path.home()
    which = which or shutil.which
    environ = os.environ if environ is None else environ
    found: list[str] = []
    if which("codex") or codex_config_path(home).parent.is_dir():
        found.append("codex")
    if which("claude"):
        found.append("claude")
    desktop = claude_desktop_config_path(home, environ=environ)
    if desktop is not None and desktop.parent.is_dir():
        found.append("claude-desktop")
    if lmstudio_mcp_path(home).parent.is_dir():
        found.append("lmstudio")
    if anythingllm_mcp_path(home, environ=environ).parent.parent.is_dir():
        found.append("anythingllm")
    return found


# ----------------------------------------------------------------------
# Uninstall (reverse of setup_agents)
# ----------------------------------------------------------------------
@dataclass
class UninstallAction:
    target: str
    description: str
    run: Callable[[], None] = field(repr=False, default=lambda: None)


def remove_mcp_json(existing: str, server_name: str) -> str | None:
    """Return the JSON text without `mcpServers.<server_name>`, or None if it is absent."""
    data = json.loads(existing) if existing.strip() else {}
    if not isinstance(data, dict):
        return None
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or server_name not in servers:
        return None
    del servers[server_name]
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def codex_has_server(text: str, server_name: str) -> bool:
    try:
        return server_name in tomllib.loads(text).get("mcp_servers", {})
    except tomllib.TOMLDecodeError:
        return False


def plan_uninstall(
    *,
    server_name: str = DEFAULT_SERVER_NAME,
    home: Path | None = None,
    runner: Runner | None = None,
    which: Callable[[str], str | None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[UninstallAction]:
    """Everything `setup-agent` may have written, as reversible-by-backup actions."""
    home = home or Path.home()
    runner = runner or _default_runner
    which = which or shutil.which
    environ = os.environ if environ is None else environ
    actions: list[UninstallAction] = []

    codex_path = codex_config_path(home)
    if codex_path.is_file():
        text = codex_path.read_text(encoding="utf-8")
        if codex_has_server(text, server_name):
            def _codex(path: Path = codex_path, text: str = text) -> None:
                stripped = strip_codex_server(text, server_name)
                tomllib.loads(stripped)  # never write an invalid file
                _atomic_write_with_backup(path, stripped.rstrip("\n") + "\n" if stripped.strip() else "")

            actions.append(
                UninstallAction("codex", f"remove [mcp_servers.{server_name}] from {codex_path}", _codex)
            )

    claude_bin = which("claude")
    if claude_bin:
        def _claude(binary: str = claude_bin) -> None:
            runner([binary, "mcp", "remove", "--scope", "user", server_name])

        actions.append(
            UninstallAction("claude", f"run: claude mcp remove --scope user {server_name}", _claude)
        )

    json_targets = {
        "claude-desktop": claude_desktop_config_path(home, environ=environ),
        "lmstudio": lmstudio_mcp_path(home),
        "anythingllm": anythingllm_mcp_path(home, environ=environ),
    }
    for agent, path in json_targets.items():
        if path is None or not path.is_file():
            continue
        try:
            new_text = remove_mcp_json(path.read_text(encoding="utf-8"), server_name)
        except (json.JSONDecodeError, OSError):
            continue
        if new_text is None:
            continue

        def _json(path: Path = path, new_text: str = new_text) -> None:
            _atomic_write_with_backup(path, new_text)

        actions.append(
            UninstallAction(agent, f"remove `mcpServers.{server_name}` from {path}", _json)
        )

    skill_names = {p.name for p in iter_skill_dirs()} or {"alfredo-listen", "alfredo-dream"}
    for root in sorted({skills_target_dir("claude", home), skills_target_dir("codex", home)}):
        for name in sorted(skill_names):
            target = root / name
            if not (target.is_symlink() or target.exists()):
                continue

            def _skill(target: Path = target) -> None:
                _remove_existing(target)

            kind = "symlink" if target.is_symlink() else "folder"
            actions.append(UninstallAction("skills", f"delete skill {kind} {target}", _skill))
    return actions
