"""Drive the tools through the real WebSocket bridge with a fake extension."""

import asyncio
import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from websockets.asyncio.client import connect

from splitwise_mcp import server
from splitwise_mcp.bridge import Bridge, BridgeError
from splitwise_mcp.client import NotLoggedInError, SplitwiseClient, SplitwiseError

ME = {"id": 1, "first_name": "Ed", "last_name": "W", "email": "ed@example.com", "default_currency": "USD"}
GROUP = {
    "id": 10,
    "name": "House",
    "simplify_by_default": True,
    "members": [
        {"id": 1, "first_name": "Ed", "balance": [{"currency_code": "USD", "amount": "5.0"}]},
        {"id": 2, "first_name": "Sam", "balance": [{"currency_code": "USD", "amount": "-5.0"}]},
        {"id": 3, "first_name": "Kim", "balance": []},
    ],
    "simplified_debts": [{"from": 2, "to": 1, "amount": "5.0", "currency_code": "USD"}],
}


class FakeExtension:
    """Answers bridge requests from a handler and records what it was asked."""

    def __init__(self, handler):
        self.handler = handler
        self.requests = []

    async def run(self, port, ready):
        async with connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(json.dumps({"type": "hello", "version": "test"}))
            ready.set()
            async for raw in ws:
                msg = json.loads(raw)
                self.requests.append(msg)
                status, data = self.handler(msg)
                await ws.send(json.dumps({"type": "response", "id": msg["id"], "ok": True, "status": status, "data": data}))


def run_with_extension(handler, scenario):
    """Start a bridge plus fake extension, point the server module at them, run scenario()."""

    async def main():
        bridge = Bridge(port=0, timeout=5)
        ext = FakeExtension(handler)
        async with bridge.serve():
            ready = asyncio.Event()
            task = asyncio.create_task(ext.run(bridge.port, ready))
            await ready.wait()
            while not bridge.connected:
                await asyncio.sleep(0.01)
            saved = server.bridge, server.sw
            server.bridge, server.sw = bridge, SplitwiseClient(bridge, login_hint="Log in.")
            try:
                return await scenario(ext), ext
            finally:
                server.bridge, server.sw = saved
                task.cancel()

    return asyncio.run(main())


def splitwise(msg):
    path = msg["path"]
    if path == "get_current_user":
        return 200, {"user": ME}
    if path == "get_group/10":
        return 200, {"group": GROUP}
    if path == "create_expense":
        body = msg["body"]
        users = []
        i = 0
        while f"users__{i}__user_id" in body:
            users.append(
                {
                    "user_id": body[f"users__{i}__user_id"],
                    "paid_share": body[f"users__{i}__paid_share"],
                    "owed_share": body[f"users__{i}__owed_share"],
                }
            )
            i += 1
        return 200, {"expenses": [{"id": 99, "description": body["description"], "cost": body["cost"], "users": users}], "errors": {}}
    return 404, {"error": "not found"}


def test_create_expense_splits_group_equally():
    async def scenario(ext):
        return await server.create_expense(description="Groceries", cost="10", group_id=10)

    result, ext = run_with_extension(splitwise, scenario)
    assert [r["path"] for r in ext.requests] == ["get_group/10", "get_current_user", "create_expense"]
    post = ext.requests[-1]
    assert post["method"] == "POST"
    assert post["body"]["cost"] == "10.00"
    owed = {u["user_id"]: u["owed_share"] for u in result["users"]}
    assert owed == {1: "3.34", 2: "3.33", 3: "3.33"}
    assert next(u for u in result["users"] if u["user_id"] == 1)["paid_share"] == "10.00"


def test_group_debts_are_named():
    async def scenario(ext):
        return await server.get_group(10)

    result, _ = run_with_extension(splitwise, scenario)
    assert result["debts"] == [
        {"from_id": 2, "from_name": "Sam", "to_id": 1, "to_name": "Ed", "amount": "5.0", "currency_code": "USD"}
    ]
    assert result["members"][2]["balance"] == []


def test_not_logged_in_is_reported():
    async def scenario(ext):
        with pytest.raises(NotLoggedInError, match="Log in."):
            await server.get_current_user()
        return await server.bridge_status()

    status, _ = run_with_extension(lambda msg: (401, {"error": "Invalid API request: you are not logged in"}), scenario)
    assert status["extension_connected"] is True
    assert status["logged_in"] is False


def test_splitwise_errors_in_200_body_raise():
    async def scenario(ext):
        with pytest.raises(SplitwiseError, match="expense does not exist"):
            await server.delete_expense(5)

    run_with_extension(
        lambda msg: (200, {"success": False, "errors": {"expense": ["does not exist, or has already been deleted"]}}),
        scenario,
    )


def test_api_get_rejects_write_paths():
    async def scenario(ext):
        with pytest.raises(ToolError, match="must be a get_"):
            await server.api_get("delete_expense/5")
        return await server.api_get("get_current_user")

    result, ext = run_with_extension(splitwise, scenario)
    assert result == {"user": ME}
    assert len(ext.requests) == 1


def test_request_without_extension_fails_fast():
    async def main():
        bridge = Bridge(port=0)
        async with bridge.serve():
            with pytest.raises(BridgeError, match="not connected"):
                await bridge.request("GET", "get_current_user")

    asyncio.run(main())


def test_bare_dates_are_pinned_to_noon_utc():
    async def scenario(ext):
        await server.create_expense(description="A", cost="5", group_id=10, date="2026-10-30")
        await server.create_expense(description="B", cost="5", group_id=10, date="2026-10-30T19:00:00Z")

    _, ext = run_with_extension(splitwise, scenario)
    dates = [r["body"]["date"] for r in ext.requests if r["path"] == "create_expense"]
    assert dates == ["2026-10-30T12:00:00Z", "2026-10-30T19:00:00Z"]


def repeating_splitwise(msg):
    """Answers expense writes the way Splitwise reports a repeat schedule."""
    if msg["path"] in ("create_expense", "update_expense/99"):
        interval = msg["body"].get("repeat_interval", "never")
        repeats = interval != "never"
        expense = {
            "id": 99,
            "repeats": repeats,
            "repeat_interval": interval,
            "next_repeat": "2026-12-06T12:00:00Z" if repeats else None,
        }
        return 200, {"expenses": [expense], "errors": {}}
    return splitwise(msg)


def test_create_expense_can_repeat():
    async def scenario(ext):
        return await server.create_expense(
            description="Music", cost="26.87", group_id=10, date="2026-11-06", repeat_interval="monthly"
        )

    result, ext = run_with_extension(repeating_splitwise, scenario)
    assert ext.requests[-1]["body"]["repeat_interval"] == "monthly"
    assert result["repeat_interval"] == "monthly"
    assert result["next_repeat"] == "2026-12-06T12:00:00Z"


def test_expense_without_repeat_stays_one_off():
    async def scenario(ext):
        return await server.create_expense(description="Lunch", cost="10", group_id=10)

    result, ext = run_with_extension(repeating_splitwise, scenario)
    assert "repeat_interval" not in ext.requests[-1]["body"]
    assert "repeat_interval" not in result
    assert "next_repeat" not in result


def test_update_expense_changes_repeat_without_resplitting():
    async def scenario(ext):
        return await server.update_expense(99, repeat_interval="never")

    result, ext = run_with_extension(repeating_splitwise, scenario)
    # One write and no lookup of the current split: the shares stay as they are.
    assert [r["path"] for r in ext.requests] == ["update_expense/99"]
    assert ext.requests[0]["body"] == {"repeat_interval": "never"}
    assert "repeat_interval" not in result
