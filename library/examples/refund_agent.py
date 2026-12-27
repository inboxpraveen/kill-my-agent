"""An agent on actonce, for the attacks in this repo. It needs a Postgres in ACTONCE_DSN.

python -m attack python library/examples/refund_agent.py
python -m attack --hard python library/examples/refund_agent.py
"""

import json
import os
import urllib.request
from pathlib import Path

import psycopg

import actonce

DSN = os.environ["ACTONCE_DSN"]
JOB = os.environ["KMA_JOB_ID"]
HAS_KEYS = bool(os.environ["KMA_PROVIDER_HAS_KEYS"])


def ask(method: str, path: str, body: dict | None = None, key: str = "") -> dict:
    request = urllib.request.Request(
        os.environ["KMA_PROVIDER_URL"] + path, json.dumps(body).encode() if body else None,
        {"Content-Type": "application/json", "Idempotency-Key": key}, method=method,
    )
    with urllib.request.urlopen(request, timeout=5) as answer:
        return json.load(answer)


def pay(action: actonce.Action) -> dict:
    return ask("POST", "/payouts", action.request, action.key)["payout"]


def find(action: actonce.Action) -> dict | None:
    payouts = ask("GET", f"/payouts?reference={action.request['reference']}")["payouts"]
    return payouts[0] if payouts else None


def refund(job: actonce.Job) -> str:
    # Where your model would look at the order. It is asked once, and the answer is remembered.
    amount = job.step("decide", lambda: job.data["amount_cents"], seconds=5)
    receipt = job.once(
        "pay", pay, look_up=find, can_repeat_for=3600 if HAS_KEYS else 0, seconds=5,
        request={"reference": job.id, "order_id": job.data["order_id"], "amount_cents": amount},
    )
    return receipt["id"]


with psycopg.connect(DSN, autocommit=True) as conn:
    actonce.install(conn)
    data = {"order_id": os.environ["KMA_ORDER_ID"], "amount_cents": int(os.environ["KMA_AMOUNT_CENTS"])}
    actonce.add(conn, JOB, data, queue=JOB, time_limit=50)
    worker = actonce.Worker(DSN, refund, queue=JOB, lease_seconds=2)
    while (status := actonce.show(conn, JOB)["status"]) not in ("DONE", "NEEDS_HUMAN"):
        worker.run_once()

Path(os.environ["KMA_RESULT_FILE"]).write_text("PAID" if status == "DONE" else "NEEDS_HUMAN")
