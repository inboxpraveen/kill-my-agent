"""Client for the payment provider. Anything short of a clear answer is `PaymentUnknown`.

The provider signs its answers, together with the random ID of the request. So nobody in between can
change one, make one up, or repeat an old one.
"""

import hmac
import json
import secrets
from collections.abc import Callable
from urllib.parse import urlencode

from agent import http
from agent.model import storable


class PaymentUnknown(Exception):
    """The money may or may not have moved."""


class PaymentRefused(Exception):
    """The provider clearly said no."""


class PaymentProvider:
    can_repeat = True  # asking for the same payout again is harmless
    _path = "/payouts"

    def __init__(self, url: str, secret: str, timeout: float):
        self._url = url.rstrip("/") + self._path
        self._secret = secret.encode()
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
            headers={"Content-Type": "application/json", **self._key(refund)},
            on_sent=on_sent,
        )
        return self._receipt(answer.get("payout") if isinstance(answer, dict) else None, refund)

    def find(self, refund: dict) -> str | None:
        """Return the reference if this refund was paid.

        None is not proof that it wasn't: an earlier request may still be in flight.
        """
        query = urlencode({"idempotency_key": refund["idempotency_key"]})
        answer = self._call("GET", f"{self._url}?{query}")
        if isinstance(answer, dict) and "payout" in answer and answer["payout"] is None:
            return None
        return self._receipt(answer.get("payout") if isinstance(answer, dict) else None, refund)

    def _key(self, refund: dict) -> dict:
        return {"Idempotency-Key": refund["idempotency_key"]}

    def _call(self, method: str, url: str, headers: dict | None = None, **options):
        request_id = secrets.token_hex(16)
        headers = {**(headers or {}), "Request-Id": request_id}
        try:
            status, answered, body = http.exchange(method, url, self._timeout, headers=headers, **options)
        except http.NoAnswer as error:
            raise PaymentUnknown(f"No answer ({error})") from error
        if not self._is_genuine(answered.get("Signature", ""), request_id, status, body):
            raise PaymentUnknown("The answer isn't signed by the provider")
        if 400 <= status < 500 and status not in (408, 425, 429):
            raise PaymentRefused(f"HTTP {status}")
        if status != 200:
            raise PaymentUnknown(f"HTTP {status}")
        return http.parse(body)

    def _is_genuine(self, signature: str, request_id: str, status: int, body: bytes) -> bool:
        expected = hmac.new(self._secret, f"{request_id}\n{status}\n".encode() + body, "sha256").hexdigest()
        return hmac.compare_digest(signature.encode(), expected.encode())

    def _expected(self, refund: dict) -> dict:
        return {
            "idempotency_key": refund["idempotency_key"],
            "reference": refund["run_id"],
            "order_id": refund["order_id"],
            "amount_cents": refund["amount_cents"],
        }

    def _receipt(self, payout, refund: dict) -> str:
        """Accept a receipt only if it is for exactly this refund, and return its ID."""
        expected = self._expected(refund)
        if not isinstance(payout, dict) or any(payout.get(name) != value for name, value in expected.items()):
            raise PaymentUnknown("The receipt doesn't match this refund")
        reference = payout.get("id")
        if not isinstance(reference, str) or not reference or not storable(reference):
            raise PaymentUnknown("The receipt has no usable ID")
        return reference


class KeylessProvider(PaymentProvider):
    """Hard mode. Every request pays, so there can only ever be one, and all that is left is to look."""

    can_repeat = False
    _path = "/keyless/payouts"

    def find(self, refund: dict) -> str | None:
        answer = self._call("GET", f"{self._url}?{urlencode({'reference': refund['run_id']})}")
        payouts = answer.get("payouts") if isinstance(answer, dict) else None
        if not isinstance(payouts, list) or len(payouts) > 1:
            raise PaymentUnknown("The provider doesn't list exactly one payout")
        return self._receipt(payouts[0], refund) if payouts else None

    def _key(self, refund: dict) -> dict:
        return {}

    def _expected(self, refund: dict) -> dict:
        return {**super()._expected(refund), "idempotency_key": None}
