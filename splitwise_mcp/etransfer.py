"""Record Interac e-Transfer auto-deposits as Splitwise settle-up payments.

Checks a mailbox over IMAP (read-only, nothing is marked read or moved) for
"You've received $X from NAME and it has been automatically deposited"
emails. For each one it finds the Splitwise friend NAME refers to, skips it
if that friend already recorded a matching payment, and otherwise records
the payment from them to you.

Only emails Gmail authenticated as really coming from Interac (DMARC pass for
payments.interac.ca) are trusted: a spoofed notification would otherwise
let someone wipe their own debt. Emails older than the first time the
watcher ran are ignored, so turning it on doesn't sweep up past transfers.
"""

from __future__ import annotations

import asyncio
import email
import email.policy
import hashlib
import imaplib
import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parseaddr
from pathlib import Path
from typing import Any

from .client import SplitwiseClient
from .formatting import full_name
from .splits import ZERO, Share, users_params

log = logging.getLogger(__name__)

INTERAC_SENDER = "notify@payments.interac.ca"
INTERAC_DOMAIN = "payments.interac.ca"
SUBJECT_RE = re.compile(
    r"You['’]ve received \$([\d,]+\.\d{2}) from (.+?) and it has been automatically deposited",
    re.IGNORECASE,
)
HEADER_FIELDS = "FROM SUBJECT DATE MESSAGE-ID AUTHENTICATION-RESULTS"
# How far before the email to look for a payment the friend recorded themselves.
DUPLICATE_WINDOW = timedelta(days=3)
MAX_REMEMBERED = 500


@dataclass(frozen=True)
class Deposit:
    message_id: str
    amount: Decimal
    sender: str
    received_at: datetime


def parse_notification(raw_headers: bytes) -> tuple[Deposit | None, str]:
    """Parse one email's headers. Returns (deposit, "") or (None, reason it was skipped)."""
    msg = email.message_from_bytes(raw_headers, policy=email.policy.default)
    subject = " ".join(str(msg.get("Subject", "")).split())
    match = SUBJECT_RE.search(subject)
    if not match:
        return None, "not an auto-deposit notification"

    if parseaddr(str(msg.get("From", "")))[1].lower() != INTERAC_SENDER:
        return None, "not sent from Interac's address"
    # Gmail prepends its own Authentication-Results, so the first one is
    # Gmail's verdict; any others came with the message and can't be trusted.
    results = msg.get_all("Authentication-Results") or []
    verdict = str(results[0]).lower() if results else ""
    if "dmarc=pass" not in verdict or f"header.from={INTERAC_DOMAIN}" not in verdict:
        return None, "failed sender authentication (possible spoof)"

    try:
        amount = Decimal(match.group(1).replace(",", ""))
    except InvalidOperation:
        return None, "unreadable amount"
    try:
        received_at = email.utils.parsedate_to_datetime(str(msg.get("Date"))).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None, "unreadable date"

    message_id = str(msg.get("Message-ID", "")).strip()
    if not message_id:
        message_id = "sha256:" + hashlib.sha256(f"{subject}|{received_at.isoformat()}".encode()).hexdigest()
    return Deposit(message_id, amount, match.group(2).strip(), received_at), ""


def _norm(name: str) -> str:
    """Lower-case, accents and punctuation removed: 'Zoë O'Neil' -> 'zoe oneil'."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z ]", "", plain.lower().replace("-", " ")).split())


def match_friend(sender: str, friends: list[dict[str, Any]], aliases: dict[str, int]) -> dict[str, Any] | None:
    """The one friend whose Splitwise name fits the e-Transfer sender name, if exactly one does.

    Every word of the friend's name must appear in the sender's name, so
    "Jane Doe" matches "Jane Marie Doe". aliases maps a sender name
    to a user ID for names that don't line up.
    """
    by_id = {f["id"]: f for f in friends}
    for alias, user_id in aliases.items():
        if _norm(alias) == _norm(sender) and user_id in by_id:
            return by_id[user_id]
    words = set(_norm(sender).split())
    hits = [f for f in friends if (name := _norm(full_name(f))) and set(name.split()) <= words]
    return hits[0] if len(hits) == 1 else None


def choose_group(friend: dict[str, Any], amount: Decimal, currency: str = "CAD") -> int:
    """Group to record the payment in: one whose balance it settles exactly, else
    the only group they owe you in, else no group (it still settles the overall balance)."""
    owing = []
    for g in friend.get("groups") or []:
        for b in g.get("balance") or []:
            if b.get("currency_code") == currency and Decimal(str(b.get("amount"))) > 0:
                owing.append((g["group_id"], Decimal(str(b["amount"]))))
    exact = [gid for gid, balance in owing if balance == amount]
    if exact:
        return exact[0]
    if len(owing) == 1:
        return owing[0][0]
    return 0


def find_recorded_payment(
    expenses: list[dict[str, Any]], friend_id: int, me: int, amount: Decimal
) -> dict[str, Any] | None:
    """A live payment of exactly `amount` from friend_id to me, if there is one."""
    for e in expenses:
        if e.get("deleted_at") or not e.get("payment"):
            continue
        if Decimal(str(e.get("cost"))) != amount:
            continue
        paid = {u["user_id"]: Decimal(str(u["paid_share"])) for u in e.get("users") or []}
        owed = {u["user_id"]: Decimal(str(u["owed_share"])) for u in e.get("users") or []}
        if paid.get(friend_id) == amount and owed.get(me) == amount:
            return e
    return None


class EtransferWatcher:
    def __init__(
        self,
        sw: SplitwiseClient,
        state_path: Path,
        imap_user: str,
        imap_password: str,
        imap_host: str = "imap.gmail.com",
        imap_folder: str | None = None,
        poll_seconds: float = 300,
        delay_seconds: float = 1800,
        lookback_days: float = 0,
        aliases: dict[str, int] | None = None,
        currency: str = "CAD",
        group_id: int | None = None,
    ):
        self.sw = sw
        self.state_path = state_path
        self.imap_user = imap_user
        self.imap_password = imap_password
        self.imap_host = imap_host
        # Gmail's All Mail also catches notifications a filter moved out of the inbox.
        self.imap_folder = imap_folder or ("[Gmail]/All Mail" if imap_host == "imap.gmail.com" else "INBOX")
        self.poll_seconds = poll_seconds
        self.delay = timedelta(seconds=delay_seconds)
        self.aliases = aliases or {}
        self.currency = currency
        # When set, every payment goes in this group and only its members match.
        self.group_id = group_id
        self.last_check: datetime | None = None
        self.last_error: str | None = None
        self.state = self._load(lookback_days)

    # --- state ---

    def _load(self, lookback_days: float) -> dict[str, Any]:
        try:
            state = json.loads(self.state_path.read_text())
        except FileNotFoundError:
            state = {}
        except ValueError:
            log.exception("Unreadable %s; starting fresh", self.state_path)
            state = {}
        if "since" not in state:
            since = datetime.now(timezone.utc) - timedelta(days=lookback_days)
            state = {"since": since.isoformat(), "processed": {}}
            self._save(state)
        return state

    def _save(self, state: dict[str, Any] | None = None) -> None:
        state = state or self.state
        processed = state["processed"]
        if len(processed) > MAX_REMEMBERED:
            keep = sorted(processed, key=lambda k: processed[k]["received_at"])[-MAX_REMEMBERED:]
            state["processed"] = {k: processed[k] for k in keep}
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1))
        os.replace(tmp, self.state_path)

    @property
    def since(self) -> datetime:
        return datetime.fromisoformat(self.state["since"])

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        items = sorted(self.state["processed"].values(), key=lambda v: v["received_at"], reverse=True)
        return items[:limit]

    # --- mail ---

    def _fetch_headers(self) -> list[bytes]:
        """Blocking IMAP read of recent Interac emails' headers (run in a thread)."""
        since_day = (self.since - timedelta(days=1)).strftime("%d-%b-%Y")
        with imaplib.IMAP4_SSL(self.imap_host) as imap:
            imap.login(self.imap_user, self.imap_password)
            status, _ = imap.select(f'"{self.imap_folder}"', readonly=True)
            if status != "OK":
                raise RuntimeError(f"Could not open mail folder {self.imap_folder!r}")
            _, found = imap.search(None, "FROM", f'"{INTERAC_SENDER}"', "SINCE", since_day)
            headers = []
            for num in found[0].split()[-200:]:
                # BODY.PEEK leaves the message unread.
                _, parts = imap.fetch(num, f"(BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])")
                headers.extend(p[1] for p in parts if isinstance(p, tuple))
            return headers

    # --- processing ---

    async def run(self) -> None:
        log.info("Watching %s (%s) for Interac e-Transfers every %.0fs", self.imap_user, self.imap_folder, self.poll_seconds)
        while True:
            try:
                await self.check_once()
                self.last_error = None
            except Exception as exc:  # keep watching; report through recent_etransfers
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("e-Transfer check failed: %s", self.last_error)
            await asyncio.sleep(self.poll_seconds)

    async def check_once(self) -> list[dict[str, Any]]:
        """One pass: read mail, handle each new deposit old enough to act on. Returns new outcomes."""
        raw = await asyncio.to_thread(self._fetch_headers)
        self.last_check = datetime.now(timezone.utc)
        cutoff = self.last_check - self.delay
        due = []
        for headers in raw:
            deposit, reason = parse_notification(headers)
            if deposit is None:
                if reason != "not an auto-deposit notification":
                    log.warning("Ignoring an Interac email: %s", reason)
                continue
            if deposit.message_id in self.state["processed"] or deposit.received_at < self.since:
                continue
            if deposit.received_at > cutoff:
                continue  # give the sender time to record it themselves first
            due.append(deposit)
        if not due:
            return []

        me = (await self.sw.get("get_current_user"))["user"]["id"]
        friends = (await self.sw.get("get_friends"))["friends"]
        if self.group_id is not None:
            group = (await self.sw.get(f"get_group/{self.group_id}"))["group"]
            members = {m["id"] for m in group.get("members") or []}
            friends = [f for f in friends if f["id"] in members]
        outcomes = []
        for deposit in sorted(due, key=lambda d: d.received_at):
            outcome = await self._handle(deposit, me, friends)
            self.state["processed"][deposit.message_id] = outcome
            self._save()
            outcomes.append(outcome)
            log.info("e-Transfer $%s from %s: %s", deposit.amount, deposit.sender, outcome["outcome"])
        return outcomes

    async def _handle(self, deposit: Deposit, me: int, friends: list[dict[str, Any]]) -> dict[str, Any]:
        outcome: dict[str, Any] = {
            "received_at": deposit.received_at.isoformat(),
            "amount": str(deposit.amount),
            "sender": deposit.sender,
        }
        friend = match_friend(deposit.sender, friends, self.aliases)
        if friend is None:
            where = f"group {self.group_id}" if self.group_id is not None else "your friends"
            outcome["outcome"] = f"skipped: no single person in {where} matches this name (add an alias)"
            return outcome
        outcome["friend"] = {"id": friend["id"], "name": full_name(friend)}

        since = (deposit.received_at - DUPLICATE_WINDOW).date().isoformat()
        expenses = (await self.sw.get("get_expenses", friend_id=friend["id"], dated_after=since, limit=100))["expenses"]
        existing = find_recorded_payment(expenses, friend["id"], me, deposit.amount)
        if existing:
            outcome["outcome"] = "already recorded"
            outcome["expense_id"] = existing["id"]
            return outcome

        group_id = self.group_id if self.group_id is not None else choose_group(friend, deposit.amount, self.currency)
        body = {
            "description": "Payment",
            "payment": True,
            "cost": str(deposit.amount),
            "currency_code": self.currency,
            "group_id": group_id,
            "date": deposit.received_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "details": f"Recorded automatically from an Interac e-Transfer from {deposit.sender}.",
            **users_params([Share(friend["id"], deposit.amount, ZERO), Share(me, ZERO, deposit.amount)]),
        }
        created = (await self.sw.post("create_expense", body))["expenses"][0]
        outcome.update(outcome="recorded", expense_id=created["id"], group_id=group_id)
        return outcome


def watcher_from_env(sw: SplitwiseClient, data_dir: Path) -> EtransferWatcher | None:
    user = os.environ.get("ETRANSFER_IMAP_USER", "").strip()
    password = os.environ.get("ETRANSFER_IMAP_PASSWORD", "").replace(" ", "")
    if not (user and password):
        return None
    aliases_raw = os.environ.get("ETRANSFER_ALIASES", "").strip()
    try:
        aliases = {str(k): int(v) for k, v in json.loads(aliases_raw).items()} if aliases_raw else {}
    except (ValueError, AttributeError):
        raise SystemExit('ETRANSFER_ALIASES must be JSON like {"Sender Name": 12345}') from None
    return EtransferWatcher(
        sw,
        data_dir / "etransfers.json",
        imap_user=user,
        imap_password=password,
        imap_host=os.environ.get("ETRANSFER_IMAP_HOST", "imap.gmail.com"),
        imap_folder=os.environ.get("ETRANSFER_IMAP_FOLDER") or None,
        poll_seconds=float(os.environ.get("ETRANSFER_POLL_MINUTES", "5")) * 60,
        delay_seconds=float(os.environ.get("ETRANSFER_DELAY_MINUTES", "30")) * 60,
        lookback_days=float(os.environ.get("ETRANSFER_LOOKBACK_DAYS", "0")),
        aliases=aliases,
        currency=os.environ.get("ETRANSFER_CURRENCY", "CAD"),
        group_id=int(group) if (group := os.environ.get("ETRANSFER_GROUP_ID", "").strip()) else None,
    )
