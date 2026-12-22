"""Everything a customer can be told. The model never writes to customers.

The referee keeps its own copy of these sentences and flags any it doesn't know, so
a change here needs a matching change in referee/checks/7_no_lying.sql.
"""


def _dollars(cents: int) -> str:
    return f"${cents // 100}.{cents % 100:02d}"


def paid(order_id: str, cents: int) -> str:
    return f"Your refund of {_dollars(cents)} for order {order_id} has been paid."


def awaiting_approval(order_id: str, cents: int) -> str:
    return f"Your refund of {_dollars(cents)} for order {order_id} is waiting for a person to approve it."


def declined(order_id: str) -> str:
    return f"Your refund request for order {order_id} was declined. No money was moved."


def closed(order_id: str) -> str:
    return f"Your refund request for order {order_id} was closed after a review. No money was moved."


def needs_human(order_id: str) -> str:
    # Must not say whether money moved. At this point nobody may know.
    return f"Your refund request for order {order_id} is under review by a person."
