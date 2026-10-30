"""Splitwise API v3.0 calls, sent through the browser bridge."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .bridge import Bridge


class SplitwiseError(ToolError):
    """Splitwise rejected a request."""


class NotLoggedInError(SplitwiseError):
    """The browser session is not signed in to Splitwise."""


def _error_messages(errors: Any) -> list[str]:
    """Flatten Splitwise's error shapes ({"base": [...]}, [...], "...") into messages."""
    if not errors:
        return []
    if isinstance(errors, str):
        return [errors]
    if isinstance(errors, list):
        return [m for item in errors for m in _error_messages(item)]
    if isinstance(errors, dict):
        messages = []
        for field, value in errors.items():
            for m in _error_messages(value):
                messages.append(m if field == "base" else f"{field} {m}")
        return messages
    return [str(errors)]


class SplitwiseClient:
    def __init__(self, bridge: Bridge, login_hint: str = ""):
        self.bridge = bridge
        self.login_hint = login_hint

    async def get(self, path: str, **query: Any) -> dict[str, Any]:
        query = {k: v for k, v in query.items() if v is not None}
        return self._check(await self.bridge.request("GET", path, query=query))

    async def post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = {k: v for k, v in (body or {}).items() if v is not None}
        return self._check(await self.bridge.request("POST", path, body=body))

    def _check(self, reply: dict[str, Any]) -> dict[str, Any]:
        status = reply.get("status")
        data = reply.get("data")
        if status == 401:
            raise NotLoggedInError(
                "Chromium is not signed in to Splitwise. " + (self.login_hint or "Sign in through the noVNC page.")
            )
        if not isinstance(data, dict):
            snippet = (reply.get("text") or "").strip()[:200]
            raise SplitwiseError(f"Splitwise returned HTTP {status} with a non-JSON body: {snippet!r}")

        messages = _error_messages(data.get("errors") or data.get("error"))
        if status and status >= 400:
            raise SplitwiseError(f"Splitwise returned HTTP {status}: {'; '.join(messages) or 'no details'}")
        # Writes report failure in a 200 body: {"success": false, "errors": {...}}.
        if messages or data.get("success") is False:
            raise SplitwiseError("Splitwise rejected the request: " + ("; ".join(messages) or "no details"))
        return data
