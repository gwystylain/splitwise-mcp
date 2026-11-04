import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.message import EmailMessage
from email.utils import format_datetime

from splitwise_mcp.etransfer import EtransferWatcher, choose_group, match_friend, parse_notification

ME = 1
JANE = {"id": 2, "first_name": "Jane", "last_name": "Doe",
          "groups": [{"group_id": 4242, "balance": [{"currency_code": "CAD", "amount": "378.16"}]}]}
JOHN = {"id": 3, "first_name": "John", "last_name": "Smith", "groups": []}
GOOD_AUTH = ("mx.google.com; dkim=pass header.i=@payments.interac.ca; spf=pass; "
             "dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=payments.interac.ca")


def notification(amount="363.88", sender="Jane Marie Doe", when=None, auth=(GOOD_AUTH,),
                 from_addr="notify@payments.interac.ca", msg_id="<abc@interac>", apostrophe="'"):
    msg = EmailMessage()
    for result in auth:
        msg["Authentication-Results"] = result
    msg["From"] = f"Interac e-Transfer <{from_addr}>"
    msg["Subject"] = (f"Interac e-Transfer: You{apostrophe}ve received ${amount} from {sender} "
                      "and it has been automatically deposited")
    msg["Date"] = format_datetime(when or datetime(2026, 11, 3, 18, 0, tzinfo=timezone.utc))
    msg["Message-ID"] = msg_id
    return msg.as_bytes()


def test_parses_auto_deposit():
    deposit, reason = parse_notification(notification(amount="1,363.88"))
    assert reason == ""
    assert deposit.amount == Decimal("1363.88")
    assert deposit.sender == "Jane Marie Doe"
    assert deposit.received_at == datetime(2026, 11, 3, 18, 0, tzinfo=timezone.utc)
    assert parse_notification(notification(apostrophe="’"))[0] is not None


def test_rejects_spoofs_and_other_mail():
    assert parse_notification(notification(from_addr="notify@payments-interac.co"))[1] == "not sent from Interac's address"
    failed = "mx.google.com; dmarc=fail (p=REJECT) header.from=payments.interac.ca"
    assert "spoof" in parse_notification(notification(auth=(failed,)))[1]
    # A forged "pass" lower down doesn't count: only Gmail's own (first) verdict does.
    assert "spoof" in parse_notification(notification(auth=(failed, GOOD_AUTH)))[1]
    assert "spoof" in parse_notification(notification(auth=()))[1]

    msg = EmailMessage()
    msg["From"] = "notify@payments.interac.ca"
    msg["Subject"] = "Interac e-Transfer: Jane Doe sent you money"
    assert parse_notification(msg.as_bytes()) == (None, "not an auto-deposit notification")


def test_matches_friend_by_name_words():
    friends = [JANE, JOHN]
    assert match_friend("Jane Marie Doe", friends, {}) is JANE
    assert match_friend("JANE DOE", friends, {}) is JANE
    assert match_friend("J. Doe", friends, {}) is None
    assert match_friend("J. Doe", friends, {"j doe": 2}) is JANE
    twins = [JANE, {"id": 9, "first_name": "Jane", "last_name": "Doe"}]
    assert match_friend("Jane Doe", twins, {}) is None


def test_chooses_group():
    assert choose_group(JANE, Decimal("378.16")) == 4242
    assert choose_group(JANE, Decimal("50.00")) == 4242  # only group they owe in
    two = {"groups": [{"group_id": 5, "balance": [{"currency_code": "CAD", "amount": "10.00"}]},
                      {"group_id": 6, "balance": [{"currency_code": "CAD", "amount": "20.00"}]}]}
    assert choose_group(two, Decimal("20.00")) == 6
    assert choose_group(two, Decimal("15.00")) == 0
    assert choose_group({"groups": []}, Decimal("5.00")) == 0


class FakeSplitwise:
    def __init__(self, expenses=()):
        self.expenses = list(expenses)
        self.posts = []

    async def get(self, path, **query):
        if path == "get_current_user":
            return {"user": {"id": ME}}
        if path == "get_friends":
            return {"friends": [JANE, JOHN]}
        if path == "get_expenses":
            assert query["friend_id"] == JANE["id"]
            return {"expenses": self.expenses}
        if path == "get_group/99":
            return {"group": {"id": 99, "members": [{"id": ME}, {"id": JANE["id"]}]}}
        raise AssertionError(path)

    async def post(self, path, body=None):
        assert path == "create_expense"
        self.posts.append(body)
        return {"expenses": [{"id": 555}]}


def make_watcher(tmp_path, sw, mails, delay_minutes=30):
    w = EtransferWatcher(sw, tmp_path / "etransfers.json", "me@gmail.com", "pw", delay_seconds=delay_minutes * 60)
    w.state["since"] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    w._fetch_headers = lambda: mails
    return w


def test_records_payment_once(tmp_path):
    received = datetime.now(timezone.utc) - timedelta(hours=2)
    sw = FakeSplitwise()
    w = make_watcher(tmp_path, sw, [notification(amount="378.16", when=received)])

    outcomes = asyncio.run(w.check_once())
    assert [o["outcome"] for o in outcomes] == ["recorded"]
    body = sw.posts[0]
    assert body["payment"] is True and body["cost"] == "378.16" and body["group_id"] == 4242
    assert body["users__0__user_id"] == JANE["id"] and body["users__0__paid_share"] == "378.16"
    assert body["users__1__user_id"] == ME and body["users__1__owed_share"] == "378.16"

    # The same email is never recorded twice, even after a restart.
    assert asyncio.run(w.check_once()) == []
    again = make_watcher(tmp_path, sw, [notification(amount="378.16", when=received)])
    again.state = EtransferWatcher(sw, tmp_path / "etransfers.json", "me@gmail.com", "pw").state
    assert asyncio.run(again.check_once()) == []
    assert len(sw.posts) == 1
    assert w.recent()[0]["expense_id"] == 555


def test_skips_when_sender_already_recorded_it(tmp_path):
    received = datetime.now(timezone.utc) - timedelta(hours=2)
    theirs = {"id": 777, "payment": True, "cost": "363.88", "deleted_at": None, "users": [
        {"user_id": JANE["id"], "paid_share": "363.88", "owed_share": "0.0"},
        {"user_id": ME, "paid_share": "0.0", "owed_share": "363.88"},
    ]}
    sw = FakeSplitwise([theirs])
    outcomes = asyncio.run(make_watcher(tmp_path, sw, [notification(when=received)]).check_once())
    assert outcomes[0]["outcome"] == "already recorded" and outcomes[0]["expense_id"] == 777
    assert sw.posts == []


def test_deleted_or_different_payment_does_not_count(tmp_path):
    received = datetime.now(timezone.utc) - timedelta(hours=2)
    deleted = {"id": 1, "payment": True, "cost": "363.88", "deleted_at": "2026-11-03T00:00:00Z", "users": [
        {"user_id": JANE["id"], "paid_share": "363.88", "owed_share": "0.0"},
        {"user_id": ME, "paid_share": "0.0", "owed_share": "363.88"}]}
    other_amount = {**deleted, "id": 2, "deleted_at": None, "cost": "100.00"}
    sw = FakeSplitwise([deleted, other_amount])
    outcomes = asyncio.run(make_watcher(tmp_path, sw, [notification(when=received)]).check_once())
    assert outcomes[0]["outcome"] == "recorded"


def test_waits_for_delay_and_ignores_old_mail(tmp_path):
    fresh = notification(when=datetime.now(timezone.utc) - timedelta(minutes=5), msg_id="<fresh>")
    old = notification(when=datetime.now(timezone.utc) - timedelta(days=10), msg_id="<old>")
    unknown = notification(sender="Somebody Else", when=datetime.now(timezone.utc) - timedelta(hours=1),
                           msg_id="<unknown>")
    sw = FakeSplitwise()
    outcomes = asyncio.run(make_watcher(tmp_path, sw, [fresh, old, unknown]).check_once())
    assert [o["sender"] for o in outcomes] == ["Somebody Else"]
    assert outcomes[0]["outcome"].startswith("skipped")
    assert sw.posts == []


def test_fixed_group_and_aliases(tmp_path):
    received = datetime.now(timezone.utc) - timedelta(hours=2)
    sw = FakeSplitwise()
    w = EtransferWatcher(sw, tmp_path / "etransfers.json", "me@gmail.com", "pw", group_id=99,
                         aliases={"Jane Marie Doe": JANE["id"], "JOHN PAUL SMITH": JOHN["id"]})
    w.state["since"] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    w._fetch_headers = lambda: [
        notification(sender="JANE MARIE DOE", amount="20.00", when=received, msg_id="<l>"),
        # John has an alias but isn't in group 99, so he can't match.
        notification(sender="JOHN PAUL SMITH", amount="5.00", when=received, msg_id="<m>"),
    ]
    outcomes = {o["sender"]: o for o in asyncio.run(w.check_once())}
    assert outcomes["JANE MARIE DOE"]["outcome"] == "recorded"
    assert outcomes["JOHN PAUL SMITH"]["outcome"].startswith("skipped: no single person in group 99")
    assert [p["group_id"] for p in sw.posts] == [99]
