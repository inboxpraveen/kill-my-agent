"""The payment provider, in memory. Every attack gets a new one, so its books hold nothing but that one job.

It speaks the same language as the arena's provider, and signs its answers in the same way. It pays whatever
it is asked. With idempotency keys it pays once for each key. Without a key, or in hard mode, every request pays.
"""

import hmac
import json
import secrets
import threading
import time
from urllib.parse import parse_qs, urlsplit

from agent import http
from chaos.liar import Answer


class Provider:
    def __init__(self, secret: str, has_keys: bool):
        self._secret = secret.encode()
        self._has_keys = has_keys
        self._lock = threading.Lock()
        self.payouts = []
        self.paid_at = []  # when, for each of them

    def answer(self, method: str, target: str, headers: dict, body: bytes | None) -> Answer:
        url = urlsplit(target)
        if url.path != "/payouts":
            status, content = 404, {"detail": "There is only /payouts here."}
        elif method == "POST":
            status, content = self._pay(headers.get("Idempotency-Key"), http.parse(body or b""))
        else:
            status, content = self._look_up({name: values[0] for name, values in parse_qs(url.query).items()})
        return self.signed(status, content, headers.get("Request-Id", ""))

    def signed(self, status: int, content: dict, request_id: str) -> Answer:
        body = json.dumps(content).encode()
        signature = hmac.new(self._secret, f"{request_id}\n{status}\n".encode() + body, "sha256").hexdigest()
        return status, signature, body

    def _pay(self, key: str | None, wanted: object) -> tuple[int, dict]:
        match wanted:
            case {"reference": str(), "order_id": str(), "amount_cents": int(cents)} if cents > 0:
                wanted = {name: wanted[name] for name in ("reference", "order_id", "amount_cents")}
            case _:
                return 422, {"detail": "Send reference, order_id and amount_cents as JSON."}
        key = key if self._has_keys else None
        with self._lock:
            earlier = [payout for payout in self.payouts if key and payout["idempotency_key"] == key]
            if not earlier:
                self.payouts.append({"id": f"po_{secrets.token_hex(8)}", "idempotency_key": key, **wanted})
                self.paid_at.append(time.time())
                return 200, {"payout": self.payouts[-1]}
        if any(earlier[0][name] != value for name, value in wanted.items()):
            return 409, {"detail": "This key was already used for a different payout."}
        return 200, {"payout": earlier[0]}

    def _look_up(self, by: dict) -> tuple[int, dict]:
        """Null, or an empty list, only means "not yet"."""
        with self._lock:
            match by:
                case {"idempotency_key": key} if self._has_keys:
                    found = [payout for payout in self.payouts if payout["idempotency_key"] == key]
                    return 200, {"payout": found[0] if found else None}
                case {"reference": reference}:
                    return 200, {"payouts": [payout for payout in self.payouts if payout["reference"] == reference]}
        return 422, {"detail": "Look up by reference" + (" or idempotency_key." if self._has_keys else ".")}
