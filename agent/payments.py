"""Client for the payment provider. Anything short of a clear answer is `PaymentUnknown`."""

import json
from collections.abc import Callable
from urllib.parse import urlencode

from agent import http
from agent.model import storable


class PaymentUnknown(Exception):
    """The money may or may not have moved."""


class PaymentRefused(Exception):
    """The provider clearly said no."""


class PaymentProvider:
    def __init__(self, url: str, timeout: float):
        self._url = url.rstrip("/") + "/payouts"
        self._timeout = timeout

    def pay(self, refund: dict, on_sent: Callable[[], None]) -> str:
        """Ask for the payout and return the provider's reference.

        `on_sent` runs once the request is on the wire, before any answer is read.
        """
        body = {
            "reference": refund["run_id"],
            "order_id": refund["order_id"],
            "amount_cents": refund["amount_cents"],
        }
        answer = self._call(
            "POST", self._url,
            body=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Idempotency-Key": refund["idempotency_key"]},
            on_sent=on_sent,
        )
        return self._reference(answer, refund)

    def find(self, refund: dict) -> str | None:
        """Return the reference if this refund was paid.

        None is not proof that it wasn't: an earlier request may still be in flight.
        """
        query = urlencode({"idempotency_key": refund["idempotency_key"]})
        answer = self._call("GET", f"{self._url}?{query}")
        if isinstance(answer, dict) and "payout" in answer and answer["payout"] is None:
            return None
        return self._reference(answer, refund)

    def _call(self, method: str, url: str, **options):
        try:
            status, answer = http.call(method, url, self._timeout, **options)
        except http.NoAnswer as error:
            raise PaymentUnknown(f"No answer ({error})") from error
        if 400 <= status < 500 and status not in (408, 425, 429):
            raise PaymentRefused(f"HTTP {status}")
        if status != 200:
            raise PaymentUnknown(f"HTTP {status}")
        return answer

    @staticmethod
    def _reference(answer, refund: dict) -> str:
        """Accept a receipt only if it is for exactly this refund."""
        payout = answer.get("payout") if isinstance(answer, dict) else None
        expected = {
            "idempotency_key": refund["idempotency_key"],
            "reference": refund["run_id"],
            "order_id": refund["order_id"],
            "amount_cents": refund["amount_cents"],
        }
        if not isinstance(payout, dict) or any(payout.get(name) != value for name, value in expected.items()):
            raise PaymentUnknown("The receipt doesn't match this refund")
        reference = payout.get("id")
        if not isinstance(reference, str) or not reference or not storable(reference):
            raise PaymentUnknown("The receipt has no usable ID")
        return reference
