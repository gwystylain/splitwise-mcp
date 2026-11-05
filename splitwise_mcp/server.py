"""Splitwise MCP tools and the HTTP entry point."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal

import uvicorn
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from . import __version__
from . import formatting as fmt
from .auth import PasswordOAuthProvider
from .bridge import Bridge
from .client import NotLoggedInError, SplitwiseClient
from .etransfer import watcher_from_env
from .splits import Share, equal_split, parse_amount, users_params, validate_shares

log = logging.getLogger("splitwise_mcp")

MCP_PORT = int(os.environ.get("MCP_PORT", "8000"))
MCP_AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN", "").strip()
NOVNC_URL = os.environ.get("NOVNC_URL", "").strip()

LOGIN_HINT = (
    f"Open {NOVNC_URL} and sign in at secure.splitwise.com in the browser window."
    if NOVNC_URL
    else "Open the container's noVNC page (port 6080) and sign in at secure.splitwise.com."
)

# Public HTTPS address (e.g. behind a reverse proxy). Setting it turns on the
# OAuth sign-in that claude.ai connectors need; see auth.py.
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
MCP_LOGIN_PASSWORD = os.environ.get("MCP_LOGIN_PASSWORD", "")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))

bridge = Bridge(timeout=float(os.environ.get("BRIDGE_TIMEOUT", "45")))
sw = SplitwiseClient(bridge, login_hint=LOGIN_HINT)
# Optional: record Interac e-Transfer deposits as payments (see etransfer.py).
etransfers = watcher_from_env(sw, DATA_DIR)

oauth: PasswordOAuthProvider | None = None
auth_options: dict[str, Any] = {}
if PUBLIC_URL:
    if not MCP_LOGIN_PASSWORD:
        raise SystemExit("PUBLIC_URL is set, so MCP_LOGIN_PASSWORD must be set too (it protects the sign-in page)")
    oauth = PasswordOAuthProvider(DATA_DIR / "oauth.json", MCP_LOGIN_PASSWORD, PUBLIC_URL, MCP_AUTH_TOKEN)
    auth_options = {
        "auth_server_provider": oauth,
        "auth": AuthSettings(
            issuer_url=PUBLIC_URL,
            resource_server_url=f"{PUBLIC_URL}/mcp",
            # The static LAN token isn't bound to a resource, so don't require one.
            validate_token_resource=False,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        ),
    }

mcp = MCPServer(
    "splitwise",
    version=__version__,
    instructions=(
        "Read and manage the user's Splitwise account: groups, friends, balances, expenses and comments. "
        "Call get_current_user to learn the user's own ID. Look up user IDs with list_groups / get_group / "
        "list_friends before creating expenses. Amounts are decimal strings in the expense's currency. "
        "Balances are from the user's point of view: positive means someone owes the user."
    ),
    **auth_options,
)
if oauth:
    mcp.custom_route("/login", methods=["GET", "POST"])(oauth.login_page)

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)

RepeatInterval = Literal["never", "weekly", "fortnightly", "monthly", "yearly"]


class ShareInput(BaseModel):
    user_id: int
    paid_share: Annotated[str, Field(description="Amount this user paid, e.g. '30.00'")] = "0"
    owed_share: Annotated[str, Field(description="Amount this user owes, e.g. '15.00'")] = "0"


# The split helpers raise ValueError; the SDK only shows ToolError messages
# to the model, so these wrappers convert.


def _amount(value: object) -> Decimal:
    try:
        return parse_amount(value)
    except ValueError as exc:
        raise ToolError(str(exc)) from None


def _equal_split(total: Decimal, payer_id: int, user_ids: list[int]) -> list[Share]:
    try:
        return equal_split(total, payer_id, user_ids)
    except ValueError as exc:
        raise ToolError(str(exc)) from None


def _shares(total: Decimal, shares: list[ShareInput]) -> list[Share]:
    parsed = [Share(s.user_id, _amount(s.paid_share), _amount(s.owed_share)) for s in shares]
    try:
        return validate_shares(total, parsed)
    except ValueError as exc:
        raise ToolError(str(exc)) from None


async def _my_id() -> int:
    return (await sw.get("get_current_user"))["user"]["id"]


async def _group_member_ids(group_id: int) -> list[int]:
    group = (await sw.get(f"get_group/{group_id}"))["group"]
    return [m["id"] for m in group.get("members") or []]


_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _expense_date(value: str | None) -> str | None:
    """Pin a bare YYYY-MM-DD to noon UTC.

    Splitwise reads a bare date in a zone that shows it a day early for North
    American users (2026-10-30 was stored as 2026-10-29T17:00Z). Noon UTC is
    the same calendar day everywhere from UTC-11 to UTC+11.
    """
    if value and _DATE_ONLY.match(value.strip()):
        return f"{value.strip()}T12:00:00Z"
    return value


def _optional_fields(**fields: Any) -> dict[str, Any]:
    return {k: v for k, v in fields.items() if v is not None}


# --- status & lookups -------------------------------------------------------


@mcp.tool(annotations=READ)
async def bridge_status() -> dict[str, Any]:
    """Check that the browser extension is connected and Chromium is signed in to Splitwise."""
    status: dict[str, Any] = {
        "extension_connected": bridge.connected,
        "extension": bridge.extension_info or None,
        "logged_in": None,
        "login_help": LOGIN_HINT,
    }
    if bridge.connected:
        try:
            status["user"] = fmt.user((await sw.get("get_current_user"))["user"])
            status["logged_in"] = True
        except NotLoggedInError:
            status["logged_in"] = False
    return status


@mcp.tool(annotations=READ)
async def get_current_user() -> dict[str, Any]:
    """The signed-in Splitwise user (ID, name, email, default currency)."""
    return fmt.user((await sw.get("get_current_user"))["user"])


@mcp.tool(annotations=READ)
async def list_groups() -> list[dict[str, Any]]:
    """All groups with members and who owes whom in each. Group ID 0 holds non-group expenses."""
    return [fmt.group(g) for g in (await sw.get("get_groups"))["groups"]]


@mcp.tool(annotations=READ)
async def get_group(group_id: int) -> dict[str, Any]:
    """One group with each member's balance and the group's debts."""
    return fmt.group((await sw.get(f"get_group/{group_id}"))["group"], detail=True)


@mcp.tool(annotations=READ)
async def list_friends(
    only_with_balance: Annotated[bool, Field(description="Only friends you have an open balance with")] = False,
) -> list[dict[str, Any]]:
    """Friends with their overall and per-group balances (positive: they owe you)."""
    friends = [fmt.friend(f) for f in (await sw.get("get_friends"))["friends"]]
    return [f for f in friends if f["balance"]] if only_with_balance else friends


@mcp.tool(annotations=READ)
async def get_balance_summary() -> dict[str, Any]:
    """Who owes you, whom you owe, and your net balance per currency."""
    owed_to_you, you_owe = [], []
    net: dict[str, Decimal] = defaultdict(Decimal)
    for f in (await sw.get("get_friends"))["friends"]:
        for b in f.get("balance") or []:
            amount = Decimal(b["amount"])
            if amount == 0:
                continue
            net[b["currency_code"]] += amount
            entry = {"friend_id": f["id"], "name": fmt.full_name(f), "currency_code": b["currency_code"]}
            if amount > 0:
                owed_to_you.append({**entry, "amount": str(amount)})
            else:
                you_owe.append({**entry, "amount": str(-amount)})
    return {
        "net_by_currency": {code: str(total) for code, total in net.items()},
        "owed_to_you": owed_to_you,
        "you_owe": you_owe,
    }


@mcp.tool(annotations=READ)
async def list_categories() -> list[dict[str, Any]]:
    """Expense categories and subcategories. Use a subcategory ID as category_id."""
    return [fmt.category(c) for c in (await sw.get("get_categories"))["categories"]]


@mcp.tool(annotations=READ)
async def list_currencies() -> list[dict[str, Any]]:
    """Currency codes Splitwise supports."""
    return (await sw.get("get_currencies"))["currencies"]


@mcp.tool(annotations=READ)
async def list_notifications(
    limit: Annotated[int, Field(ge=0, le=200, description="How many to return; 0 for all")] = 20,
    updated_after: Annotated[str | None, Field(description="Only notifications after this ISO 8601 time")] = None,
) -> list[dict[str, Any]]:
    """Recent account activity (expenses added or changed, payments, comments)."""
    data = await sw.get("get_notifications", limit=limit, updated_after=updated_after)
    return [fmt.notification(n) for n in data["notifications"]]


# --- expenses ---------------------------------------------------------------


@mcp.tool(annotations=READ)
async def list_expenses(
    group_id: Annotated[int | None, Field(description="Only this group's expenses")] = None,
    friend_id: Annotated[int | None, Field(description="Only expenses shared with this friend")] = None,
    dated_after: Annotated[str | None, Field(description="Expense date on/after, ISO 8601")] = None,
    dated_before: Annotated[str | None, Field(description="Expense date on/before, ISO 8601")] = None,
    updated_after: Annotated[str | None, Field(description="Changed after this ISO 8601 time")] = None,
    limit: Annotated[int, Field(ge=0, le=500, description="Max results; 0 for all")] = 20,
    offset: Annotated[int, Field(ge=0)] = 0,
    include_deleted: Annotated[bool, Field(description="Include deleted expenses")] = False,
) -> list[dict[str, Any]]:
    """Expenses and payments, newest first."""
    data = await sw.get(
        "get_expenses",
        group_id=group_id,
        friend_id=friend_id,
        dated_after=dated_after,
        dated_before=dated_before,
        updated_after=updated_after,
        limit=limit,
        offset=offset,
    )
    expenses = [fmt.expense(e) for e in data["expenses"]]
    return expenses if include_deleted else [e for e in expenses if "deleted_at" not in e]


@mcp.tool(annotations=READ)
async def get_expense(expense_id: int) -> dict[str, Any]:
    """One expense with each person's paid and owed share."""
    return fmt.expense((await sw.get(f"get_expense/{expense_id}"))["expense"])


@mcp.tool(annotations=WRITE)
async def create_expense(
    description: Annotated[str, Field(description="What it was for, e.g. 'Groceries'")],
    cost: Annotated[str, Field(description="Total cost, e.g. '42.50'")],
    group_id: Annotated[int, Field(description="Group to add it to; 0 for a non-group expense")] = 0,
    paid_by: Annotated[int | None, Field(description="User ID who paid the whole cost; defaults to you")] = None,
    split_between: Annotated[
        list[int] | None,
        Field(
            description=(
                "User IDs who share the cost equally. Include the payer if they share it. "
                "Defaults to every member of group_id; required when group_id is 0."
            )
        ),
    ] = None,
    shares: Annotated[
        list[ShareInput] | None,
        Field(
            description=(
                "Exact split for uneven or multi-payer expenses; overrides paid_by and split_between. "
                "paid_share values and owed_share values must each sum to cost."
            )
        ),
    ] = None,
    currency_code: Annotated[str | None, Field(description="e.g. USD; defaults to your default currency")] = None,
    date: Annotated[str | None, Field(description="When it happened, ISO 8601; defaults to now")] = None,
    category_id: Annotated[int | None, Field(description="Subcategory ID from list_categories")] = None,
    details: Annotated[str | None, Field(description="Notes")] = None,
    repeat_interval: Annotated[
        RepeatInterval | None,
        Field(description="Have Splitwise add this expense again on this schedule, counted from date"),
    ] = None,
) -> dict[str, Any]:
    """Add an expense. By default you paid and it's split equally across the group."""
    total = _amount(cost)
    if shares:
        users = _shares(total, shares)
    else:
        if not split_between:
            if not group_id:
                raise ToolError("For a non-group expense, give split_between or shares")
            split_between = await _group_member_ids(group_id)
        users = _equal_split(total, paid_by or await _my_id(), split_between)

    body = {
        "description": description,
        "cost": str(total),
        "group_id": group_id,
        **_optional_fields(
            currency_code=currency_code,
            date=_expense_date(date),
            category_id=category_id,
            details=details,
            repeat_interval=repeat_interval,
        ),
        **users_params(users),
    }
    data = await sw.post("create_expense", body)
    return fmt.expense(data["expenses"][0])


@mcp.tool(annotations=WRITE)
async def update_expense(
    expense_id: int,
    description: str | None = None,
    cost: Annotated[
        str | None,
        Field(description="New total. Without shares, the expense is re-split equally (see split_between)."),
    ] = None,
    paid_by: Annotated[int | None, Field(description="New single payer (re-splits equally)")] = None,
    split_between: Annotated[
        list[int] | None,
        Field(description="New set of people sharing equally; defaults to the current participants"),
    ] = None,
    shares: Annotated[list[ShareInput] | None, Field(description="Exact new split; overrides the above")] = None,
    group_id: Annotated[int | None, Field(description="Move to this group (0 for none)")] = None,
    currency_code: str | None = None,
    date: Annotated[str | None, Field(description="ISO 8601")] = None,
    category_id: int | None = None,
    details: str | None = None,
    repeat_interval: Annotated[RepeatInterval | None, Field(description="New repeat schedule; 'never' stops it")] = None,
) -> dict[str, Any]:
    """Change an expense. Only the fields you pass change.

    Passing cost, paid_by or split_between re-splits the expense equally; pass
    shares to keep or set an uneven split.
    """
    body = _optional_fields(
        description=description,
        group_id=group_id,
        currency_code=currency_code,
        date=_expense_date(date),
        category_id=category_id,
        details=details,
        repeat_interval=repeat_interval,
    )

    if any(v is not None for v in (cost, paid_by, split_between, shares)):
        existing = (await sw.get(f"get_expense/{expense_id}"))["expense"]
        total = _amount(cost if cost is not None else existing["cost"])
        if shares:
            users = _shares(total, shares)
        else:
            if paid_by is None:
                payers = [u["user_id"] for u in existing["users"] if Decimal(u["paid_share"]) > 0]
                if len(payers) != 1:
                    raise ToolError("This expense has several payers; pass shares (or paid_by) explicitly")
                paid_by = payers[0]
            if not split_between:
                split_between = [u["user_id"] for u in existing["users"] if Decimal(u["owed_share"]) > 0]
            users = _equal_split(total, paid_by, split_between)
        body["cost"] = str(total)
        body.update(users_params(users))

    if not body:
        raise ToolError("Nothing to update")
    data = await sw.post(f"update_expense/{expense_id}", body)
    return fmt.expense(data["expenses"][0])


@mcp.tool(annotations=DESTRUCTIVE)
async def delete_expense(expense_id: int) -> dict[str, Any]:
    """Delete an expense or payment. It can be brought back with restore_expense."""
    await sw.post(f"delete_expense/{expense_id}")
    return {"deleted": True, "expense_id": expense_id}


@mcp.tool(annotations=WRITE)
async def restore_expense(expense_id: int) -> dict[str, Any]:
    """Undo the deletion of an expense."""
    await sw.post(f"undelete_expense/{expense_id}")
    return fmt.expense((await sw.get(f"get_expense/{expense_id}"))["expense"])


@mcp.tool(annotations=WRITE)
async def record_payment(
    from_user_id: Annotated[int, Field(description="Who paid the money")],
    to_user_id: Annotated[int, Field(description="Who received it")],
    amount: Annotated[str, Field(description="e.g. '25.00'")],
    group_id: Annotated[int, Field(description="Group the payment settles; 0 for none")] = 0,
    currency_code: str | None = None,
    date: Annotated[str | None, Field(description="ISO 8601; defaults to now")] = None,
    details: str | None = None,
) -> dict[str, Any]:
    """Record a settle-up payment from one person to another."""
    total = _amount(amount)
    if total <= 0:
        raise ToolError("The amount must be greater than zero")
    if from_user_id == to_user_id:
        raise ToolError("from_user_id and to_user_id must differ")
    users = [Share(from_user_id, total, Decimal("0.00")), Share(to_user_id, Decimal("0.00"), total)]
    body = {
        "description": "Payment",
        "payment": True,
        "cost": str(total),
        "group_id": group_id,
        **_optional_fields(currency_code=currency_code, date=_expense_date(date), details=details),
        **users_params(users),
    }
    data = await sw.post("create_expense", body)
    return fmt.expense(data["expenses"][0])


# --- comments ---------------------------------------------------------------


@mcp.tool(annotations=READ)
async def list_comments(expense_id: int) -> list[dict[str, Any]]:
    """Comments and change history on an expense."""
    return [fmt.comment(c) for c in (await sw.get("get_comments", expense_id=expense_id))["comments"]]


@mcp.tool(annotations=WRITE)
async def add_comment(expense_id: int, content: str) -> dict[str, Any]:
    """Comment on an expense."""
    return fmt.comment((await sw.post("create_comment", {"expense_id": expense_id, "content": content}))["comment"])


@mcp.tool(annotations=DESTRUCTIVE)
async def delete_comment(comment_id: int) -> dict[str, Any]:
    """Delete a comment."""
    await sw.post(f"delete_comment/{comment_id}")
    return {"deleted": True, "comment_id": comment_id}


# --- groups & friends -------------------------------------------------------


@mcp.tool(annotations=WRITE)
async def create_group(
    name: str,
    group_type: Annotated[str | None, Field(description="home, trip, couple, apartment, house or other")] = None,
    simplify_by_default: Annotated[bool, Field(description="Simplify group debts")] = True,
) -> dict[str, Any]:
    """Create a group (you are its first member)."""
    body = {"name": name, "simplify_by_default": simplify_by_default, **_optional_fields(group_type=group_type)}
    return fmt.group((await sw.post("create_group", body))["group"], detail=True)


@mcp.tool(annotations=WRITE)
async def add_user_to_group(
    group_id: int,
    user_id: Annotated[int | None, Field(description="An existing Splitwise user, e.g. a friend")] = None,
    email: Annotated[str | None, Field(description="Invite by email instead of user_id")] = None,
    first_name: Annotated[str | None, Field(description="Required with email")] = None,
    last_name: str | None = None,
) -> dict[str, Any]:
    """Add someone to a group, by user ID or by email (Splitwise invites new emails)."""
    if user_id is None and not (email and first_name):
        raise ToolError("Give user_id, or email and first_name")
    body = {"group_id": group_id, **_optional_fields(user_id=user_id, email=email, first_name=first_name, last_name=last_name)}
    data = await sw.post("add_user_to_group", body)
    return {"added": True, "group_id": group_id, "user": fmt.user(data["user"]) if data.get("user") else None}


@mcp.tool(annotations=DESTRUCTIVE)
async def remove_user_from_group(group_id: int, user_id: int) -> dict[str, Any]:
    """Remove someone from a group. Splitwise refuses if they have a non-zero balance there."""
    await sw.post("remove_user_from_group", {"group_id": group_id, "user_id": user_id})
    return {"removed": True, "group_id": group_id, "user_id": user_id}


@mcp.tool(annotations=WRITE)
async def add_friend(email: str, first_name: str | None = None, last_name: str | None = None) -> dict[str, Any]:
    """Add a friend by email (Splitwise invites them if they have no account)."""
    body = {"user_email": email, **_optional_fields(user_first_name=first_name, user_last_name=last_name)}
    data = await sw.post("create_friend", body)
    return fmt.friend(data["friend"])


@mcp.tool(annotations=READ)
async def recent_etransfers(
    limit: Annotated[int, Field(ge=1, le=200)] = 20,
) -> dict[str, Any]:
    """Interac e-Transfers the server saw in email, and whether each was recorded in
    Splitwise, already recorded by the sender, or skipped (and why)."""
    if etransfers is None:
        return {"enabled": False, "help": "Set ETRANSFER_IMAP_USER and ETRANSFER_IMAP_PASSWORD to turn this on."}
    return {
        "enabled": True,
        "mailbox": etransfers.imap_user,
        "watching_since": etransfers.since.isoformat(),
        "last_check": etransfers.last_check.isoformat() if etransfers.last_check else None,
        "last_error": etransfers.last_error,
        "wait_before_recording_minutes": etransfers.delay.total_seconds() / 60,
        "transfers": etransfers.recent(limit),
    }


_GET_PATH = re.compile(r"^get_[a-z_]+(/\d+)?$")


@mcp.tool(annotations=READ)
async def api_get(
    path: Annotated[str, Field(description="Splitwise v3.0 read endpoint, e.g. 'get_group/123' or 'get_expenses'")],
    params: Annotated[dict[str, str | int] | None, Field(description="Query parameters")] = None,
) -> dict[str, Any]:
    """Raw read-only call to any Splitwise get_* endpoint, for data the other tools leave out."""
    if not _GET_PATH.match(path):
        raise ToolError("path must be a get_* endpoint such as 'get_group/123'")
    return await sw.get(path, **(params or {}))


# --- HTTP app ---------------------------------------------------------------


class AuthAndHealth:
    """ASGI wrapper: serves /health and enforces the optional bearer token."""

    def __init__(self, app: Any, token: str):
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            if scope["path"] == "/health":
                body = {"status": "ok", "version": __version__, "extension_connected": bridge.connected}
                return await _send_json(send, 200, body)
            if self.token and not self._authorized(scope):
                return await _send_json(send, 401, {"error": "unauthorized"}, [(b"www-authenticate", b"Bearer")])
        await self.app(scope, receive, send)

    def _authorized(self, scope: dict[str, Any]) -> bool:
        for name, value in scope.get("headers") or []:
            if name == b"authorization" and value[:7].lower() == b"bearer ":
                return hmac.compare_digest(value[7:].strip(), self.token)
        return False


async def _send_json(send: Any, status: int, body: dict[str, Any], headers: list[tuple[bytes, bytes]] = ()) -> None:
    payload = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode()), *headers],
        }
    )
    await send({"type": "http.response.body", "body": payload})


def build_app() -> AuthAndHealth:
    # host="0.0.0.0" leaves DNS-rebinding protection off: clients reach this
    # by the NAS's LAN name/IP, which the loopback-only default would reject.
    # With OAuth on, the SDK checks bearer tokens itself (OAuth or the static
    # token), so the wrapper only serves /health.
    return AuthAndHealth(mcp.streamable_http_app(host="0.0.0.0"), "" if oauth else MCP_AUTH_TOKEN)


async def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not MCP_AUTH_TOKEN and not oauth:
        log.warning("MCP_AUTH_TOKEN is not set: anyone who can reach port %d can use your Splitwise", MCP_PORT)

    # proxy_headers + forwarded_allow_ips: take the client IP from the reverse
    # proxy's X-Forwarded-For, so sign-in lockouts apply per real client.
    config = uvicorn.Config(
        build_app(),
        host="0.0.0.0",
        port=MCP_PORT,
        log_level="warning",
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
    async with bridge.serve():
        log.info("MCP endpoint at http://0.0.0.0:%d/mcp", MCP_PORT)
        if oauth:
            log.info("OAuth sign-in enabled for %s/mcp", PUBLIC_URL)
        watcher = asyncio.create_task(etransfers.run()) if etransfers else None
        try:
            await uvicorn.Server(config).serve()
        finally:
            if watcher:
                watcher.cancel()


def run() -> None:
    asyncio.run(main())
