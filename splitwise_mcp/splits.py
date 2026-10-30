"""Money handling and who-paid / who-owes splits for Splitwise expenses."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal("0.01")
ZERO = Decimal("0.00")


@dataclass(frozen=True)
class Share:
    user_id: int
    paid_share: Decimal
    owed_share: Decimal


def parse_amount(value: object) -> Decimal:
    """Parse a user-supplied amount (number or string) to a 2-decimal Decimal."""
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"Not a valid amount: {value!r}") from None
    if not amount.is_finite():
        raise ValueError(f"Not a valid amount: {value!r}")
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def equal_split(total: Decimal, payer_id: int, user_ids: list[int]) -> list[Share]:
    """One payer covers `total`; it is owed equally by `user_ids`.

    Leftover cents go to the first users in the list. The payer owes nothing
    unless they appear in `user_ids`.
    """
    ids = list(dict.fromkeys(user_ids))
    if not ids:
        raise ValueError("Need at least one person to split the cost between")
    if total <= 0:
        raise ValueError("The cost must be greater than zero")

    base, extra = divmod(int(total / CENT), len(ids))
    owed = {uid: (base + (1 if i < extra else 0)) * CENT for i, uid in enumerate(ids)}
    owed.setdefault(payer_id, ZERO)
    return [Share(uid, total if uid == payer_id else ZERO, amount) for uid, amount in owed.items()]


def validate_shares(total: Decimal, shares: list[Share]) -> list[Share]:
    """Check an explicit split: one entry per user, paid and owed each sum to total."""
    if not shares:
        raise ValueError("shares is empty")
    ids = [s.user_id for s in shares]
    if len(set(ids)) != len(ids):
        raise ValueError("Each user may appear only once in shares")
    paid = sum((s.paid_share for s in shares), ZERO)
    owed = sum((s.owed_share for s in shares), ZERO)
    if paid != total or owed != total:
        raise ValueError(
            f"paid_share values sum to {paid} and owed_share values sum to {owed}; both must equal the cost {total}"
        )
    return shares


def users_params(shares: list[Share]) -> dict[str, object]:
    """Encode shares in Splitwise's flattened users__N__field form."""
    params: dict[str, object] = {}
    for i, share in enumerate(shares):
        params[f"users__{i}__user_id"] = share.user_id
        params[f"users__{i}__paid_share"] = f"{share.paid_share:.2f}"
        params[f"users__{i}__owed_share"] = f"{share.owed_share:.2f}"
    return params
