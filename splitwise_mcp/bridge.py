"""WebSocket bridge between the MCP server and the Chrome extension.

The extension (running in the container's Chromium) dials in to this server
and executes Splitwise API calls from a logged-in secure.splitwise.com tab,
so requests carry the browser's session cookie and CSRF token.

Protocol (JSON text frames):
  server -> extension  {"type": "request", "id", "method", "path", "query", "body"}
  extension -> server  {"type": "response", "id", "ok", "status", "data", "text"}
                       {"type": "response", "id", "ok": false, "error"}
                       {"type": "hello", "version", "userAgent"}
                       {"type": "ping"}
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

log = logging.getLogger(__name__)


# ToolError, so the MCP SDK passes the message to the model instead of
# replacing it with a generic "Error executing tool".
class BridgeError(ToolError):
    """The extension is unreachable or could not complete a request."""


class Bridge:
    def __init__(self, host: str = "127.0.0.1", port: int = 8765, timeout: float = 45.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.extension_info: dict[str, Any] = {}
        self.connected_at: float | None = None
        self._conn: ServerConnection | None = None
        self._pending: dict[str, tuple[ServerConnection, asyncio.Future[dict[str, Any]]]] = {}
        self._ids = itertools.count(1)

    @property
    def connected(self) -> bool:
        return self._conn is not None

    @contextlib.asynccontextmanager
    async def serve(self) -> AsyncIterator[Bridge]:
        # Responses such as a long expense list can be several MB.
        async with serve(self._handle, self.host, self.port, max_size=64 * 2**20) as server:
            self.port = server.sockets[0].getsockname()[1]
            log.info("Extension bridge listening on ws://%s:%d", self.host, self.port)
            yield self

    async def request(
        self,
        method: str,
        path: str,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send one API request through the extension and return its raw reply."""
        conn = self._conn
        if conn is None:
            raise BridgeError(
                "The Splitwise browser extension is not connected. "
                "Check that Chromium is running in the container (open the noVNC page)."
            )

        req_id = str(next(self._ids))
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = (conn, future)
        message = {"type": "request", "id": req_id, "method": method, "path": path, "query": query or {}, "body": body}
        try:
            await conn.send(json.dumps(message))
            reply = await asyncio.wait_for(future, self.timeout)
        except ConnectionClosed as exc:
            raise BridgeError("The browser extension disconnected mid-request") from exc
        except TimeoutError as exc:
            raise BridgeError(f"The browser extension did not answer within {self.timeout:.0f}s") from exc
        finally:
            self._pending.pop(req_id, None)

        if not reply.get("ok"):
            raise BridgeError(f"Browser extension error: {reply.get('error') or 'unknown error'}")
        return reply

    async def _handle(self, conn: ServerConnection) -> None:
        previous = self._conn
        # Set before closing the old connection so its cleanup doesn't clear us.
        self._conn = conn
        self.connected_at = time.time()
        if previous is not None:
            log.info("New extension connection replaces the previous one")
            await previous.close()
        log.info("Extension connected from %s", conn.remote_address)

        try:
            async for raw in conn:
                self._on_message(raw)
        except ConnectionClosed:
            pass
        finally:
            if self._conn is conn:
                self._conn = None
                self.connected_at = None
                log.warning("Extension disconnected")
            for req_id, (owner, future) in list(self._pending.items()):
                if owner is conn and not future.done():
                    future.set_exception(ConnectionClosed(None, None))

    def _on_message(self, raw: str | bytes) -> None:
        try:
            message = json.loads(raw)
        except ValueError:
            log.warning("Ignoring non-JSON message from extension")
            return

        kind = message.get("type")
        if kind == "response":
            entry = self._pending.get(str(message.get("id")))
            if entry and not entry[1].done():
                entry[1].set_result(message)
        elif kind == "hello":
            self.extension_info = {k: message.get(k) for k in ("version", "userAgent")}
            log.info("Extension says hello: version %s", self.extension_info.get("version"))
