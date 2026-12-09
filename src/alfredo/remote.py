"""Opt-in remote MCP access: bearer token, HTTP transport guards, and tunnel helpers.

Alfredo is local by default (stdio). The HTTP transport exists only so that web chat apps
(Claude.ai custom connectors, Mistral Le Chat) can reach the server through a tunnel. It is
off unless the user starts it explicitly, and it always runs with the `remote` access profile.

The bearer token is a random secret kept in the OS credential store (service
`alfredo.remote`), never in a file, and compared in constant time.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import secrets
import shutil
import subprocess
from dataclasses import dataclass
from typing import Callable, Sequence

import httpx
import keyring
from keyring.errors import KeyringError

from fastmcp.server.auth import AccessToken, TokenVerifier

TOKEN_SERVICE = "alfredo.remote"
TOKEN_ACCOUNT = "mcp-bearer-token"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_PATH = "/mcp"
REMOTE_PROFILE = "remote"
TUNNEL_PROVIDERS: tuple[str, ...] = ("tailscale", "cloudflared")

PRIVACY_WARNING = (
    "REMOTE ACCESS IS ON. Read this before connecting a web chat app:\n"
    "  1. The chat provider (Anthropic, Mistral, ...) receives every memory the model retrieves "
    "and every memory it writes, and may keep them under its own retention policy.\n"
    "  2. Through the tunnel, your encrypted database is reachable from the internet by anyone "
    "holding the bearer token. Keep the token secret, and run `alfredo token rotate` if it leaks.\n"
    "  3. The 'remote' profile only exposes 'public' and 'private' memories, never shows approval "
    "dialogs, and only allows logging episodes and adding facts.\n"
    "  4. Stop this server (Ctrl+C) and the tunnel when you are done. Local stdio access stays "
    "the default and the safest path."
)


class RemoteSetupError(RuntimeError):
    """Raised when the remote transport or the tunnel cannot be started safely."""


# ----------------------------------------------------------------------
# Token management (OS credential store)
# ----------------------------------------------------------------------
def generate_token() -> str:
    return secrets.token_urlsafe(32)


def token_id(token: str) -> str:
    """Short, non-reversible identifier of a token, safe to print and to log."""
    return "tok_" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:10]


def load_token() -> str | None:
    try:
        return keyring.get_password(TOKEN_SERVICE, TOKEN_ACCOUNT)
    except KeyringError as exc:
        raise RemoteSetupError(f"Cannot read the remote token from the OS credential store: {exc}") from exc


def store_token(token: str) -> None:
    try:
        keyring.set_password(TOKEN_SERVICE, TOKEN_ACCOUNT, token)
    except KeyringError as exc:
        raise RemoteSetupError(f"Cannot store the remote token in the OS credential store: {exc}") from exc


def get_or_create_token() -> str:
    existing = load_token()
    if existing:
        return existing
    token = generate_token()
    store_token(token)
    return token


def rotate_token() -> str:
    token = generate_token()
    store_token(token)
    return token


def tokens_match(candidate: str, expected: str) -> bool:
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


class BearerTokenVerifier(TokenVerifier):
    """Single static bearer token, compared in constant time (unlike a dict lookup)."""

    def __init__(self, token: str) -> None:
        if not token or len(token) < 32:
            raise RemoteSetupError("Refusing to start with an empty or short bearer token.")
        super().__init__()
        self._token = token
        self.token_id = token_id(token)

    async def verify_token(self, token: str) -> AccessToken | None:
        if not tokens_match(token or "", self._token):
            return None
        return AccessToken(token=token, client_id=self.token_id, scopes=[])


# ----------------------------------------------------------------------
# HTTP transport guards
# ----------------------------------------------------------------------
def is_loopback(host: str) -> bool:
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def normalize_path(path: str) -> str:
    path = "/" + path.strip().strip("/")
    return path


def validate_http_options(*, host: str, auth: str, profile: str, allowed_hosts: Sequence[str]) -> None:
    """Refuse every HTTP configuration that could expose memories without a token."""
    if auth not in ("token", "none"):
        raise RemoteSetupError("--auth must be 'token' or 'none'.")
    if profile != REMOTE_PROFILE:
        raise RemoteSetupError(
            f"The HTTP transport only runs with the '{REMOTE_PROFILE}' profile (got '{profile}'). "
            "Use stdio for local agents."
        )
    if auth != "token":
        if not is_loopback(host):
            raise RemoteSetupError(
                f"Refusing to listen on non-loopback host '{host}' without --auth token."
            )
        if allowed_hosts:
            raise RemoteSetupError(
                "--allowed-host is for tunnels, and tunnels require --auth token."
            )


# ----------------------------------------------------------------------
# Tunnel helpers (`alfredo tunnel`)
# ----------------------------------------------------------------------
Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


@dataclass
class ProbeResult:
    reachable: bool
    status_without_token: int | None = None
    status_with_token: int | None = None
    status_with_public_host: int | None = None


def probe_server(
    *,
    port: int,
    path: str,
    token: str,
    public_host: str | None = None,
    client: httpx.Client | None = None,
) -> ProbeResult:
    """Check that the local server is up, rejects anonymous calls, and accepts the token."""
    url = f"http://127.0.0.1:{port}{normalize_path(path)}"
    own = client is None
    client = client or httpx.Client(timeout=5.0)
    headers = {"Accept": "application/json, text/event-stream"}
    try:
        try:
            anon = client.get(url, headers=headers)
        except httpx.HTTPError:
            return ProbeResult(reachable=False)
        authed = client.get(url, headers={**headers, "Authorization": f"Bearer {token}"})
        public = None
        if public_host:
            public = client.get(
                url,
                headers={**headers, "Authorization": f"Bearer {token}", "Host": public_host},
            ).status_code
        return ProbeResult(True, anon.status_code, authed.status_code, public)
    finally:
        if own:
            client.close()


def check_probe(result: ProbeResult, *, port: int, public_host: str | None, allowed_host_hint: str) -> None:
    if not result.reachable:
        raise RemoteSetupError(
            f"No Alfredo server on 127.0.0.1:{port}. Start it first:\n"
            f"  uv run alfredo mcp --transport http --port {port} --auth token "
            f"--allowed-host '{allowed_host_hint}'"
        )
    if result.status_without_token != 401:
        raise RemoteSetupError(
            "The local server answered without a bearer token "
            f"(HTTP {result.status_without_token}). Refusing to expose it: restart it with --auth token."
        )
    if result.status_with_token in (401, 403):
        raise RemoteSetupError(
            "The local server rejected the stored token. Restart it after `alfredo token rotate` "
            "so both use the same token."
        )
    if public_host and result.status_with_public_host == 421:
        raise RemoteSetupError(
            f"The local server rejects the public Host header '{public_host}'. Restart it with:\n"
            f"  uv run alfredo mcp --transport http --port {port} --auth token "
            f"--allowed-host '{allowed_host_hint}'"
        )


def tailscale_dns_name(runner: Runner, binary: str) -> str:
    res = runner([binary, "status", "--json"])
    if res.returncode != 0:
        raise RemoteSetupError(f"`tailscale status` failed: {(res.stderr or res.stdout).strip()}")
    try:
        name = json.loads(res.stdout)["Self"]["DNSName"].rstrip(".")
    except (ValueError, KeyError, TypeError) as exc:
        raise RemoteSetupError("Could not read this machine's Tailscale DNS name.") from exc
    if not name:
        raise RemoteSetupError("MagicDNS looks disabled: Tailscale Funnel needs a *.ts.net name.")
    return name


def tailscale_funnel_command(binary: str, port: int) -> list[str]:
    return [binary, "funnel", "--bg", str(port)]


def cloudflared_command(binary: str, port: int) -> list[str]:
    return [binary, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"]


def find_binary(provider: str, which: Callable[[str], str | None] = shutil.which) -> str:
    if provider not in TUNNEL_PROVIDERS:
        raise RemoteSetupError(f"Unknown tunnel provider '{provider}'. Choose: {', '.join(TUNNEL_PROVIDERS)}.")
    found = which(provider)
    if not found:
        hints = {
            "tailscale": "https://tailscale.com/download (Funnel must be enabled in your tailnet policy)",
            "cloudflared": "https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/",
        }
        raise RemoteSetupError(
            f"`{provider}` was not found on PATH. Alfredo does not install it for you: {hints[provider]}"
        )
    return found


def connector_instructions(url: str, token: str) -> str:
    return (
        f"Server URL:   {url}\n"
        f"Header:       Authorization: Bearer {token}\n"
        "Paste both in Claude.ai (Settings > Connectors > Add custom connector) or in Le Chat "
        "(custom MCP connector with a Bearer token)."
    )
