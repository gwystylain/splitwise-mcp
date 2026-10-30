from decimal import Decimal

import pytest

from splitwise_mcp.splits import Share, equal_split, parse_amount, users_params, validate_shares


def test_parse_amount_rounds_to_cents():
    assert parse_amount("10") == Decimal("10.00")
    assert parse_amount(12.345) == Decimal("12.35")
    assert parse_amount(" 7.1 ") == Decimal("7.10")


@pytest.mark.parametrize("bad", ["abc", "", "NaN", "inf"])
def test_parse_amount_rejects_garbage(bad):
    with pytest.raises(ValueError):
        parse_amount(bad)


def test_equal_split_distributes_leftover_cents():
    shares = equal_split(Decimal("10.00"), payer_id=1, user_ids=[1, 2, 3])
    assert [s.owed_share for s in shares] == [Decimal("3.34"), Decimal("3.33"), Decimal("3.33")]
    assert [s.paid_share for s in shares] == [Decimal("10.00"), Decimal("0.00"), Decimal("0.00")]
    assert sum(s.owed_share for s in shares) == Decimal("10.00")


def test_equal_split_payer_outside_split_owes_nothing():
    shares = equal_split(Decimal("20.00"), payer_id=9, user_ids=[1, 2])
    by_user = {s.user_id: s for s in shares}
    assert by_user[9] == Share(9, Decimal("20.00"), Decimal("0.00"))
    assert by_user[1].owed_share == by_user[2].owed_share == Decimal("10.00")


def test_equal_split_dedupes_users():
    shares = equal_split(Decimal("9.00"), payer_id=1, user_ids=[1, 2, 2, 3])
    assert [s.user_id for s in shares] == [1, 2, 3]


def test_equal_split_rejects_bad_input():
    with pytest.raises(ValueError):
        equal_split(Decimal("10.00"), 1, [])
    with pytest.raises(ValueError):
        equal_split(Decimal("0.00"), 1, [1, 2])


def test_validate_shares_checks_sums():
    good = [Share(1, Decimal("30.00"), Decimal("10.00")), Share(2, Decimal("0.00"), Decimal("20.00"))]
    assert validate_shares(Decimal("30.00"), good) == good

    bad = [Share(1, Decimal("30.00"), Decimal("10.00")), Share(2, Decimal("0.00"), Decimal("10.00"))]
    with pytest.raises(ValueError, match="owed_share values sum to 20.00"):
        validate_shares(Decimal("30.00"), bad)

    with pytest.raises(ValueError, match="only once"):
        validate_shares(Decimal("30.00"), [Share(1, Decimal("30.00"), Decimal("15.00"))] * 2)


def test_users_params_flattens():
    params = users_params([Share(5, Decimal("12.5"), Decimal("0"))])
    assert params == {"users__0__user_id": 5, "users__0__paid_share": "12.50", "users__0__owed_share": "0.00"}
