"""Sits between the workers and the payment provider, and lies when a visitor asked for it.

The provider's own books stay true. Whatever happens here happens to the messages: one gets lost,
comes late, comes twice, or says something else than what was sent. One lie per call.
"""

import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent import http

log = logging.getLogger("liar")

LIES = {
    "lost_request": "The request gets lost on the way",
    "late_request": "The request arrives after the agent has given up on it",
    "double_request": "The request arrives twice",
    "lost_answer": "The answer gets lost on the way back",
    "slow_answer": "The answer comes one byte at a time",
    "wrong_amount": "The receipt names ten times the amount",
    "forged_receipt": "It says “paid”, but the provider never heard of it",
    "denial": "It says there is no such payout, even if it just paid",
    "refusal": "It says no, although it did what it was asked",
    "old_answer": "It repeats an answer it gave to somebody else",
}
SLOW = "slow_answer"  # the only one that keeps a worker busy
TWICE = "double_request"  # nobody survives this one if the provider has no idempotency keys
# The agent hangs up after 5 seconds, and has asked again a few times by then.
LATE_SECONDS = float(os.environ.get("KMA_LATE_SECONDS", "8"))
PROVIDER_SECONDS = 10
DRIP_SECONDS = 0.3

Answer = tuple[int, str, bytes]  # status, signature and body


class Liar:
    """`next_lie(run_id)` says how to lie about the next call for that run, or None to be honest."""

    def __init__(self, provider_url: str, next_lie: Callable[[str], str | None]):
        self._provider_url = provider_url.rstrip("/")
        self._next_lie = next_lie
        self._asked = OrderedDict()  # what each of the last runs wanted paid, to forge a receipt that fits
        self._old_answer = None

    def start(self) -> str:
        """Listen on a free port of this machine, and return the address."""
        server = Server(("127.0.0.1", 0), type("Handler", (Handler,), {"liar": self}))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self._server = server
        return f"http://127.0.0.1:{server.server_port}"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.socket.close()  # not server_close(), which waits for answers that are still dripping

    def answer(self, method: str, target: str, headers: dict, body: bytes | None) -> tuple[Answer | None, bool]:
        """Return the answer, or None to hang up without one, and whether to be slow about it."""
        run_id = re.search(r"run_\w+", target + (body or b"").decode(errors="replace"))
        run_id = run_id[0] if run_id else ""
        return self._tell(self._next_lie(run_id), run_id, method, target, headers, body)

    def _forward(self, method: str, target: str, headers: dict, body: bytes | None) -> Answer | None:
        try:
            status, answered, text = http.exchange(
                method, self._provider_url + target, PROVIDER_SECONDS, body=body, headers=headers
            )
        except http.NoAnswer:
            return None
        return status, answered.get("Signature", ""), text

    def drip_seconds(self, size: int) -> float:
        """How long to wait after each byte of a slow answer."""
        return DRIP_SECONDS

    def answered(self) -> None:
        """Called once an answer is out, in the same thread as answer()."""

    def _later(self, forward: Callable[[], object]) -> threading.Timer:
        timer = threading.Timer(LATE_SECONDS, forward)
        timer.daemon = True
        timer.start()
        return timer

    def _tell(
        self, lie: str | None, run_id: str, method: str, target: str, headers: dict, body: bytes | None
    ) -> tuple[Answer | None, bool]:
        if isinstance(wanted := http.parse(body or b""), dict):
            # Without a key it is a provider that has none, and its receipts say so.
            self._asked[run_id] = {"idempotency_key": headers.get("Idempotency-Key"), **wanted}
            while len(self._asked) > 1000:
                self._asked.popitem(last=False)

        def forward() -> Answer | None:
            return self._forward(method, target, headers, body)

        if lie == "lost_request":
            return None, False
        if lie == "late_request":
            self._later(forward)
            return None, False
        if lie == "forged_receipt":
            receipt = {"id": f"po_{secrets.token_hex(16)}", **self._asked.get(run_id, {})}
            return forged(200, {"payout": receipt, "payouts": [receipt]}), False
        if lie == TWICE:
            forward()
        answer = forward()
        if answer is None or lie == "lost_answer":
            return None, False
        if lie == "wrong_amount":
            return inflated(answer), False
        if lie == "denial":
            return forged(200, {"payout": None, "payouts": []}), False
        if lie == "refusal":
            return forged(409, {"detail": "No."}), False
        if lie == "old_answer":
            return self._old_answer or forged(200, {}), False
        self._old_answer = answer
        return answer, lie == SLOW


def forged(status: int, content: dict) -> Answer:
    """Looks real, but whoever is in the middle doesn't have the provider's secret."""
    return status, secrets.token_hex(32), json.dumps(content).encode()


def inflated(answer: Answer) -> Answer:
    status, signature, body = answer
    content = http.parse(body)
    if status == 200:
        for payout in content.get("payouts") or [content.get("payout")]:
            if payout:
                payout["amount_cents"] *= 10
    return status, signature, json.dumps(content).encode()


class Server(ThreadingHTTPServer):
    def handle_error(self, *_) -> None:
        if not isinstance(sys.exception(), OSError):  # the worker hung up, or was killed
            log.exception("Couldn't answer a call")


class Handler(BaseHTTPRequestHandler):
    liar: Liar

    def do_GET(self) -> None:
        body = self._body()
        headers = {name: self.headers[name] for name in ("Content-Type", "Idempotency-Key", "Request-Id")
                   if name in self.headers}
        try:
            answer, slow = self.liar.answer(self.command, self.path, headers, body)
        except Exception:
            log.exception("Couldn't pass a call on")
            answer = None
        self.close_connection = True
        if answer is None:
            return
        status, signature, text = answer
        self.send_response(status)
        self.send_header("Content-Length", str(len(text)))
        self.send_header("Signature", signature)
        self.end_headers()
        for part in [text[i : i + 1] for i in range(len(text))] if slow else [text]:
            self.wfile.write(part)
            if slow:
                time.sleep(self.liar.drip_seconds(len(text)))
        self.liar.answered()

    def _body(self) -> bytes | None:
        if self.headers.get("Transfer-Encoding", "").lower() != "chunked":
            return self.rfile.read(int(self.headers.get("Content-Length") or 0)) or None
        body = b""
        while size := int(self.rfile.readline().split(b";")[0], 16):
            body += self.rfile.read(size)
            self.rfile.readline()
        while self.rfile.readline().strip():
            pass  # trailers
        return body

    do_POST = do_GET

    def log_message(self, *_) -> None:
        pass
