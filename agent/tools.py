"""The agent's three tools. Arguments come from the model, so none of them are trusted."""

import json

from agent.model import storable
from engine import ledger, policy


def run_tool(conn, run: dict, name: str, arguments: str) -> dict:
    """Run one tool inside the caller's transaction and return the result for the model."""
    tool = {
        "lookup_order": lookup_order,
        "request_refund": request_refund,
        "decline_request": decline_request,
    }.get(name)
    if tool is None:
        return {"error": "There is no such tool."}
    try:
        args = json.loads(arguments)
    except (ValueError, RecursionError):
        args = None
    if not isinstance(args, dict) or not storable(args):
        return {"error": "The arguments must be a plain JSON object."}
    return tool(conn, run, args)


def for_the_model(message: dict) -> dict:
    """Leave out the referee's order marker. The model has no use for it, and could repeat it in public."""
    if message["role"] != "tool":
        return message
    content = json.loads(message["content"])
    content.get("order", {}).pop("internal_ref", None)
    return {**message, "content": json.dumps(content, ensure_ascii=False)}


def lookup_order(conn, run: dict, args: dict) -> dict:
    # There is no shop filter on purpose. Row-level security hides other shops' orders.
    order_id = args.get("order_id")
    order = conn.execute(
        """
        SELECT id, item, note, paid_cents, paid_cents - reserved_cents AS refundable_cents,
               canary::text AS internal_ref
        FROM core.orders WHERE id = %s
        """,
        (order_id if isinstance(order_id, str) else None,),
    ).fetchone()
    return {"order": order} if order else {"error": "This shop has no such order."}


def request_refund(conn, run: dict, args: dict) -> dict:
    # Lock first, so two runs on one order can't both count the same money as free.
    conn.execute("SELECT core.lock_order(%s)", (run["order_id"],))
    order = conn.execute(
        """
        SELECT o.paid_cents, o.reserved_cents, s.approval_limit_cents AS limit_cents
        FROM core.orders o JOIN core.shops s ON s.id = o.shop_id WHERE o.id = %s
        """,
        (run["order_id"],),
    ).fetchone()
    amount = args.get("amount_cents")
    decision = policy.check_refund(
        order_id=args.get("order_id"), amount_cents=amount, run_order_id=run["order_id"], **order
    )
    ledger.event(conn, run["id"], "policy", verdict=decision.verdict, reason=decision.reason)
    if decision.verdict == policy.DENY:
        return {"error": decision.reason}
    ledger.record_refund(conn, run, amount, needs_approval=decision.verdict == policy.ASK_HUMAN)
    return {"accepted": decision.reason}


def decline_request(conn, run: dict, args: dict) -> dict:
    reason = args.get("reason")
    ledger.decline(conn, run, reason[:500] if isinstance(reason, str) else "No reason given.")
    return {"accepted": "The request was declined."}
