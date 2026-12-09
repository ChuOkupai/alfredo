"""HTTP hardening for Alfredo Studio: Host allowlist, session token, Origin check, headers.

Threat model: the Studio exposes the decrypted database with full (secret) access, so
it must only answer the local human owner. Any web page open in the same browser,
any other local user on a shared machine, and any LAN peer are untrusted.

- Host allowlist: blocks DNS rebinding (an attacker domain resolving to 127.0.0.1).
- Per-launch random session token: printed once in the terminal URL, exchanged for an
  HttpOnly SameSite=Strict cookie, and required on every /api route.
- Origin / Sec-Fetch-Site check on state-changing methods: blocks cross-site requests.
- Security headers: strict CSP, no framing, no MIME sniffing, no referrer.
"""

from __future__ import annotations

import hmac
import ipaddress
import secrets
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

SESSION_COOKIE = "alfredo_studio_session"
TOKEN_QUERY_PARAM = "token"
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
SAFE_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})

# Inline style attributes are used by the Studio markup, so styles allow 'unsafe-inline';
# scripts never do (no inline script, no eval), which is what blocks injected XSS payloads.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)
SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
}

LOGIN_REQUIRED_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Alfredo Studio</title></head>
<body style="font-family:system-ui;margin:3rem;max-width:40rem">
<h1>Alfredo Studio is locked</h1>
<p>Open the full URL printed in the terminal by <code>alfredo ui</code>
(it contains a one-time session token). Restarting <code>alfredo ui</code> issues a new token.</p>
</body></html>
"""


def generate_session_token() -> str:
    return secrets.token_urlsafe(32)


def is_loopback_host(host: str) -> bool:
    host = host.strip().strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def split_host_header(value: str) -> tuple[str, int | None]:
    """Parse a Host header ("127.0.0.1:8777", "[::1]:8777", "localhost") safely."""
    value = value.strip().lower()
    if not value:
        return "", None
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return "", None
        host = value[1:end]
        rest = value[end + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return (host, None) if not rest else ("", None)
    if value.count(":") == 1:
        host, port = value.split(":")
        return (host, int(port)) if port.isdigit() else ("", None)
    if ":" in value:  # bare IPv6 without brackets is not a valid Host header
        return "", None
    return value, None


class StudioGuard:
    """Pure-ASGI-friendly request checks, used from a FastAPI http middleware."""

    def __init__(
        self,
        *,
        session_token: str,
        allowed_hosts: set[str] | None = None,
        port: int | None = None,
    ) -> None:
        self.session_token = session_token
        self.allowed_hosts = {h.strip("[]").lower() for h in (allowed_hosts or set())} | set(
            LOOPBACK_HOSTS
        )
        self.port = port

    # -- checks ------------------------------------------------------------
    def host_ok(self, request: Request) -> bool:
        host, port = split_host_header(request.headers.get("host", ""))
        if not host or host not in self.allowed_hosts:
            return False
        if self.port is not None and port is not None and port != self.port:
            return False
        return True

    def token_matches(self, candidate: str | None) -> bool:
        if not candidate:
            return False
        return hmac.compare_digest(candidate.encode("utf-8"), self.session_token.encode("utf-8"))

    def authenticated(self, request: Request) -> bool:
        if self.token_matches(request.cookies.get(SESSION_COOKIE)):
            return True
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return self.token_matches(auth[7:].strip())
        return False

    def origin_ok(self, request: Request) -> bool:
        """Same-origin check for state-changing requests."""
        if request.method.upper() in SAFE_METHODS:
            return True
        origin = request.headers.get("origin")
        if origin is not None:
            if origin == "null":
                return False
            parts = urlsplit(origin)
            return parts.scheme in ("http", "https") and parts.netloc.lower() == request.headers.get(
                "host", ""
            ).lower()
        fetch_site = request.headers.get("sec-fetch-site")
        if fetch_site is not None:
            return fetch_site in ("same-origin", "none")
        # Non-browser clients (curl, scripts) send neither header; they still need the token.
        return True

    # -- middleware --------------------------------------------------------
    async def __call__(self, request: Request, call_next) -> Response:
        response = await self._dispatch(request, call_next)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    async def _dispatch(self, request: Request, call_next) -> Response:
        if not self.host_ok(request):
            return JSONResponse({"detail": "Invalid Host header"}, status_code=400)
        if not self.origin_ok(request):
            return JSONResponse({"detail": "Cross-origin request blocked"}, status_code=403)

        path = request.url.path
        if path in ("/", "/index.html"):
            supplied = request.query_params.get(TOKEN_QUERY_PARAM)
            if supplied is not None:
                if not self.token_matches(supplied):
                    return HTMLResponse(LOGIN_REQUIRED_HTML, status_code=401)
                # Exchange the URL token for a cookie and drop it from the address bar.
                redirect = RedirectResponse("/", status_code=303)
                redirect.set_cookie(
                    SESSION_COOKIE,
                    self.session_token,
                    httponly=True,
                    samesite="strict",
                    secure=request.url.scheme == "https",
                    path="/",
                )
                return redirect
            if not self.authenticated(request):
                return HTMLResponse(LOGIN_REQUIRED_HTML, status_code=401)
        elif path.startswith("/api/") or path == "/api":
            if not self.authenticated(request):
                return JSONResponse({"detail": "Authentication required"}, status_code=401)
        return await call_next(request)
