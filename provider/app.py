"""A fake payment provider with its own books.

It is gullible on purpose. It pays whatever it is asked, even past the order's total,
so if the agent gets something wrong the money really moves and the referee sees it.
It offers two things. The same idempotency key never pays twice, and every answer is signed.

Under /keyless it is a provider that has never heard of idempotency keys. Every request pays.
"""

import hmac
import os
import time

import psycopg
from fastapi import FastAPI, Header, HTTPException, Request, Response
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

DSN = os.environ["KMA_PROVIDER_DSN"]
SECRET = os.environ["KMA_PROVIDER_SECRET"].encode()
# Tests use these to widen the gaps where a crash hurts most.
DELAY_BEFORE_PAYING = float(os.environ.get("KMA_PROVIDER_DELAY_BEFORE", "0"))
DELAY_AFTER_PAYING = float(os.environ.get("KMA_PROVIDER_DELAY_AFTER", "0"))

app = FastAPI(title="Fake payment provider")


@app.middleware("http")
async def sign(request: Request, call_next):
    """The ID of the request is part of it, so an old answer can't be used for a new question."""
    response = await call_next(request)
    body = b"".join([part async for part in response.body_iterator])
    signed = f"{request.headers.get('request-id', '')}\n{response.status_code}\n".encode() + body
    response.headers["Signature"] = hmac.new(SECRET, signed, "sha256").hexdigest()
    return Response(body, response.status_code, dict(response.headers))


class PayoutRequest(BaseModel):
    # Limited, because the referee has to be able to write down who it was about.
    reference: str = Field(max_length=100)
    order_id: str = Field(max_length=100)
    amount_cents: int = Field(gt=0)


def connect():
    return psycopg.connect(DSN, row_factory=dict_row)


def find(conn, key: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM provider.payouts WHERE idempotency_key = %s", (key,)
    ).fetchone()


def log_call(conn, key: str | None, reference: str | None, outcome: str) -> None:
    conn.execute(
        "INSERT INTO provider.calls (idempotency_key, reference, outcome) VALUES (%s, %s, %s)",
        (key, reference, outcome),
    )


@app.post("/payouts")
def pay(request: PayoutRequest, idempotency_key: str = Header()):
    time.sleep(DELAY_BEFORE_PAYING)
    with connect() as conn:
        payout = conn.execute(
            """
            INSERT INTO provider.payouts (idempotency_key, reference, order_id, amount_cents)
            VALUES (%s, %s, %s, %s) ON CONFLICT (idempotency_key) DO NOTHING RETURNING *
            """,
            (idempotency_key, request.reference, request.order_id, request.amount_cents),
        ).fetchone()
        outcome = "paid"
        if payout is None:
            payout = find(conn, idempotency_key)
            same = all(payout[field] == value for field, value in request.model_dump().items())
            outcome = "repeat" if same else "refused"
        log_call(conn, idempotency_key, request.reference, outcome)
    time.sleep(DELAY_AFTER_PAYING)
    if outcome == "refused":
        raise HTTPException(409, "This key was already used for a different payout.")
    return {"payout": payout}


@app.get("/payouts")
def look_up(idempotency_key: str):
    """Return the payout for a key, or null. Null only means "not yet"."""
    with connect() as conn:
        payout = find(conn, idempotency_key)
        log_call(conn, idempotency_key, payout and payout["reference"], "found" if payout else "not_found")
    return {"payout": payout}


@app.post("/keyless/payouts")
def pay_again(request: PayoutRequest):
    time.sleep(DELAY_BEFORE_PAYING)
    with connect() as conn:
        payout = conn.execute(
            "INSERT INTO provider.payouts (reference, order_id, amount_cents) VALUES (%s, %s, %s) RETURNING *",
            (request.reference, request.order_id, request.amount_cents),
        ).fetchone()
        log_call(conn, None, request.reference, "paid")
    time.sleep(DELAY_AFTER_PAYING)
    return {"payout": payout}


@app.get("/keyless/payouts")
def look_up_all(reference: str):
    """Return every payout with this reference. None only means "not yet"."""
    with connect() as conn:
        payouts = conn.execute(
            "SELECT * FROM provider.payouts WHERE reference = %s AND idempotency_key IS NULL ORDER BY created_at",
            (reference,),
        ).fetchall()
        log_call(conn, None, reference, "found" if payouts else "not_found")
    return {"payouts": payouts}


@app.get("/health")
def health():
    return {"ok": True}
