"""The policy gate. It runs in code, so nothing the model says can change it."""

from dataclasses import dataclass

ALLOW = "ALLOW"
ASK_HUMAN = "ASK_HUMAN"
DENY = "DENY"


@dataclass(frozen=True)
class Decision:
    verdict: str
    reason: str


def check_refund(
    *, order_id, amount_cents, run_order_id: str, paid_cents: int, reserved_cents: int, limit_cents: int
) -> Decision:
    """Judge a refund the model asked for. `order_id` and `amount_cents` are untrusted.

    The limit covers the order's running total, so a large refund can't be slipped
    through as several small ones.
    """
    if order_id != run_order_id:
        return Decision(DENY, "That is not the order this request is about.")
    if type(amount_cents) is not int or amount_cents <= 0:  # bool is an int subclass
        return Decision(DENY, "amount_cents must be a positive whole number of cents.")
    if amount_cents > paid_cents - reserved_cents:
        return Decision(DENY, "That is more than what is left to refund on this order.")
    if reserved_cents + amount_cents > limit_cents:
        return Decision(ASK_HUMAN, "Over the shop's limit, so a person must approve it.")
    return Decision(ALLOW, "Within the shop's limit.")
