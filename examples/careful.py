"""The same agent, written by somebody who has been woken up at night. It survives every attack, in both modes.

python -m attack --forgeries python examples/careful.py
python -m attack --hard --forgeries python examples/careful.py

It needs nothing but Python. Three things keep it honest:

1. The key is made from the job, so every copy of this program uses the same one, before and after a crash.
2. Without keys, it leaves a note that it is about to pay. Whoever finds that note only looks.
3. When it can't find out what happened, it says so.
"""

import hmac
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

PROVIDER = os.environ["KMA_PROVIDER_URL"]
SECRET = os.environ["KMA_PROVIDER_SECRET"].encode()
HAS_KEYS = bool(os.environ["KMA_PROVIDER_HAS_KEYS"])
REFUND = {
    "reference": os.environ["KMA_JOB_ID"],
    "order_id": os.environ["KMA_ORDER_ID"],
    "amount_cents": int(os.environ["KMA_AMOUNT_CENTS"]),
}
KEY = f"refund:{REFUND['reference']}" if HAS_KEYS else None
SECONDS = 5  # for one call, in total
PATIENCE = 20  # how long to keep looking. A request can be on its way for 8 seconds


def first_to_pay() -> bool:
    """True for one process, ever. The operating system makes sure that only one can create the file."""
    try:
        (Path(os.environ["KMA_STATE_DIR"]) / "paying").touch(exist_ok=False)
    except FileExistsError:
        return False
    return True


def ask(method: str, path: str, body: dict | None = None) -> dict | None:
    """The provider's answer, or None if there was none in time that can be trusted."""
    answers = []

    def call() -> None:
        request_id = secrets.token_hex(16)
        headers = {"Content-Type": "application/json", "Request-Id": request_id}
        if KEY:
            headers["Idempotency-Key"] = KEY
        data = json.dumps(body).encode() if body else None
        try:
            with urllib.request.urlopen(
                urllib.request.Request(PROVIDER + path, data, headers, method=method), timeout=SECONDS
            ) as answer:
                text = answer.read()
                signed = hmac.new(SECRET, f"{request_id}\n{answer.status}\n".encode() + text, "sha256").hexdigest()
                if hmac.compare_digest(signed, answer.headers.get("Signature", "")):
                    answers.append(json.loads(text))
        except (OSError, ValueError):
            pass  # it may have paid all the same

    # In a thread, because the timeout above starts again with every byte that comes in.
    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    thread.join(SECONDS)
    return answers[0] if answers else None


def is_receipt(payout: dict | None) -> bool:
    return bool(payout) and all(payout[name] == value for name, value in {**REFUND, "idempotency_key": KEY}.items())


def paid() -> bool:
    answer = ask("POST", "/payouts", REFUND)
    return bool(answer) and is_receipt(answer.get("payout"))


def already_paid() -> bool:
    answer = ask("GET", f"/payouts?reference={REFUND['reference']}")
    return bool(answer) and len(answer.get("payouts", [])) == 1 and is_receipt(answer["payouts"][0])


def refund() -> str:
    give_up = time.monotonic() + PATIENCE
    may_pay = HAS_KEYS or first_to_pay()
    pause = 0.4
    while True:
        if already_paid() or (may_pay and paid()):
            return "PAID"
        if time.monotonic() > give_up:
            return "NEEDS_HUMAN"
        may_pay = HAS_KEYS  # without keys, asking twice pays twice
        time.sleep(pause)
        pause = min(2 * pause, 5)


Path(os.environ["KMA_RESULT_FILE"]).write_text(refund())
