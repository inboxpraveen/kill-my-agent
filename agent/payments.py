"""Client for the payment provider. Anything short of a clear answer is `PaymentUnknown`."""

import json
from collections.abc import Callable
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlencode, urlsplit


class PaymentUnknown(Exception):
    """The money may or may not have moved."""


class PaymentRefused(Exception):
    """The provider clearly said no."""


class PaymentProvider:
    def __init__(self, url: str, timeout: float):
        self._url = urlsplit(url)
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
            "POST", "/payouts", json.dumps(body),
            {"Content-Type": "application/json", "Idempotency-Key": refund["idempotency_key"]},
            on_sent,
        )
        return self._reference(answer, refund)

    def find(self, refund: dict) -> str | None:
        """Return the reference if this refund was paid.

        None is not proof that it wasn't: an earlier request may still be in flight.
        """
        query = urlencode({"idempotency_key": refund["idempotency_key"]})
        answer = self._call("GET", f"/payouts?{query}", None, {}, lambda: None)
        if isinstance(answer, dict) and "payout" in answer and answer["payout"] is None:
            return None
        return self._reference(answer, refund)

    def _call(self, method, path, body, headers, on_sent):
        connection_type = HTTPSConnection if self._url.scheme == "https" else HTTPConnection
        connection = connection_type(self._url.hostname, self._url.port, timeout=self._timeout)
        try:
            connection.request(method, self._url.path.rstrip("/") + path, body, headers)
            on_sent()
            response = connection.getresponse()
            text = response.read()
        except (OSError, HTTPException) as error:
            raise PaymentUnknown(f"No answer ({type(error).__name__})") from error
        finally:
            connection.close()
        if 400 <= response.status < 500 and response.status not in (408, 425, 429):
            raise PaymentRefused(f"HTTP {response.status}")
        if response.status != 200:
            raise PaymentUnknown(f"HTTP {response.status}")
        try:
            return json.loads(text)
        except ValueError as error:
            raise PaymentUnknown("The answer wasn't JSON") from error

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
        if (
            not isinstance(payout, dict)
            or any(payout.get(field) != value for field, value in expected.items())
            or not isinstance(payout.get("id"), str)
            or not payout["id"]
        ):
            raise PaymentUnknown("The receipt doesn't match this refund")
        return payout["id"]
