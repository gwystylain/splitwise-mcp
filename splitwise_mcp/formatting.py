"""Trim Splitwise API objects down to the fields an assistant needs.

Raw objects carry avatars, image URLs and other bulk that wastes context.
"""

from __future__ import annotations

import html
import re
from decimal import Decimal, InvalidOperation
from typing import Any

_TAG = re.compile(r"<[^>]+>")


def full_name(user: dict[str, Any] | None) -> str:
    if not user:
        return ""
    return " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p)


def _nonzero(amount: Any) -> bool:
    try:
        return Decimal(str(amount)) != 0
    except (InvalidOperation, ValueError):
        return False


def _balances(items: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    return [
        {"currency_code": b.get("currency_code"), "amount": b.get("amount")}
        for b in items or []
        if _nonzero(b.get("amount"))
    ]


def user(u: dict[str, Any]) -> dict[str, Any]:
    out = {"id": u.get("id"), "name": full_name(u), "email": u.get("email")}
    if "default_currency" in u:
        out["default_currency"] = u.get("default_currency")
    return out


def friend(f: dict[str, Any]) -> dict[str, Any]:
    """Balances are from your point of view: positive means they owe you."""
    return {
        "id": f.get("id"),
        "name": full_name(f),
        "email": f.get("email"),
        "balance": _balances(f.get("balance")),
        "groups": [
            {"group_id": g.get("group_id"), "balance": _balances(g.get("balance"))}
            for g in f.get("groups") or []
            if _balances(g.get("balance"))
        ],
    }


def group(g: dict[str, Any], detail: bool = False) -> dict[str, Any]:
    names = {m.get("id"): full_name(m) for m in g.get("members") or []}
    debts = g.get("simplified_debts") if g.get("simplify_by_default") else g.get("original_debts")
    out: dict[str, Any] = {
        "id": g.get("id"),
        "name": g.get("name"),
        "members": [
            {"id": m.get("id"), "name": full_name(m), **({"balance": _balances(m.get("balance"))} if detail else {})}
            for m in g.get("members") or []
        ],
        "debts": [
            {
                "from_id": d.get("from"),
                "from_name": names.get(d.get("from"), ""),
                "to_id": d.get("to"),
                "to_name": names.get(d.get("to"), ""),
                "amount": d.get("amount"),
                "currency_code": d.get("currency_code"),
            }
            for d in debts or []
        ],
        "updated_at": g.get("updated_at"),
    }
    if detail:
        out["simplify_by_default"] = g.get("simplify_by_default")
        out["group_type"] = g.get("group_type")
    return out


def expense(e: dict[str, Any]) -> dict[str, Any]:
    category = e.get("category") or {}
    out: dict[str, Any] = {
        "id": e.get("id"),
        "group_id": e.get("group_id"),
        "description": e.get("description"),
        "cost": e.get("cost"),
        "currency_code": e.get("currency_code"),
        "date": e.get("date"),
        "category": category.get("name"),
        "payment": e.get("payment"),
        "details": e.get("details") or None,
        "created_by": full_name(e.get("created_by")),
        "updated_at": e.get("updated_at"),
        "comments_count": e.get("comments_count"),
        "users": [
            {
                "user_id": u.get("user_id"),
                "name": full_name(u.get("user")),
                "paid_share": u.get("paid_share"),
                "owed_share": u.get("owed_share"),
                "net_balance": u.get("net_balance"),
            }
            for u in e.get("users") or []
        ],
    }
    if e.get("repeats"):
        out["repeat_interval"] = e.get("repeat_interval")
        out["next_repeat"] = e.get("next_repeat")
    if e.get("deleted_at"):
        out["deleted_at"] = e.get("deleted_at")
    return out


def strip_html(text: str | None) -> str:
    return html.unescape(_TAG.sub("", text or "")).strip()


def comment(c: dict[str, Any]) -> dict[str, Any]:
    out = {
        "id": c.get("id"),
        "content": strip_html(c.get("content")),
        "author": full_name(c.get("user")),
        "comment_type": c.get("comment_type"),
        "created_at": c.get("created_at"),
    }
    if c.get("deleted_at"):
        out["deleted_at"] = c.get("deleted_at")
    return out


def notification(n: dict[str, Any]) -> dict[str, Any]:
    source = n.get("source") or {}
    return {
        "id": n.get("id"),
        "type": n.get("type"),
        "created_at": n.get("created_at"),
        "content": strip_html(n.get("content")),
        "source": {"type": source.get("type"), "id": source.get("id")} if source else None,
    }


def category(c: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": c.get("id"),
        "name": c.get("name"),
        "subcategories": [{"id": s.get("id"), "name": s.get("name")} for s in c.get("subcategories") or []],
    }
