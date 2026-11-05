"""The HTTP layer: health check, bearer auth, and a real MCP session."""

import asyncio
import socket

import httpx2
import uvicorn
from mcp.client import Client

from splitwise_mcp import server

EXPECTED_TOOLS = {"bridge_status", "create_expense", "list_groups", "get_balance_summary", "record_payment"}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_health_auth_and_mcp_session():
    async def main():
        port = free_port()
        app = server.AuthAndHealth(server.mcp.streamable_http_app(host="0.0.0.0"), "s3cret")
        uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        task = asyncio.create_task(uv.serve())
        while not uv.started:
            await asyncio.sleep(0.02)
        base = f"http://127.0.0.1:{port}"
        try:
            async with httpx2.AsyncClient() as http:
                health = await http.get(f"{base}/health")
                assert health.status_code == 200
                assert health.json()["extension_connected"] is False

                denied = await http.post(f"{base}/mcp", json={})
                assert denied.status_code == 401
                wrong = await http.post(f"{base}/mcp", json={}, headers={"Authorization": "Bearer nope"})
                assert wrong.status_code == 401

            # Same app without a token, to run a full MCP session over HTTP.
            app.token = b""
            async with Client(f"{base}/mcp") as client:
                tools = {t.name for t in (await client.list_tools()).tools}
                assert EXPECTED_TOOLS <= tools
                result = await client.call_tool("list_groups", {})
                assert result.is_error
                assert "not connected" in result.content[0].text

                # A bad schedule is refused by the tool's schema, before any Splitwise call.
                bad_repeat = await client.call_tool(
                    "create_expense", {"description": "x", "cost": "1", "group_id": 1, "repeat_interval": "daily"}
                )
                assert bad_repeat.is_error
                assert "repeat_interval" in bad_repeat.content[0].text
        finally:
            uv.should_exit = True
            await task

    asyncio.run(main())
