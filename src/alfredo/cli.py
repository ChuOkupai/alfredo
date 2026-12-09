"""Alfredo Typer CLI: init, config, status, doctor, search, mcp, ui, reindex, embeddings, decay,
backup, restore, export, import, key, install-skills, setup-agent, uninstall, token, tunnel, demo."""

from __future__ import annotations

import inspect
import os
import re
import sys
import webbrowser
from pathlib import Path
from typing import Optional

import typer
import uvicorn
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from alfredo import __version__
from alfredo.agent_setup import (
    AGENTS,
    DEFAULT_SERVER_NAME,
    SkillExistsError,
    detect_clients,
    expand_agents,
    install_skill,
    iter_skill_dirs,
    plan_uninstall,
    setup_agents,
)
from alfredo import embedding_providers as ep
from alfredo import remote
from alfredo import security
from alfredo.cli_errors import FriendlyGroup
from alfredo.config import CIRCLE_ALIASES, CIRCLE_NAME_RE, SENSITIVITY_ORDER, AlfredoConfig, canonical_circle
from alfredo.mcp_server import create_mcp_server
from alfredo.migrate import FORMATS, import_file, load_mapping
from alfredo.platform_support import ensure_utf8_stdio
from alfredo.service import MemoryService
from alfredo.user_settings import (
    DEFAULT_USER_NAME,
    load_user_settings,
    settings_path,
    write_user_settings,
)
from alfredo.web.api import create_web_app
from alfredo.web.guard import TOKEN_QUERY_PARAM, generate_session_token, is_loopback_host

ensure_utf8_stdio()

app = typer.Typer(
    name="alfredo",
    help="Alfredo: Local encrypted AI second brain.",
    cls=FriendlyGroup,
    no_args_is_help=True,
)
audit_app = typer.Typer(help="Tamper-evident audit log tools.")
app.add_typer(audit_app, name="audit")
console = Console()
err_console = Console(stderr=True)

LANG_CODE_RE = re.compile(r"^[a-z]{2}$")
NOT_READY_STATUSES = ("unavailable", "mismatch")


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"alfredo {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True, help="Show the version and exit."
    ),
    debug: bool = typer.Option(
        False, "--debug", help="Show full tracebacks on errors (same as ALFREDO_DEBUG=1)."
    ),
) -> None:
    """Alfredo: Local encrypted AI second brain."""
    legacy = os.environ.get("ALFREDO_EMBEDDING_BACKEND")
    if legacy and not security.is_test_mode():
        # stderr only: stdout belongs to JSON-RPC when the MCP server runs over stdio.
        err_console.print(
            f"[yellow]ALFREDO_EMBEDDING_BACKEND={escape(legacy)} is deprecated; use "
            "ALFREDO_EMBEDDING_PROVIDER or `alfredo embeddings set` instead.[/yellow]"
            + (" [bold yellow]'hash' is for the test suite only.[/bold yellow]" if legacy == "hash" else "")
        )


def _call_command(fn, **kwargs):
    """Call a Typer command function directly, filling unspecified options with their defaults."""
    params = {}
    for name, param in inspect.signature(fn).parameters.items():
        if name in kwargs:
            params[name] = kwargs[name]
        else:
            default = param.default
            params[name] = getattr(default, "default", default)
    return fn(**params)


def validate_lang(value: str) -> str:
    code = (value or "").strip().lower()
    if not LANG_CODE_RE.match(code):
        raise typer.BadParameter(f"{value!r} is not a 2-letter ISO 639-1 code (e.g. en, fr, de).")
    return code


def parse_circles(value: str) -> list[str]:
    circles: list[str] = []
    for raw in value.split(","):
        c = raw.strip().lower()
        if not c:
            continue
        if c in CIRCLE_ALIASES:
            console.print(f"[yellow]Circle '{c}' is now called '{CIRCLE_ALIASES[c]}'.[/yellow]")
            c = CIRCLE_ALIASES[c]
        if not CIRCLE_NAME_RE.match(c):
            raise typer.BadParameter(
                f"Invalid circle name {raw.strip()!r}: lowercase letters, digits, '-' or '_' (max 32)."
            )
        if c not in circles:
            circles.append(c)
    if not circles:
        raise typer.BadParameter("At least one circle is required.")
    return circles


def parse_circle_subset(value: str, circles: list[str], *, label: str) -> list[str]:
    """Comma-separated circles that must all be in `circles` (empty value: empty list)."""
    out: list[str] = []
    for raw in value.split(","):
        c = canonical_circle(raw)
        if not c:
            continue
        if c not in circles:
            raise typer.BadParameter(
                f"{label}: unknown circle {raw.strip()!r}. Valid circles: {', '.join(circles)}."
            )
        if c not in out:
            out.append(c)
    return out


def parse_default_circle(value: str, circles: list[str]) -> str:
    picked = parse_circle_subset(value, circles, label="default circle")
    if len(picked) != 1:
        raise typer.BadParameter(f"Pick exactly one default circle among: {', '.join(circles)}.")
    return picked[0]


def _prompt_valid(label: str, default: str, parse):
    while True:
        raw = typer.prompt(label, default=default)
        try:
            return parse(raw)
        except typer.BadParameter as exc:
            console.print(f"[red]{escape(exc.message)}[/red]")


REMOTE_EMBEDDING_CHOICES = ("openai", "voyage", "openai-compatible")


def embedding_choices() -> list[tuple[str, str]]:
    """(value, label) pairs offered by `alfredo init`."""
    out = [
        ("lmstudio", "LM Studio + EmbeddingGemma (local, recommended)"),
        ("ollama", "Ollama (local)"),
        ("openai", "OpenAI (remote)"),
        ("voyage", "Voyage AI (remote)"),
        ("openai-compatible", "Any OpenAI-compatible API (remote or local)"),
        ("none", "None: keyword search only (FTS5), no embeddings"),
        ("skip", "Keep the current embedding settings"),
    ]
    return out


def _configure_embeddings_interactive(cfg: AlfredoConfig) -> None:
    choices = embedding_choices()
    has_file = ep.settings_path(cfg).is_file()
    console.print("[bold]Embeddings[/bold] (semantic search):")
    for i, (value, label) in enumerate(choices, 1):
        console.print(f"  {i}. {label} [dim]({value})[/dim]")
    default_value = "skip" if has_file else "lmstudio"
    default_index = next(i for i, (v, _) in enumerate(choices, 1) if v == default_value)
    values = [v for v, _ in choices]

    def parse(raw: str) -> str:
        raw = raw.strip().lower()
        if raw.isdigit() and 1 <= int(raw) <= len(choices):
            return values[int(raw) - 1]
        if raw in values:
            return raw
        raise typer.BadParameter(f"Pick 1-{len(choices)} or one of: {', '.join(values)}")

    provider = _prompt_valid("Embedding provider", str(default_index), parse)
    if provider == "skip":
        return
    kwargs: dict = {"provider": provider}
    spec = ep.PROVIDERS[provider]
    if provider == "openai-compatible":
        kwargs["base_url"] = typer.prompt("Base URL (e.g. https://api.mistral.ai/v1)")
        kwargs["model"] = typer.prompt("Model id")
        if typer.confirm("Does the API need a key?", default=True):
            kwargs["store_api_key"] = typer.confirm("Store the API key in the OS keyring now?", default=True)
    elif provider in REMOTE_EMBEDDING_CHOICES:
        kwargs["model"] = typer.prompt("Model", default=spec.default_model)
        kwargs["store_api_key"] = typer.confirm(
            f"Store the API key in the OS keyring now? (otherwise set {spec.api_key_env})", default=True
        )
    elif provider == "ollama":
        kwargs["model"] = typer.prompt("Model", default=spec.default_model)
    probe = ep.EmbeddingSettings(provider=provider, base_url=kwargs.get("base_url") or "")
    if probe.is_remote:
        console.print(
            REMOTE_WARNING.format(max_sens=probe.max_embed_sensitivity, url=probe.effective_base_url)
        )
        if not typer.confirm("Send memory text to this remote provider?", default=False):
            console.print("[yellow]Remote provider declined: embedding settings unchanged.[/yellow]")
            return
        kwargs["allow_remote"] = True
        kwargs["yes"] = True
    _apply_embeddings(**kwargs)


def _apply_embeddings(**kwargs) -> bool:
    """Run the `embeddings set` code path, then a live probe. Returns True when the probe passed."""
    try:
        _call_command(embeddings_set, **kwargs)
    except typer.Exit as exc:
        if exc.exit_code:
            console.print("[yellow]Embedding settings were not saved.[/yellow]")
            return False
    if kwargs.get("provider") == "none":
        return True
    console.print("[dim]Testing the embedding provider...[/dim]")
    try:
        _call_command(embeddings_test)
    except typer.Exit as exc:
        if exc.exit_code:
            return False
    except ep.EmbeddingUnavailableError as exc:
        console.print(f"[red]✗ {escape(str(exc))}[/red]")
        return False
    return True


def _write_key_file(out: Path, key: str) -> Path:
    from alfredo.portability import write_private

    if not key:
        raise typer.BadParameter("No master key to write.")
    return write_private(out, key + "\n")


def _offer_key_backup() -> None:
    if security.get_db_key_source() != "keyring":
        return
    console.print(
        "[bold]Key backup.[/bold] The database is useless without its master key: if this "
        "machine's keyring is lost, so are your memories."
    )
    if not typer.confirm("Save a copy of the master key to a private file now?", default=True):
        console.print("  Later: [bold]alfredo key export --out <file>[/bold]")
        return
    default = str(Path.home() / "alfredo-master-key.txt")
    out = Path(typer.prompt("Key file (then move it offline or into a password manager)", default=default))
    try:
        path = _write_key_file(out, security.read_db_key() or "")
    except FileExistsError:
        console.print(f"[yellow]{escape(str(out))} already exists; nothing written.[/yellow]")
        return
    console.print(f"[green]✓ Key saved to[/green] {escape(str(path))} (0600). Move it somewhere safe.")


def _offer_setup_agents() -> None:
    found = detect_clients()
    if not found:
        console.print(
            "No AI client detected. Later: [bold]alfredo setup-agent --agent <client>[/bold] "
            f"({', '.join(AGENTS)})."
        )
        return
    console.print(f"Detected clients: [cyan]{', '.join(found)}[/cyan]")
    for client in found:
        if not typer.confirm(f"Register Alfredo in {client}?", default=True):
            continue
        try:
            report = setup_agents([client])
        except (ValueError, RuntimeError, OSError) as exc:
            console.print(f"[red]{client}: setup failed: {escape(str(exc))}[/red]")
            continue
        for action in report.actions:
            mark = "[green]✓[/green]" if action.done else "[yellow]•[/yellow]"
            console.print(f"{mark} [cyan]{action.agent}[/cyan] {action.kind}: {escape(action.description)}")


@app.command()
def init(
    name: Optional[str] = typer.Option(None, "--name", help="How Alfredo and agents address you"),
    conversation_lang: Optional[str] = typer.Option(
        None, "--conversation-lang", help="Language agents speak with you (ISO 639-1, e.g. en, fr)"
    ),
    storage_lang: Optional[str] = typer.Option(
        None, "--storage-lang", help="Default language memories are stored in (ISO 639-1)"
    ),
    circles: Optional[str] = typer.Option(
        None, "--circles", help="Comma-separated circles (e.g. pro,family,health)"
    ),
    default_circle: Optional[str] = typer.Option(
        None, "--default-circle", help="Circle used when a write names none (default: personal if listed, else the first circle)"
    ),
    remote_circles: Optional[str] = typer.Option(
        None,
        "--remote-circles",
        help="Comma-separated circles opt-in web chats (remote profile) may see; '' for none (the default)",
    ),
    embeddings: Optional[str] = typer.Option(
        None,
        "--embeddings",
        help="Embedding provider to configure: lmstudio | ollama | openai | voyage | "
        "openai-compatible | none (default: keep the current settings)",
    ),
    embedding_model: Optional[str] = typer.Option(None, "--embedding-model", help="Embedding model id"),
    embedding_base_url: Optional[str] = typer.Option(
        None, "--embedding-base-url", help="Embedding API base URL"
    ),
    allow_remote: bool = typer.Option(
        False, "--allow-remote", help="Accept sending memory text to a remote embedding provider"
    ),
    interactive: Optional[bool] = typer.Option(
        None, "--interactive/--no-interactive",
        help="Guided setup (default: only when attached to a terminal)",
    ),
) -> None:
    """Set up Alfredo: settings, encryption key, database, embeddings, key backup and clients."""
    cfg = AlfredoConfig()
    current = load_user_settings(cfg)
    ask = sys.stdin.isatty() if interactive is None else interactive
    if conversation_lang is not None:
        conversation_lang = validate_lang(conversation_lang)
    if storage_lang is not None:
        storage_lang = validate_lang(storage_lang)
    circle_list = parse_circles(circles) if circles is not None else None
    offered = [v for v, _ in embedding_choices() if v != "skip"]
    if embeddings is not None and embeddings not in offered:
        raise typer.BadParameter(f"--embeddings must be one of: {', '.join(offered)}")
    if ask:
        console.print("[bold cyan]Alfredo setup[/bold cyan] (press Enter to keep the value in brackets)")
        if name is None:
            name = typer.prompt(
                "Your name (leave as is to stay anonymous)", default=current.user_name
            )
        if conversation_lang is None:
            conversation_lang = _prompt_valid(
                "Conversation language (ISO 639-1)", current.conversation_lang, validate_lang
            )
        if storage_lang is None:
            storage_lang = _prompt_valid(
                "Storage language for memories (ISO 639-1)", current.storage_lang, validate_lang
            )
        if circle_list is None:
            circle_list = _prompt_valid(
                "Circles (comma-separated, edit to add or remove)",
                ",".join(current.circles),
                parse_circles,
            )
        offered_circles = circle_list or current.circles
        if default_circle is None:
            keep = current.effective_default_circle
            default_circle = _prompt_valid(
                "Default circle (used when an agent saves a memory without naming one)",
                keep if keep in offered_circles else offered_circles[0],
                lambda v: parse_default_circle(v, offered_circles),
            )
        if remote_circles is None:
            console.print(
                "[dim]Remote circles are only used by opt-in web chats (alfredo mcp --transport http, "
                "profile `remote`). Leave empty to share nothing with them.[/dim]"
            )
            remote_circles = ",".join(
                _prompt_valid(
                    "Remote circles (comma-separated, empty for none)",
                    ",".join(c for c in current.remote_circles if c in offered_circles),
                    lambda v: parse_circle_subset(v, offered_circles, label="remote circles"),
                )
            )
    current.user_name = (name or current.user_name).strip() or DEFAULT_USER_NAME
    current.conversation_lang = (conversation_lang or current.conversation_lang).strip().lower()
    current.storage_lang = (storage_lang or current.storage_lang).strip().lower()
    if circle_list is not None:
        current.circles = circle_list
    if default_circle is not None:
        chosen = parse_default_circle(default_circle, current.circles)
        current.default_circle = chosen
    elif current.default_circle and canonical_circle(current.default_circle) not in current.circles:
        current_default = current.default_circle
        current.default_circle = ""
        console.print(
            f"[yellow]Default circle '{escape(current_default)}' is no longer a circle: "
            f"using '{escape(current.effective_default_circle)}'.[/yellow]"
        )
    if remote_circles is not None:
        current.remote_circles = parse_circle_subset(remote_circles, current.circles, label="remote circles")
    else:
        dropped = [c for c in current.remote_circles if c not in current.circles]
        if dropped:
            console.print(
                f"[yellow]Removed from remote_circles (no longer circles): {escape(', '.join(dropped))}[/yellow]"
            )
            current.remote_circles = [c for c in current.remote_circles if c in current.circles]
    try:
        current.access_profiles()
    except ValueError as exc:
        raise typer.BadParameter(
            f"{exc} Edit the [profiles.*] tables in {settings_path(cfg)} or keep those circles."
        ) from exc
    path = write_user_settings(current, cfg)

    if embeddings is not None:
        kwargs: dict = {"provider": embeddings}
        if embedding_model:
            kwargs["model"] = embedding_model
        if embedding_base_url:
            kwargs["base_url"] = embedding_base_url
        probe = ep.EmbeddingSettings(provider=embeddings, base_url=embedding_base_url or "")
        if probe.is_remote:
            if not allow_remote:
                console.print(
                    "[red]A remote embedding provider sends memory text off this machine: "
                    "pass --allow-remote to accept.[/red]"
                )
                raise typer.Exit(2)
            kwargs.update(allow_remote=True, yes=True)
        _apply_embeddings(**kwargs)
    elif ask:
        _configure_embeddings_interactive(cfg)

    svc = MemoryService(config=cfg)
    stats = svc.get_stats()
    emb = svc.embedding_status()
    ready = emb["status"] not in NOT_READY_STATUSES
    if ready:
        console.print("[bold green]✓ Alfredo initialized[/bold green]")
    else:
        console.print("[bold yellow]Initialized, embeddings NOT ready[/bold yellow]")
    console.print(f"  Settings:             [cyan]{escape(str(path))}[/cyan]")
    console.print(f"  Database (SQLCipher): [cyan]{stats['db_path']}[/cyan]")
    console.print(f"  Embedding backend:    [cyan]{stats['embedding_backend']}[/cyan] ({emb['status']})")
    if not ready:
        if emb["error"]:
            console.print(f"  [yellow]{escape(str(emb['error']))}[/yellow]")
        console.print("  Next steps:")
        if emb["status"] == "mismatch":
            console.print("    alfredo reindex")
        else:
            if emb["provider"] == "lmstudio":
                console.print("    lms server start")
                console.print("    lms load <embedding model>   (EmbeddingGemma recommended)")
            console.print("    alfredo embeddings set --provider <name>   (to switch provider)")
            console.print("    alfredo embeddings test")
        console.print("    alfredo doctor")
    if ask:
        _offer_key_backup()
        _offer_setup_agents()


@app.command("config")
def show_config() -> None:
    """Show the user settings read from config.toml."""
    cfg = AlfredoConfig()
    settings = load_user_settings(cfg)
    path = settings_path(cfg)
    state = "" if path.is_file() else " [yellow](not created yet, run `alfredo init`)[/yellow]"
    console.print(f"[bold]Settings[/bold] {escape(str(path))}{state}")
    for key, value in settings.as_dict().items():
        console.print(f"  {key}: [cyan]{escape(str(value))}[/cyan]")


@app.command()
def status() -> None:
    """Show encrypted database statistics, circles, and active embedding backend."""
    svc = MemoryService()
    s = svc.get_stats()
    console.print(f"[bold]Alfredo Status[/bold] ({s['db_path']})")
    console.print(f"Embedding backend: [cyan]{s['embedding_backend']}[/cyan]")
    emb = svc.embedding_status()
    color = {"ok": "green", "empty": "green", "legacy": "green", "disabled": "yellow"}.get(
        emb["status"], "red"
    )
    console.print(
        f"Embedding index:   [{color}]{emb['status']}[/{color}] "
        f"({emb['stored'].get('embedding.vectors', '0')} vectors, "
        f"{emb['stored'].get('embedding.table_dim', '?')}d)"
        + (" [yellow]remote provider[/yellow]" if emb["remote"] else "")
    )
    if emb.get("message"):
        console.print(f"  [yellow]{escape(emb['message'])}[/yellow]")
    if emb["error"]:
        console.print(f"  [red]{emb['error']}[/red]")
    console.print(
        f"Facts: [green]{s['active_facts']}[/green] active, {s['historical_facts']} historical | "
        f"Entities: {s['entities']} | Relations: {s['relations']} | "
        f"Episodes: {s['episodes']} | Audit events: {s['audit_events']}"
    )
    if s["circles"]:
        table = Table(title="Active Facts by Circle")
        table.add_column("Circle", style="cyan")
        table.add_column("Count", justify="right")
        for c in s["circles"]:
            table.add_row(c["circle"], str(c["count"]))
        console.print(table)


@app.command()
def search(
    query: str,
    profile: str = typer.Option(
        "personal",
        help="Access profile: work | personal | full | remote, or a \\[profiles.<name>] from config.toml",
    ),
    top_k: int = typer.Option(8, help="Number of results"),
    historical: bool = typer.Option(False, help="Include superseded historical facts"),
) -> None:
    """Run hybrid search (FTS5 + sqlite-vec + ACT-R + rerank) from the terminal."""
    svc = MemoryService()
    agent_profiles = [n for n, p in svc.profiles.items() if not p.trusted_human]
    if profile not in agent_profiles:
        raise typer.BadParameter(
            f"--profile must be one of: {', '.join(agent_profiles)}", param_hint="--profile"
        )
    if not svc.embedder.semantic_enabled:
        console.print("[yellow]Semantic search disabled (provider none): keyword matches only.[/yellow]")
    hits = svc.search(
        query=query,
        profile_name=profile,
        agent_name="alfredo-cli",
        include_historical=historical,
        top_k=top_k,
    )
    if not hits:
        console.print("[yellow]No matching memories.[/yellow]")
        return
    for h in hits:
        console.print(
            f"[bold cyan]{h['title']}[/bold cyan] "
            f"[dim]({h['circle']}/{h['sensitivity']} · score={h['score']})[/dim]\n"
            f"  {h['content']}\n"
        )


@app.command()
def mcp(
    profile: Optional[str] = typer.Option(
        None, help="Access profile: work | personal | full | remote (default: personal, or remote over http)"
    ),
    agent_name: str = typer.Option("mcp-agent", help="Agent identifier for audit logs"),
    transport: str = typer.Option("stdio", help="stdio (default, local) | http (opt-in remote access)"),
    host: str = typer.Option(remote.DEFAULT_HOST, help="HTTP bind address (loopback unless --auth token)"),
    port: int = typer.Option(remote.DEFAULT_PORT, help="HTTP port"),
    path: str = typer.Option(remote.DEFAULT_PATH, help="HTTP endpoint path"),
    auth: str = typer.Option("none", help="HTTP auth: token (required for tunnels) | none (loopback only)"),
    allowed_host: list[str] = typer.Option(
        [], "--allowed-host", help="Public Host header accepted through a tunnel (repeatable, wildcards ok)"
    ),
) -> None:
    """Start Alfredo's MCP server: stdio for local apps and agents, or opt-in HTTP for web chats."""
    if transport == "stdio":
        server = create_mcp_server(profile_name=profile or "personal", agent_name=agent_name)
        server.run()
        return
    if transport != "http":
        raise typer.BadParameter("--transport must be stdio or http")

    profile = profile or remote.REMOTE_PROFILE
    try:
        remote.validate_http_options(host=host, auth=auth, profile=profile, allowed_hosts=allowed_host)
        verifier = remote.BearerTokenVerifier(remote.get_or_create_token()) if auth == "token" else None
    except remote.RemoteSetupError as exc:
        console.print(f"[bold red]Refusing to start:[/bold red] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc

    token_id = verifier.token_id if verifier else None
    server = create_mcp_server(
        profile_name=profile, agent_name=agent_name, transport="http", auth=verifier, token_id=token_id
    )
    err = Console(stderr=True)
    err.print(f"[bold red]{escape(remote.PRIVACY_WARNING)}[/bold red]")
    served = load_user_settings().access_profiles().get(profile)
    if served is not None and served.allowed_circles == ():
        err.print(
            f"[yellow]No circle is visible to profile '{escape(profile)}': list the circles web "
            "chats may see in `remote_circles` in config.toml (e.g. remote_circles = [\"pro\"]).[/yellow]"
        )
    err.print(
        f"[dim]Listening on http://{host}:{port}{remote.normalize_path(path)} "
        f"(profile={profile}, auth={auth}, token id={token_id or 'none'}). "
        "Show the token with `alfredo token show`.[/dim]"
    )
    server.run(
        transport="http",
        host=host,
        port=port,
        path=remote.normalize_path(path),
        # Strict Host/Origin checks on every request (DNS rebinding protection): only loopback
        # names and the explicit --allowed-host tunnel names are accepted.
        host_origin_protection=True,
        allowed_hosts=allowed_host or None,
    )


token_app = typer.Typer(help="Manage the bearer token used by the opt-in remote MCP transport.")
app.add_typer(token_app, name="token")


@token_app.command("show")
def token_show() -> None:
    """Print the remote bearer token (created on first use) and its id."""
    try:
        token = remote.get_or_create_token()
    except remote.RemoteSetupError as exc:
        console.print(f"[bold red]{escape(str(exc))}[/bold red]")
        raise typer.Exit(code=1) from exc
    console.print(f"[dim]id: {remote.token_id(token)}[/dim]")
    console.print(f"Authorization: Bearer {token}", soft_wrap=True, markup=False)


@token_app.command("rotate")
def token_rotate() -> None:
    """Replace the remote bearer token. Restart `alfredo mcp --transport http` afterwards."""
    try:
        token = remote.rotate_token()
    except remote.RemoteSetupError as exc:
        console.print(f"[bold red]{escape(str(exc))}[/bold red]")
        raise typer.Exit(code=1) from exc
    console.print(f"[green]New token id: {remote.token_id(token)}[/green]")
    console.print(
        "Restart the HTTP server and update the connector header in your chat app "
        "(`alfredo token show`)."
    )


@app.command()
def tunnel(
    provider: str = typer.Option(..., "--provider", help="tailscale | cloudflared"),
    port: int = typer.Option(remote.DEFAULT_PORT, help="Port of the running `alfredo mcp --transport http`"),
    path: str = typer.Option(remote.DEFAULT_PATH, help="HTTP endpoint path"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Check everything but do not open the tunnel"),
) -> None:
    """Expose the running token-protected HTTP server through Tailscale Funnel or a Cloudflare quick tunnel."""
    import subprocess

    path = remote.normalize_path(path)

    def run(cmd):
        return subprocess.run(list(cmd), capture_output=True, text=True, check=False)

    try:
        binary = remote.find_binary(provider)
        token = remote.load_token()
        if not token:
            raise remote.RemoteSetupError(
                "No remote token yet. Start `alfredo mcp --transport http --auth token` first."
            )
        if provider == "tailscale":
            public_host = remote.tailscale_dns_name(run, binary)
            hint = public_host
        else:
            public_host = "probe.trycloudflare.com"
            hint = "*.trycloudflare.com"
        result = remote.probe_server(port=port, path=path, token=token, public_host=public_host)
        remote.check_probe(result, port=port, public_host=public_host, allowed_host_hint=hint)
    except remote.RemoteSetupError as exc:
        console.print(f"[bold red]Tunnel refused:[/bold red] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc

    console.print(f"[bold red]{escape(remote.PRIVACY_WARNING)}[/bold red]")
    if provider == "tailscale":
        cmd = remote.tailscale_funnel_command(binary, port)
        if dry_run:
            console.print(f"[yellow]Dry run, would run:[/yellow] {' '.join(cmd)}")
        else:
            res = run(cmd)
            if res.returncode != 0:
                console.print(f"[bold red]tailscale funnel failed:[/bold red] {escape((res.stderr or res.stdout).strip())}")
                raise typer.Exit(code=1)
            console.print("[dim]Check it with `tailscale funnel status`, stop it with `tailscale funnel reset`.[/dim]")
        console.print(remote.connector_instructions(f"https://{public_host}{path}", token), markup=False)
        return

    cmd = remote.cloudflared_command(binary, port)
    if dry_run:
        console.print(f"[yellow]Dry run, would run:[/yellow] {' '.join(cmd)}")
        console.print(remote.connector_instructions(f"https://<random>.trycloudflare.com{path}", token), markup=False)
        return
    import re

    console.print("[dim]Starting a Cloudflare quick tunnel (Ctrl+C to stop; the URL changes each run)...[/dim]")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    url_re = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
    shown = False
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            match = url_re.search(line)
            if match and not shown:
                shown = True
                console.print(remote.connector_instructions(match.group(0) + path, token), markup=False)
    except KeyboardInterrupt:
        pass
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@app.command()
def ui(
    port: int = typer.Option(8777, help="Local port for Alfredo Studio"),
    host: str = typer.Option("127.0.0.1", help="Bind host (loopback only unless --insecure-expose)"),
    open_browser: bool = typer.Option(
        True, "--open/--no-open", help="Open the browser automatically"
    ),
    insecure_expose: bool = typer.Option(
        False,
        "--insecure-expose",
        help="Allow binding a non-loopback host. Exposes the DECRYPTED database to the network.",
    ),
    allow_host: list[str] = typer.Option(
        [],
        "--allow-host",
        help="Extra Host header value to accept (e.g. this machine's LAN name). Repeatable.",
    ),
) -> None:
    """Launch Alfredo Studio local web UI (read/write, graph, timeline, audit log).

    The Studio has full access to every memory, including secret ones. It only listens on
    loopback by default and requires the per-launch token printed at startup.
    """
    if not is_loopback_host(host):
        if not insecure_expose:
            console.print(
                f"[bold red]Refusing to bind {host!r}:[/bold red] Alfredo Studio serves the "
                "decrypted database with full secret access. Use a loopback host "
                "(127.0.0.1, localhost, ::1), or pass --insecure-expose if you really mean it."
            )
            raise typer.Exit(code=2)
        print(
            "\n" + "!" * 78 + "\n"
            f"WARNING: Alfredo Studio is bound to {host}:{port}, outside loopback.\n"
            "Anyone on the network who obtains the session token can read and modify\n"
            "ALL memories, including secret ones. Traffic is plain HTTP (no TLS).\n"
            + "!" * 78 + "\n",
            file=sys.stderr,
            flush=True,
        )

    token = generate_session_token()
    extra_hosts = {h.strip().lower() for h in allow_host if h.strip()}
    if host not in ("0.0.0.0", "::"):
        extra_hosts.add(host.strip("[]").lower())
    web_app = create_web_app(session_token=token, allowed_hosts=extra_hosts, port=port)
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    if ":" in display_host and not display_host.startswith("["):
        display_host = f"[{display_host}]"
    url = f"http://{display_host}:{port}/?{TOKEN_QUERY_PARAM}={token}"
    console.print(f"[bold cyan]Alfredo Studio[/bold cyan] running at {url}")
    console.print("[dim]The token is valid until this process stops. Do not share this URL.[/dim]")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    uvicorn.run(web_app, host=host, port=port, log_level="warning", server_header=False)


@audit_app.command("verify")
def audit_verify() -> None:
    """Recompute the audit log hash chain and report the first tampered row, if any."""
    svc = MemoryService()
    res = svc.verify_audit_log()
    if res["ok"]:
        console.print(f"[green]✓ Audit chain intact[/green]: {res['checked']} rows")
        console.print(f"  Head hash: [cyan]{res['head']}[/cyan]")
        console.print(
            "[dim]Record the head hash somewhere else: truncating the newest rows "
            "cannot be detected otherwise.[/dim]"
        )
        return
    console.print(
        f"[bold red]✗ Audit chain broken[/bold red] at row id {res['bad_id']} "
        f"(after {res['checked']} valid rows): {res['reason']}"
    )
    raise typer.Exit(code=1)


@app.command()
def rekey(
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation"),
) -> None:
    """Convert a legacy passphrase-keyed database to raw-key mode (same master key).

    Raw keys skip PBKDF2 on every connection. A backup is taken first. Stop every other
    Alfredo process (MCP servers, Studio) before running this.
    """
    svc = MemoryService()
    mode = svc.db.detect_key_mode()
    if mode == "raw":
        console.print("[green]Database already uses a raw key. Nothing to do.[/green]")
        return
    if not svc.db.supports_raw_key:
        console.print(
            "[yellow]The master key is not a 64-hex key; raw-key mode is not available.[/yellow]"
        )
        raise typer.Exit(code=1)
    if not yes and not typer.confirm(
        "Convert the database to raw-key mode? Older Alfredo versions will not open it."
    ):
        raise typer.Exit(code=1)
    res = svc.create_backup()
    console.print(f"[green]✓ Backup (passphrase-keyed):[/green] {res['local_backup']}")
    svc.db.rekey_to_raw()
    console.print("[green]✓ Database converted to raw-key mode.[/green]")


@app.command()
def reindex(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the remote-provider confirmation"),
) -> None:
    """Rebuild the FTS5 index and all vectors with the configured embedding model (any dimension)."""
    svc = MemoryService()
    s = svc.embedder.settings
    # Fail before touching anything when the provider is unreachable (no false success):
    # EmbeddingUnavailableError is reported by the global handler with a fix and exit code 1.
    if s.provider != "none":
        svc.embedder.identity()
    if s.is_remote and not yes:
        console.print(
            f"[yellow]Remote provider:[/yellow] the text of every memory up to sensitivity "
            f"'{s.max_embed_sensitivity}' will be sent to {s.effective_base_url}."
        )
        if not typer.confirm("Continue?", default=False):
            raise typer.Exit(1)
    res = svc.reindex_all()
    console.print(
        f"[green]✓ Reindexed[/green] {res['facts_reindexed']} facts and "
        f"{res['episodes_reindexed']} episodes using [cyan]{res['backend']}[/cyan] "
        f"({res['vectors']} vectors, {res['fts_only']} FTS-only)"
    )
    if res.get("message"):
        console.print(f"[yellow]{escape(res['message'])}[/yellow]")


@app.command()
def decay() -> None:
    """Recalculate ACT-R recency/frequency activation scores across all facts and episodes."""
    svc = MemoryService()
    res = svc.recalculate_decay()
    console.print(
        f"[green]✓ Updated ACT-R scores[/green]: {res['updated_facts']} facts, {res['updated_episodes']} episodes"
    )


@app.command()
def backup(
    cloud: bool = typer.Option(
        False,
        "--cloud",
        "--icloud",
        help="Also copy the encrypted snapshot to a synced folder "
        "(iCloud Drive on macOS, OneDrive on Windows, or ALFREDO_BACKUP_DIR).",
    ),
    cloud_dir: Optional[Path] = typer.Option(
        None, "--cloud-dir", help="Explicit synced folder for the copy (implies --cloud)."
    ),
) -> None:
    """Create an encrypted snapshot of the Alfredo database (~/.alfredo/alfredo.db)."""
    svc = MemoryService()
    res = svc.create_backup(copy_to_cloud=cloud or cloud_dir is not None, cloud_dir=cloud_dir)
    console.print(f"[green]✓ Local encrypted backup:[/green] {res['local_backup']}")
    if res["cloud_backup"]:
        console.print(f"[green]✓ Cloud encrypted backup:[/green] {res['cloud_backup']}")
    elif res["cloud_error"]:
        console.print(f"[bold red]✗ Cloud copy failed:[/bold red] {escape(str(res['cloud_error']))}")
        console.print(
            "  Point Alfredo at any synced folder (Nextcloud, Syncthing, Dropbox, OneDrive...):\n"
            "    export ALFREDO_BACKUP_DIR=~/Nextcloud/AlfredoBackups   (add it to your shell profile)\n"
            "  or pass it once: alfredo backup --cloud-dir <folder>\n"
            "  The local encrypted backup above was created."
        )
        raise typer.Exit(code=1)


@app.command("import")
def import_cmd(
    file: Path = typer.Argument(..., exists=True, dir_okay=False, help="Export file to import"),
    fmt: str = typer.Option(..., "--format", "-f", help=f"One of: {' | '.join(FORMATS)}"),
    mapping: Optional[Path] = typer.Option(
        None, help="Mapping TOML (default: ~/.alfredo/import_mapping.toml if present)"
    ),
    lang: Optional[str] = typer.Option(
        None, help="Language code of the imported text (default: storage_lang from config.toml)"
    ),
) -> None:
    """Import an external memory export (Claude memory, Perplexity, generic JSON, Markdown)."""
    if fmt not in FORMATS:
        raise typer.BadParameter(f"--format must be one of: {', '.join(FORMATS)}")
    svc = MemoryService()
    rules = load_mapping(mapping, svc.config)
    res = import_file(svc, file, fmt=fmt, mapping=rules, lang=lang)
    console.print("[bold green]✓ Import complete[/bold green]")
    console.print(res)


@app.command("install-skills")
def install_skills(
    mode: str = typer.Option("auto", help="auto (symlink on macOS/Linux, copy on Windows) | copy | symlink"),
    force: bool = typer.Option(
        False, "--force", help="Replace skill folders that already exist (deletes local edits)."
    ),
) -> None:
    """Install the /alfredo-listen and /alfredo-dream skills into ~/.agents/skills/ (shared agent skills folder).

    For Claude Code, Codex, Claude Desktop or LM Studio, prefer `alfredo setup-agent`, which also
    registers the MCP server.
    """
    dest_root = Path.home() / ".agents" / "skills"
    for skill_dir in iter_skill_dirs():
        try:
            target = install_skill(skill_dir, dest_root, mode=mode, force=force)
        except SkillExistsError as exc:
            console.print(
                f"[yellow]Skipped (already exists, use --force to replace):[/yellow] {exc.target}"
            )
            continue
        console.print(f"[green]✓ Installed skill:[/green] {target}")


@app.command("setup-agent")
def setup_agent(
    agent: str = typer.Option(
        ...,
        "--agent",
        "-a",
        help="codex | claude | agy | all (the three coding agents) | claude-desktop | lmstudio | jan | cherry | anythingllm",
    ),
    profile: str = typer.Option(
        "personal",
        help="MCP access profile: work | personal | full, or a \\[profiles.<name>] from config.toml",
    ),
    agent_name: Optional[str] = typer.Option(
        None, help="Agent identifier written to the audit log (default: codex, claude-code, agy)"
    ),
    server_name: str = typer.Option(DEFAULT_SERVER_NAME, help="MCP server name in the agent config"),
    skills: bool = typer.Option(True, "--skills/--no-skills", help="Install the Alfredo skills"),
    mcp_server: bool = typer.Option(True, "--mcp/--no-mcp", help="Register the Alfredo MCP server"),
    mode: str = typer.Option("auto", help="Skill install mode: auto | copy | symlink"),
    force: bool = typer.Option(
        False, "--force", help="Replace skill folders that already exist (deletes local edits)."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would change without writing"),
    uv_path: Optional[str] = typer.Option(None, help="Absolute path to uv (default: found on PATH)"),
) -> None:
    """Register Alfredo's local stdio MCP server in a coding agent or a desktop chat app."""
    if agent not in (*AGENTS, "all"):
        raise typer.BadParameter(f"--agent must be one of: {', '.join(AGENTS)}, all")
    try:
        known = load_user_settings().access_profiles()
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--profile") from exc
    # `ui` is Studio's trusted-human profile: never hand it to an agent.
    agent_profiles = [n for n, p in known.items() if not p.trusted_human]
    if profile not in agent_profiles:
        raise typer.BadParameter(
            f"--profile must be one of: {', '.join(agent_profiles)}", param_hint="--profile"
        )
    try:
        report = setup_agents(
            expand_agents(agent),
            profile=profile,
            agent_name=agent_name,
            server_name=server_name,
            skills=skills,
            register_mcp=mcp_server,
            skill_mode=mode,
            force_skills=force,
            dry_run=dry_run,
            uv_path=uv_path,
        )
    except (ValueError, RuntimeError, OSError) as exc:
        console.print(f"[bold red]Setup failed:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc
    for action in report.actions:
        mark = "[green]✓[/green]" if action.done else "[yellow]•[/yellow]"
        console.print(f"{mark} [cyan]{action.agent}[/cyan] {action.kind}: {escape(action.description)}")
    if dry_run:
        console.print("[dim]Dry run: nothing was written.[/dim]")
    else:
        console.print("[dim]Restart your agent session to load the new skills and MCP server.[/dim]")


# ----------------------------------------------------------------------
# alfredo embeddings list|show|set|test
# ----------------------------------------------------------------------
embeddings_app = typer.Typer(help="Choose and inspect the embedding provider and model.")
app.add_typer(embeddings_app, name="embeddings")

REMOTE_WARNING = (
    "[bold yellow]Privacy warning:[/bold yellow] this provider is remote. The text of your memories "
    "(titles and contents up to sensitivity '{max_sens}') and of your search queries will be sent to "
    "{url}. 'secret' memories are never sent; items above '{max_sens}' stay FTS-only."
)


@embeddings_app.command("list")
def embeddings_list() -> None:
    """List supported providers, defaults, and where their API key is read from."""
    table = Table(title="Embedding providers")
    for col in ("Provider", "Where", "Default model", "Default base URL", "API key env", "Notes"):
        table.add_column(col)
    for spec in ep.PROVIDERS.values():
        if spec.name == "openai-compatible":
            where = "depends on base_url"
        elif not spec.default_base_url or ep.is_loopback_url(spec.default_base_url):
            where = "local"
        else:
            where = "remote"
        table.add_row(
            spec.name,
            where,
            spec.default_model or "(auto)",
            spec.default_base_url or ("-" if spec.name in ("hash", ep.NO_PROVIDER) else "(required)"),
            spec.api_key_env or "-",
            spec.notes,
        )
    console.print(table)
    console.print("Prompt presets: auto, " + ", ".join(ep.PROMPT_PRESETS))


@embeddings_app.command("show")
def embeddings_show() -> None:
    """Show the resolved embedding configuration and the identity stored in the database."""
    cfg = AlfredoConfig()
    settings = ep.resolve_settings(cfg)
    key_source = ep.get_api_key(settings)[1] if settings.spec.api_key_env else "not needed"
    console.print(f"[bold]Settings file:[/bold] {ep.settings_path(cfg)}")
    rows = [
        ("provider", settings.provider),
        ("model", settings.effective_model or "(auto-detect)"),
        ("base_url", settings.effective_base_url or "-"),
        ("dimensions", str(settings.effective_dimensions)),
        ("prompt_preset", settings.prompt_preset),
        ("remote", str(settings.is_remote)),
        ("allow_remote", str(settings.allow_remote)),
        ("remote_max_sensitivity", settings.remote_max_sensitivity),
        ("api_key", key_source),
    ]
    table = Table(title="Configured")
    table.add_column("Field", style="cyan")
    table.add_column("Value")
    table.add_column("Source", style="dim")
    for name, value in rows:
        table.add_row(name, value, settings.sources.get(name, "default"))
    console.print(table)

    svc = MemoryService(config=cfg)
    st = svc.embedding_status()
    stored = Table(title="Stored in database")
    stored.add_column("Key", style="cyan")
    stored.add_column("Value")
    for k, v in sorted(st["stored"].items()):
        stored.add_row(k, v)
    console.print(stored)
    console.print(f"Status: [bold]{st['status']}[/bold]")
    if st["error"]:
        console.print(f"[red]{st['error']}[/red]")


@embeddings_app.command("set")
def embeddings_set(
    provider: Optional[str] = typer.Option(
        None, help="lmstudio | ollama | openai | voyage | openai-compatible | none (keyword search only)"
    ),
    model: Optional[str] = typer.Option(None, help="Model id (provider default if omitted)"),
    base_url: Optional[str] = typer.Option(None, help="API base URL (provider default if omitted)"),
    dimensions: Optional[int] = typer.Option(
        None, help="Stored vector dimension (Matryoshka truncation)"
    ),
    prompt_preset: Optional[str] = typer.Option(
        None, help="auto | none | embeddinggemma | nomic | e5 | mxbai | qwen3"
    ),
    allow_remote: Optional[bool] = typer.Option(
        None, "--allow-remote/--no-allow-remote", help="Opt in to sending memory text to a remote API"
    ),
    remote_max_sensitivity: Optional[str] = typer.Option(
        None, help="Highest sensitivity sent to a remote provider: public | private | sensitive"
    ),
    api_key_env: Optional[str] = typer.Option(None, help="Env var holding the API key"),
    send_dimensions: Optional[bool] = typer.Option(
        None, "--send-dimensions/--no-send-dimensions", help="Send `dimensions` to the API"
    ),
    store_api_key: bool = typer.Option(
        False, "--store-api-key", help="Prompt for the API key (hidden) and save it in the OS keyring"
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Accept the remote-provider privacy confirmation"
    ),
) -> None:
    """Persist the embedding configuration to ~/.alfredo/embeddings.json (never the API key)."""
    cfg = AlfredoConfig()
    cfg.ensure_dirs()
    try:
        current = ep.EmbeddingSettings(
            **{k: v for k, v in ep.load_settings_file(cfg).items() if v is not None}
        )
    except ep.EmbeddingConfigError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(2)
    if provider is not None and provider != current.provider:
        # Switching provider resets provider-specific fields to the new provider's defaults.
        # The remote opt-in is per provider, so it is reset too.
        current = ep.EmbeddingSettings(
            provider=provider,
            remote_max_sensitivity=current.remote_max_sensitivity,
        )
    updates = {
        "model": model,
        "base_url": base_url,
        "dimensions": dimensions,
        "prompt_preset": prompt_preset,
        "allow_remote": allow_remote,
        "remote_max_sensitivity": remote_max_sensitivity,
        "api_key_env": api_key_env,
        "send_dimensions": send_dimensions,
    }
    for k, v in updates.items():
        if v is not None:
            setattr(current, k, v)
    if current.remote_max_sensitivity not in SENSITIVITY_ORDER or current.remote_max_sensitivity == "secret":
        console.print("[red]remote_max_sensitivity must be public, private or sensitive.[/red]")
        raise typer.Exit(2)
    try:
        current.validate()
    except ep.EmbeddingConfigError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(2)

    if current.is_remote:
        console.print(
            REMOTE_WARNING.format(
                max_sens=current.max_embed_sensitivity, url=current.effective_base_url
            )
        )
        if not current.allow_remote:
            if yes or typer.confirm("Allow sending memory text to this remote provider?", default=False):
                current.allow_remote = True
            else:
                console.print(
                    "[yellow]Saved without remote opt-in: embedding calls will be refused.[/yellow]"
                )

    if current.effective_dimensions is None and current.semantic_enabled:
        console.print(
            f"[red]Unknown dimension for model '{current.effective_model}'.[/red] "
            "Pass --dimensions N (the native size of the model or a smaller Matryoshka size)."
        )
        raise typer.Exit(2)

    if store_api_key:
        key = typer.prompt(f"API key for {current.provider}", hide_input=True)
        where = ep.store_api_key(current.provider, key.strip())
        console.print(f"[green]✓ API key stored in[/green] {where}")

    path = ep.save_settings_file(cfg, current)
    console.print(f"[green]✓ Saved[/green] {path}")
    if not current.semantic_enabled:
        console.print("  none: keyword search only (FTS5), no embeddings are computed or sent anywhere.")
        return
    console.print(
        f"  {current.provider}:{current.effective_model or '(auto-detect)'} "
        f"{current.effective_dimensions}d @ {current.effective_base_url or '-'}"
    )
    console.print(
        "ALFREDO_EMBEDDING_* environment variables still override this file. "
        "If the model, dimension or prompt preset changed, run [bold]alfredo embeddings test[/bold] "
        "then [bold]alfredo reindex[/bold] (vector writes and search are refused until then)."
    )


@embeddings_app.command("test")
def embeddings_test() -> None:
    """Live round trip with a fixed probe text (no memory is sent). Prints dimension and latency."""
    cfg = AlfredoConfig()
    try:
        settings = ep.resolve_settings(cfg)
        if settings.is_remote:
            console.print(
                f"[yellow]Remote provider[/yellow] ({settings.effective_base_url}): "
                "only the fixed probe text is sent."
            )
        provider = ep.build_provider(settings)
        res = ep.probe(provider)
    except ep.EmbeddingUnavailableError as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(1)
    ident = res["identity"]
    console.print(f"[green]✓ {ident.label()}[/green]")
    console.print(
        f"  dim={res['dim']} norm={res['norm']} query={res['query_latency_ms']} ms "
        f"document={res['document_latency_ms']} ms query/document cosine={res['query_document_cosine']}"
    )
    console.print(f"  fingerprint={ident.fingerprint}")


# ----------------------------------------------------------------------
# alfredo doctor
# ----------------------------------------------------------------------
@app.command()
def doctor() -> None:
    """Check the installation (crypto, key, database, embeddings, dialogs, permissions, clients)."""
    from alfredo.doctor import FAIL, OK, WARN, run_checks

    checks = run_checks(AlfredoConfig())
    colors = {OK: "green", WARN: "yellow", FAIL: "red"}
    for c in checks:
        color = colors.get(c.status, "white")
        console.print(f"[{color}]{c.status:<4}[/{color}] [bold]{escape(c.name)}[/bold]: {escape(c.detail)}")
        if c.fix and c.status != OK:
            console.print(f"       fix: [cyan]{escape(c.fix)}[/cyan]")
    fails = sum(c.status == FAIL for c in checks)
    warns = sum(c.status == WARN for c in checks)
    console.print(f"\n{len(checks)} checks: {fails} failed, {warns} warnings.")
    if fails:
        raise typer.Exit(code=1)


# ----------------------------------------------------------------------
# alfredo key export|import
# ----------------------------------------------------------------------
key_app = typer.Typer(help="Back up or restore the database master key (recovery).")
app.add_typer(key_app, name="key")

KEY_EXPORT_PHRASE = "export my key"


def _key_opens_db(cfg: AlfredoConfig, key: str) -> bool:
    from alfredo.portability import RestoreError, verify_backup

    try:
        verify_backup(cfg.db_path, key)
    except RestoreError:
        return False
    return True


@key_app.command("export")
def key_export(
    out: Optional[Path] = typer.Option(
        None, "--out", help="Write the key to this new file (0600) instead of printing it"
    ),
) -> None:
    """Show the master key (or write it to a private file) so you can store it offline."""
    key = security.read_db_key()
    if not key:
        console.print("[red]No master key yet.[/red] Run [bold]alfredo init[/bold] first.")
        raise typer.Exit(code=1)
    console.print(
        "[bold red]WARNING:[/bold red] anyone holding this key and a copy of your database or "
        "backups can read every memory. Keep it offline or in a password manager, never in a "
        "chat, a repository or a synced plain-text note."
    )
    typed = typer.prompt(f'Type "{KEY_EXPORT_PHRASE}" to continue')
    if typed.strip().lower() != KEY_EXPORT_PHRASE:
        console.print("[yellow]Cancelled: confirmation text did not match.[/yellow]")
        raise typer.Exit(code=1)
    if out is not None:
        try:
            path = _write_key_file(out, key)
        except FileExistsError:
            console.print(f"[red]{escape(str(out))} already exists; refusing to overwrite it.[/red]")
            raise typer.Exit(code=1)
        console.print(f"[green]✓ Key written to[/green] {escape(str(path))} (mode 0600).")
        console.print("Restore it later with: [bold]alfredo key import < <file>[/bold]")
        return
    typer.echo(key)


@key_app.command("import")
def key_import(
    force: bool = typer.Option(
        False, "--force", help="Store the key even when no database exists to validate it"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Replace a different key already in the keyring"),
) -> None:
    """Read a master key (stdin or hidden prompt), check it opens the database, store it in the keyring."""
    if sys.stdin.isatty():
        key = typer.prompt("Master key", hide_input=True)
    else:
        key = sys.stdin.read()
    key = key.strip()
    if not key:
        console.print("[red]No key given.[/red]")
        raise typer.Exit(code=1)
    cfg = AlfredoConfig()
    if cfg.db_path.exists():
        if not _key_opens_db(cfg, key):
            console.print(
                f"[red]✗ This key does not open {escape(str(cfg.db_path))}[/red] "
                "(wrong key or not an Alfredo database). Nothing was stored."
            )
            raise typer.Exit(code=1)
        console.print(f"[green]✓ Key opens {escape(str(cfg.db_path))}[/green]")
    elif not force:
        console.print(
            f"[red]No database at {escape(str(cfg.db_path))} to validate the key against.[/red] "
            "Restore one first (alfredo restore <backup> --key-file <file>) or pass --force."
        )
        raise typer.Exit(code=1)
    try:
        existing = None if os.environ.get(security.DB_KEY_ENV) or os.environ.get(security.KEY_FILE_ENV) else security.read_db_key()
    except security.KeyStoreUnavailableError:
        existing = None
    if existing == key:
        console.print("[green]The keyring already holds this key.[/green]")
        return
    if existing and not yes and not typer.confirm(
        "The keyring holds a DIFFERENT key. Databases encrypted with it become unreadable "
        "unless you saved it. Replace it?",
        default=False,
    ):
        raise typer.Exit(code=1)
    security.store_db_key(key)
    console.print("[green]✓ Master key stored in the OS credential store.[/green]")
    if security.get_db_key_source() != "keyring":
        console.print(
            "[yellow]ALFREDO_DB_KEY or ALFREDO_KEY_FILE is set and takes precedence over the keyring.[/yellow]"
        )


# ----------------------------------------------------------------------
# alfredo export / restore
# ----------------------------------------------------------------------
@app.command("export")
def export_cmd(
    fmt: str = typer.Option("json", "--format", "-f", help="json | markdown"),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Write to this new file (0600) instead of stdout"),
    profile: str = typer.Option(
        "full", help="Access profile that scopes the export: work | personal | full, or a \\[profiles.<name>]"
    ),
    include_secret: bool = typer.Option(False, "--include-secret", help="Also export 'secret' memories"),
    history: Optional[bool] = typer.Option(
        None, "--history/--no-history",
        help="Include superseded facts (default: yes for json, no for markdown)",
    ),
) -> None:
    """Export memories as PLAINTEXT JSON or Markdown (grouped by circle and entity)."""
    from alfredo.portability import EXPORT_FORMATS, EXPORT_WARNING, collect_export, to_json, to_markdown, write_private

    if fmt not in EXPORT_FORMATS:
        raise typer.BadParameter(f"--format must be one of: {', '.join(EXPORT_FORMATS)}")
    include_history = (fmt == "json") if history is None else history
    svc = MemoryService()
    try:
        scope = svc.get_profile(profile)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    err_console.print(f"[bold red]{escape(EXPORT_WARNING)}[/bold red]")
    if include_secret:
        err_console.print("[bold red]'secret' memories are included.[/bold red]")
    data = collect_export(
        svc.db, profile=scope, include_secret=include_secret, include_history=include_history
    )
    text = to_json(data) if fmt == "json" else to_markdown(data)
    svc.record_audit_event(
        agent_name="alfredo-cli",
        profile_name=profile,
        action="export",
        target_type="export",
        circle="all",
        sensitivity="secret" if include_secret else None,
        summary=(
            f"plaintext {fmt} export: {len(data['facts'])} facts, {len(data['entities'])} entities, "
            f"{len(data['episodes'])} episodes" + (", secret included" if include_secret else "")
        ),
    )
    if out is None:
        typer.echo(text, nl=False)
        return
    try:
        path = write_private(out, text)
    except FileExistsError:
        console.print(f"[red]{escape(str(out))} already exists; refusing to overwrite it.[/red]")
        raise typer.Exit(code=1)
    err_console.print(f"[green]✓ Exported to[/green] {escape(str(path))} (mode 0600)")


@app.command()
def restore(
    backup_file: Path = typer.Argument(..., exists=True, dir_okay=False, help="Encrypted backup (.db) to restore"),
    key_file: Optional[Path] = typer.Option(
        None, "--key-file", help="File holding the backup's key (default: the current master key)"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation"),
) -> None:
    """Replace the database with an encrypted backup (the current database is backed up first).

    Stop every other Alfredo process (MCP servers, Studio) before running this.
    """
    from alfredo.db import SCHEMA_VERSION
    from alfredo.portability import RestoreError, restore_backup, verify_backup

    cfg = AlfredoConfig()
    try:
        current_key = security.read_db_key()
    except security.KeyStoreUnavailableError:
        current_key = None
    key = security.read_key_file(key_file) if key_file else current_key
    if not key:
        console.print("[red]No key to open the backup.[/red] Pass --key-file <file> (see alfredo key export).")
        raise typer.Exit(code=1)
    try:
        counts = verify_backup(backup_file, key)
    except RestoreError as exc:
        console.print(f"[red]✗ {escape(str(exc))}[/red]")
        raise typer.Exit(code=1)
    console.print(
        f"[green]✓ Backup opens[/green]: {counts['facts']} facts, {counts['entities']} entities, "
        f"{counts['episodes']} episodes, {counts['relations']} relations "
        f"(schema v{counts['schema_version']})"
    )
    if not yes and not typer.confirm(f"Replace {cfg.db_path} with this backup?", default=False):
        raise typer.Exit(code=1)
    try:
        res = restore_backup(backup_file, config=cfg, key=key, current_key=current_key)
    except RestoreError as exc:
        console.print(f"[red]✗ {escape(str(exc))}[/red]")
        raise typer.Exit(code=1)
    if res.previous_backup:
        console.print(f"[green]✓ Previous database saved:[/green] {escape(str(res.previous_backup))}")
    console.print(f"[green]✓ Restored[/green] {escape(str(res.db_path))}")
    if res.schema_version < SCHEMA_VERSION:
        console.print(
            f"[yellow]This backup uses schema v{res.schema_version}; this Alfredo uses "
            f"v{SCHEMA_VERSION}.[/yellow] The pending migrations run on the next start (e.g. "
            "[bold]alfredo status[/bold]), after an automatic pre-migration backup in "
            f"{escape(str(cfg.backup_dir))}."
        )
    if key != current_key:
        console.print(
            "[yellow]The restored database uses the key from --key-file.[/yellow] Store it so "
            "Alfredo can open it: [bold]alfredo key import < <key file>[/bold]"
        )


# ----------------------------------------------------------------------
# alfredo uninstall
# ----------------------------------------------------------------------
def _purge_actions(cfg: AlfredoConfig) -> list[tuple[str, object]]:
    import shutil

    import keyring
    from keyring.errors import KeyringError, PasswordDeleteError

    def drop(service: str, account: str) -> None:
        try:
            keyring.delete_password(service, account)
        except (PasswordDeleteError, KeyringError):
            pass

    entries = [(security.KEYCHAIN_SERVICE, security.KEYCHAIN_ACCOUNT), (remote.TOKEN_SERVICE, remote.TOKEN_ACCOUNT)]
    entries += [(ep.KEYRING_SERVICE, name) for name in ep.PROVIDERS]
    actions: list[tuple[str, object]] = [
        (
            "delete keyring entries: master key, remote token, embedding API keys",
            lambda: [drop(s, a) for s, a in entries],
        )
    ]
    home = cfg.home_dir.expanduser().resolve()
    if home.exists():
        if home in (Path.home().resolve(), Path(home.anchor)):
            raise typer.BadParameter(f"Refusing to delete {home}: ALFREDO_HOME looks wrong.")
        actions.append((f"delete data folder {home} (database, backups, settings)", lambda: shutil.rmtree(home)))
    return actions


@app.command()
def uninstall(
    purge: bool = typer.Option(
        False, "--purge", help="Also delete the keyring entries and the data folder (IRREVERSIBLE)"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Apply the changes (default: dry run)"),
    server_name: str = typer.Option(DEFAULT_SERVER_NAME, help="MCP server name used at setup"),
) -> None:
    """Remove Alfredo from client configs and skill folders; --purge also deletes keys and data."""
    cfg = AlfredoConfig()
    planned: list[tuple[str, object]] = [
        (f"{a.target}: {a.description}", a.run) for a in plan_uninstall(server_name=server_name)
    ]
    if purge:
        planned += _purge_actions(cfg)
    if not planned:
        console.print("Nothing to remove.")
        return
    console.print("[bold]Planned actions:[/bold]")
    for desc, _ in planned:
        console.print(f"  • {escape(desc)}")
    if purge:
        console.print(
            "[bold red]--purge cannot be undone.[/bold red] Without the master key, every backup "
            "(including cloud copies) becomes unreadable. Consider [bold]alfredo export[/bold], "
            "[bold]alfredo backup[/bold] and [bold]alfredo key export[/bold] first."
        )
    if not yes:
        console.print("[dim]Dry run: nothing changed. Re-run with --yes to apply.[/dim]")
        return
    if purge and sys.stdin.isatty() and typer.confirm(
        "Export a plaintext JSON copy of your memories before deleting them?", default=True
    ):
        target = Path(typer.prompt("Export file", default=str(Path.home() / "alfredo-export.json")))
        _call_command(export_cmd, fmt="json", out=target, include_secret=True, history=True)
    for desc, run in planned:
        run()  # type: ignore[operator]
        console.print(f"[green]✓[/green] {escape(desc)}")
    console.print("[dim]Config files were backed up next to themselves (*.alfredo.bak).[/dim]")


# ----------------------------------------------------------------------
# alfredo demo init|ui|tour
# ----------------------------------------------------------------------
demo_app = typer.Typer(
    help="Fictitious demo in a separate home (~/.alfredo-demo): seed it, open Studio, take the tour."
)
app.add_typer(demo_app, name="demo")

DEMO_HOME_HELP = "Demo home (default: ~/.alfredo-demo). The real Alfredo home is always refused."


def _demo_fail(exc: Exception) -> None:
    console.print(f"[bold red]Demo error:[/bold red] {escape(str(exc))}")
    raise typer.Exit(code=1)


@demo_app.command("init")
def demo_init(
    home: Optional[Path] = typer.Option(None, "--home", help=DEMO_HOME_HELP),
    force: bool = typer.Option(False, "--force", help="Delete the existing demo database and reseed it"),
    embedding: str = typer.Option(
        "configured",
        "--embedding",
        help="configured (your embedding provider, must be reachable) | hash (offline, demo-only vectors)",
    ),
) -> None:
    """Create the demo home and seed the fictitious dataset through the MemoryService API."""
    from alfredo.demo import DemoError, init_demo

    try:
        info = init_demo(
            home,
            embedding=embedding,
            force=force,
            progress=lambda step: console.print(f"[dim]  seeding {step}...[/dim]"),
        )
    except DemoError as exc:
        _demo_fail(exc)
        return
    if info.status == "exists":
        console.print(
            f"[yellow]Demo already initialized[/yellow] in {escape(str(info.home))} "
            "(nothing changed). Use --force to reseed."
        )
    else:
        console.print(f"[bold green]✓ Demo ready[/bold green] in [cyan]{escape(str(info.home))}[/cyan]")
    for warning in info.warnings:
        console.print(f"[bold yellow]{escape(warning)}[/bold yellow]")
    c = info.counts
    if c:
        console.print(
            f"  {c.get('facts', 0)} facts ({c.get('superseded', 0)} superseding older versions), "
            f"{c.get('entities', 0)} entities, {c.get('relations', 0)} relations, "
            f"{c.get('episodes', 0)} journal episodes, {c.get('audit_events', 0)} simulated agent events"
        )
    console.print(f"  Embeddings: [cyan]{escape(info.embedding)}[/cyan]")
    console.print("  Next: [bold]alfredo demo tour[/bold] then [bold]alfredo demo ui[/bold]")


@demo_app.command("ui")
def demo_ui(
    home: Optional[Path] = typer.Option(None, "--home", help=DEMO_HOME_HELP),
    port: int = typer.Option(8778, help="Local port for the demo Studio"),
    host: str = typer.Option("127.0.0.1", help="Bind host"),
    open_browser: bool = typer.Option(
        True, "--open/--no-open", help="Open the browser automatically"
    ),
) -> None:
    """Launch Alfredo Studio on the demo home (your real memory is not opened)."""
    from alfredo.demo import DemoError, demo_config, open_demo_service
    from alfredo.demo.seed import activate_demo_env, demo_db_key

    try:
        svc = open_demo_service(home)
    except DemoError as exc:
        _demo_fail(exc)
        return
    if not is_loopback_host(host):
        console.print(
            f"[bold red]Refusing to bind {host!r}:[/bold red] the demo Studio only listens on "
            "loopback (127.0.0.1, localhost, ::1)."
        )
        raise typer.Exit(code=2)
    demo_home = svc.config.home_dir
    activate_demo_env(demo_home)
    token = generate_session_token()
    web_app = create_web_app(
        config=demo_config(demo_home),
        db_key=demo_db_key(demo_home),
        session_token=token,
        allowed_hosts={host.strip("[]").lower()},
        port=port,
    )
    display_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    url = f"http://{display_host}:{port}/?{TOKEN_QUERY_PARAM}={token}"
    console.print(
        f"[bold cyan]Alfredo Studio (demo)[/bold cyan] on {escape(str(demo_home))} at {url}"
    )
    console.print("[dim]The token is valid until this process stops.[/dim]")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    uvicorn.run(web_app, host=host, port=port, log_level="warning", server_header=False)


@demo_app.command("tour")
def demo_tour(
    home: Optional[Path] = typer.Option(None, "--home", help=DEMO_HOME_HELP),
) -> None:
    """Compare what a work vs a personal agent retrieves for the same questions."""
    from alfredo.demo import DemoError, open_demo_service, run_tour

    try:
        svc = open_demo_service(home)
    except DemoError as exc:
        _demo_fail(exc)
        return
    typer.echo(run_tour(svc))


if __name__ == "__main__":
    app()
