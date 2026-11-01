"""OAuth sign-in for remote MCP clients such as claude.ai custom connectors.

claude.ai can't send a fixed bearer token, so the server acts as its own OAuth
authorization server: clients register themselves (dynamic client
registration), send the user to /login, and the user proves they own this
server by typing MCP_LOGIN_PASSWORD. The static MCP_AUTH_TOKEN keeps working
as a bearer token for LAN clients like Claude Code.

Clients and tokens are kept in a JSON file on the /data volume so connected
apps stay signed in across restarts. Tokens are stored only as SHA-256 hashes.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

log = logging.getLogger(__name__)

ACCESS_TOKEN_TTL = 24 * 3600
REFRESH_TOKEN_TTL = 180 * 24 * 3600
AUTH_CODE_TTL = 300
LOGIN_REQUEST_TTL = 900

# Failed password attempts allowed per client IP, and in total, per window.
FAIL_WINDOW = 900
MAX_FAILS_PER_IP = 5
MAX_FAILS_TOTAL = 20


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class PasswordOAuthProvider:
    """OAuthAuthorizationServerProvider whose only sign-in is a single password."""

    def __init__(self, store_path: Path, password: str, public_url: str, static_token: str = ""):
        self.store_path = store_path
        self.password = password.encode()
        self.public_url = public_url.rstrip("/")
        self.static_token = static_token.encode()
        self._pending: dict[str, tuple[float, str, AuthorizationParams]] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._fails: dict[str, deque[float]] = defaultdict(deque)
        self._all_fails: deque[float] = deque()
        self._clients: dict[str, dict[str, Any]] = {}
        self._access: dict[str, dict[str, Any]] = {}
        self._refresh: dict[str, dict[str, Any]] = {}
        self._load()

    # --- persistence ---

    def _load(self) -> None:
        if not self.store_path.exists():
            return
        try:
            data = json.loads(self.store_path.read_text())
        except (OSError, ValueError):
            log.exception("Could not read %s; starting with no OAuth clients", self.store_path)
            return
        self._clients = data.get("clients", {})
        self._access = data.get("access_tokens", {})
        self._refresh = data.get("refresh_tokens", {})
        self._prune()

    def _save(self) -> None:
        self._prune()
        data = {"clients": self._clients, "access_tokens": self._access, "refresh_tokens": self._refresh}
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.store_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, self.store_path)

    def _prune(self) -> None:
        now = time.time()
        for table in (self._access, self._refresh):
            for key in [k for k, v in table.items() if v["expires_at"] < now]:
                del table[key]
        for key in [k for k, (expires, _, _) in self._pending.items() if expires < now]:
            del self._pending[key]
        for key in [k for k, c in self._codes.items() if c.expires_at < now]:
            del self._codes[key]

    # --- clients ---

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = self._clients.get(client_id)
        return OAuthClientInformationFull.model_validate(data) if data else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self._clients[client_info.client_id] = client_info.model_dump(mode="json", exclude_none=True)
        self._save()
        log.info("Registered OAuth client %s (%s)", client_info.client_id, client_info.client_name or "unnamed")

    # --- authorization ---

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        request_id = secrets.token_urlsafe(24)
        self._pending[request_id] = (time.time() + LOGIN_REQUEST_TTL, client.client_id, params)
        return f"{self.public_url}/login?request={request_id}"

    async def login_page(self, request: Request) -> Response:
        """GET shows the password form; POST checks it and redirects back to the client."""
        self._prune()
        form = await request.form() if request.method == "POST" else {}
        request_id = str(form.get("request") or request.query_params.get("request") or "")
        pending = self._pending.get(request_id)
        if pending is None:
            return _page("This sign-in link has expired. Go back to the app and connect again.", status=400)
        _, client_id, params = pending
        client = await self.get_client(client_id)
        client_name = (client.client_name if client else None) or "An app"

        if request.method == "GET":
            return _login_form(request_id, client_name)

        ip = request.client.host if request.client else "unknown"
        if self._locked_out(ip):
            return _login_form(request_id, client_name, "Too many wrong passwords. Try again in 15 minutes.", 429)
        if not hmac.compare_digest(str(form.get("password") or "").encode(), self.password):
            self._record_fail(ip)
            log.warning("Wrong sign-in password from %s", ip)
            return _login_form(request_id, client_name, "Wrong password.", 401)

        del self._pending[request_id]
        code = secrets.token_urlsafe(32)
        self._codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=time.time() + AUTH_CODE_TTL,
            client_id=client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject="owner",
        )
        log.info("Signed in %s from %s", client_name, ip)
        return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), 302)

    def _locked_out(self, ip: str) -> bool:
        cutoff = time.time() - FAIL_WINDOW
        for q in (self._fails[ip], self._all_fails):
            while q and q[0] < cutoff:
                q.popleft()
        return len(self._fails[ip]) >= MAX_FAILS_PER_IP or len(self._all_fails) >= MAX_FAILS_TOTAL

    def _record_fail(self, ip: str) -> None:
        now = time.time()
        self._fails[ip].append(now)
        self._all_fails.append(now)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self._codes.get(authorization_code)
        if code and code.client_id == client.client_id and code.expires_at > time.time():
            return code
        return None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        self._codes.pop(authorization_code.code, None)
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    # --- tokens ---

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        now = int(time.time())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        grant = {"client_id": client_id, "scopes": scopes, "resource": resource}
        self._access[_hash(access)] = {**grant, "expires_at": now + ACCESS_TOKEN_TTL}
        self._refresh[_hash(refresh)] = {**grant, "expires_at": now + REFRESH_TOKEN_TTL}
        self._save()
        return OAuthToken(
            access_token=access,
            expires_in=ACCESS_TOKEN_TTL,
            refresh_token=refresh,
            scope=" ".join(scopes) or None,
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        data = self._refresh.get(_hash(refresh_token))
        if not data or data["client_id"] != client.client_id or data["expires_at"] < time.time():
            return None
        return RefreshToken(token=refresh_token, **data, subject="owner")

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        # Rotate: the old refresh token stops working once used.
        self._refresh.pop(_hash(refresh_token.token), None)
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        if self.static_token and hmac.compare_digest(token.encode(), self.static_token):
            return AccessToken(token=token, client_id="static-token", scopes=[], subject="owner")
        data = self._access.get(_hash(token))
        if not data or data["expires_at"] < time.time():
            return None
        return AccessToken(token=token, **data, subject="owner")

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self._access.pop(_hash(token.token), None)
        self._refresh.pop(_hash(token.token), None)
        self._save()


# --- pages ---------------------------------------------------------------

_STYLE = """
:root { color-scheme: light dark; --bg:#f4f6f6; --card:#fff; --text:#1d2626; --muted:#5f6b6d;
        --accent:#1f6f5c; --border:#d5dbdc; --error:#b3261e; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#121717; --card:#1c2323; --text:#e6ecec; --muted:#9aa7a8; --accent:#4fb89c;
          --border:#2e3838; --error:#f2b8b5; } }
* { box-sizing: border-box; }
body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
       padding:16px; background:var(--bg); color:var(--text);
       font:16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { width:100%; max-width:380px; background:var(--card); border:1px solid var(--border);
       border-radius:12px; padding:28px 24px; }
h1 { font-size:20px; margin:0 0 6px; }
p { margin:0 0 18px; color:var(--muted); }
label { display:block; font-size:14px; font-weight:600; margin-bottom:6px; }
input[type=password] { width:100%; padding:10px 12px; font:inherit; color:inherit; background:transparent;
       border:1px solid var(--border); border-radius:8px; }
input[type=password]:focus { outline:2px solid var(--accent); outline-offset:1px; }
button { width:100%; margin-top:16px; padding:11px; font:inherit; font-weight:600; color:#fff;
         background:var(--accent); border:0; border-radius:8px; cursor:pointer; }
.error { color:var(--error); margin:12px 0 0; font-size:14px; }
"""


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>Splitwise MCP sign-in</title><style>{_STYLE}</style></head>"
        f"<body><main>{body}</main></body></html>",
        status_code=status,
        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"},
    )


def _login_form(request_id: str, client_name: str, error: str = "", status: int = 200) -> HTMLResponse:
    error_html = f"<p class=error role=alert>{html.escape(error)}</p>" if error else ""
    return _page(
        "<h1>Sign in to Splitwise MCP</h1>"
        f"<p>{html.escape(client_name)} wants to use your Splitwise account through this server.</p>"
        "<form method=post action=/login>"
        f"<input type=hidden name=request value='{html.escape(request_id, quote=True)}'>"
        "<label for=password>Server password</label>"
        "<input id=password name=password type=password autocomplete=current-password required autofocus>"
        f"{error_html}"
        "<button type=submit>Allow access</button>"
        "</form>",
        status,
    )
