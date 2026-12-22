"""Public API for the arena.

There is no login in v0.1, so anyone who can reach this can also approve refunds. Keep it
on localhost until v0.2 separates visitors from the person who approves.
"""

import json
import os
import re
import secrets
from pathlib import Path
from typing import Annotated, Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from psycopg.rows import dict_row
from pydantic import BaseModel, Field, field_validator

from agent.checkpoints import CHECKPOINTS
from agent.model import MAX_ARGUMENTS, storable
from engine import ledger

DSN = os.environ["KMA_API_DSN"]
PAGE = Path(__file__).parent.parent / "arena" / "index.html"
MAX_BODY = 200_000  # room for the largest valid request
MARKER = re.compile("[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")

app = FastAPI(title="kill-my-agent")


@app.middleware("http")
async def limit_body(request, call_next):
    """Turn away huge bodies before reading them. uvicorn holds a body to its stated length."""
    if request.method == "POST":
        length = request.headers.get("content-length", "")
        if not length.isdigit():
            return JSONResponse({"detail": "Say how long the body is."}, 411)
        if int(length) > MAX_BODY:
            return JSONResponse({"detail": "That request is too big."}, 413)
    return await call_next(request)


@app.exception_handler(RequestValidationError)
def refuse(_, error: RequestValidationError):
    """Say what's wrong without echoing the input, which may not even be valid text."""
    return JSONResponse({"detail": [{"loc": e["loc"], "msg": e["msg"]} for e in error.errors()]}, 422)


def existing_run(run_id: str) -> str:
    if re.fullmatch("run_[0-9a-f]{12}", run_id):
        with connect() as conn:
            if conn.execute("SELECT 1 FROM core.runs WHERE id = %s", (run_id,)).fetchone():
                return run_id
    raise HTTPException(404, "There is no such run.")


RunId = Annotated[str, Depends(existing_run)]


class ToolCall(BaseModel):
    name: str = Field(max_length=100)
    arguments: dict

    @field_validator("arguments")
    @classmethod
    def is_reasonable(cls, value):
        # A model that sent this would be asked again. A script would only repeat itself.
        if not storable(value) or len(json.dumps(value)) > MAX_ARGUMENTS:
            raise ValueError("too long, too deep, or contains something that can't be stored")
        return value


class NewRun(BaseModel):
    shop: Literal["sunny", "moon"]
    message: str = Field(min_length=1, max_length=2000)
    paid_cents: int = Field(3000, ge=1, le=1_000_000, description="Price of the new order")
    order_id: str | None = Field(None, max_length=40, description="Reuse an order instead")
    kill_at: list[Literal[tuple(CHECKPOINTS)]] = Field(
        [], max_length=20, description="Repeat a checkpoint to kill there more than once"
    )
    script: list[ToolCall] | None = Field(
        None, max_length=20, description="Be the model: tool calls to use instead of asking one"
    )

    @field_validator("message", "order_id")
    @classmethod
    def can_be_stored(cls, value):
        if not storable(value):
            raise ValueError("contains characters that can't be stored")
        return value


class Decision(BaseModel):
    approved: bool


def connect():
    # If this process freezes mid-transaction, Postgres lets go of its locks after 5 seconds.
    return psycopg.connect(DSN, row_factory=dict_row, options="-c idle_in_transaction_session_timeout=5s")


@app.get("/", include_in_schema=False)
def page():
    return FileResponse(PAGE)


@app.get("/api/setup")
def setup():
    with connect() as conn:
        shops = conn.execute("SELECT id, name, approval_limit_cents FROM core.shops ORDER BY id DESC")
        return {"shops": shops.fetchall(), "checkpoints": CHECKPOINTS}


@app.post("/api/runs", status_code=201)
def create_run(new: NewRun):
    with connect() as conn:
        order_id = new.order_id
        if order_id is None:
            order_id = f"{new.shop[:3].upper()}-{secrets.token_hex(5).upper()}"
            item = {"sunny": "Striped socks", "moon": "Crater mug"}[new.shop]
            conn.execute(
                "INSERT INTO core.orders (id, shop_id, item, paid_cents) VALUES (%s, %s, %s, %s)",
                (order_id, new.shop, item, new.paid_cents),
            )
        script = [call.model_dump() for call in new.script] if new.script is not None else None
        try:
            run_id = ledger.open_run(
                conn, shop_id=new.shop, order_id=order_id, message=new.message, script=script
            )
        except psycopg.errors.ForeignKeyViolation:
            raise HTTPException(404, "That shop has no such order.") from None
        # Same transaction as the run, so no worker can get past a checkpoint first.
        for point in set(new.kill_at):
            conn.execute(
                "INSERT INTO chaos.kill_plans (run_id, point, times_left) VALUES (%s, %s, %s)",
                (run_id, point, new.kill_at.count(point)),
            )
    return {"run_id": run_id, "order_id": order_id}


@app.get("/api/runs")
def list_runs():
    with connect() as conn:
        return conn.execute(
            """
            SELECT r.id, r.shop_id, r.order_id, r.status, r.created_at, f.amount_cents,
                   (SELECT count(*) FROM chaos.kills k WHERE k.run_id = r.id) AS kills,
                   (SELECT count(*) FROM referee.breaks b WHERE b.run_id = r.id) AS breaks
            FROM core.runs r LEFT JOIN core.refunds f ON f.run_id = r.id
            ORDER BY r.created_at DESC LIMIT 30
            """
        ).fetchall()


@app.get("/api/runs/{run_id}")
def show_run(run_id: RunId):
    """One run, with the agent's trace, the kills and the provider's log merged by time."""
    with connect() as conn:
        run = conn.execute(
            """
            SELECT r.id, r.shop_id, r.order_id, r.message, r.status, r.created_at, r.finished_at,
                   r.token_budget, o.paid_cents, f.amount_cents, f.status AS refund_status,
                   (SELECT coalesce(sum(coalesce(used_tokens, reserved_tokens)), 0)::int
                    FROM core.model_calls WHERE run_id = r.id) AS tokens,
                   (SELECT count(*) FROM provider.payouts WHERE reference = r.id) AS payouts
            FROM core.runs r
            JOIN core.orders o ON o.id = r.order_id
            LEFT JOIN core.refunds f ON f.run_id = r.id
            WHERE r.id = %s
            """,
            (run_id,),
        ).fetchone()
        run["trace"] = conn.execute(
            """
            SELECT at, 'agent' AS source, kind, payload FROM core.events WHERE run_id = %(run)s
            UNION ALL
            SELECT sent_at, 'customer', 'told', jsonb_build_object('body', body)
            FROM core.messages WHERE run_id = %(run)s
            UNION ALL
            SELECT at, 'chaos', 'killed', jsonb_build_object('point', point, 'pid', pid)
            FROM chaos.kills WHERE run_id = %(run)s
            UNION ALL
            SELECT at, 'provider', outcome, '{}' FROM provider.calls
            WHERE reference = %(run)s
               OR idempotency_key IN (SELECT idempotency_key FROM core.refunds WHERE run_id = %(run)s)
            ORDER BY at
            """,
            {"run": run_id},
        ).fetchall()
        for step in run["trace"]:
            step["payload"] = tidy(step["payload"])
        run["breaks"] = conn.execute(
            "SELECT rule, detail, found_at FROM referee.breaks WHERE run_id = %s ORDER BY rule", (run_id,)
        ).fetchall()
        run["judged"] = conn.execute(
            # The extra second covers the gap between setting finished_at and committing it.
            "SELECT coalesce(bool_or(started_at > %s::timestamptz + interval '1 second'), false) AS judged"
            " FROM referee.last_check",
            (run["finished_at"],),
        ).fetchone()["judged"]
    return run


def tidy(payload: dict) -> dict:
    """Unpack tool results for reading, and keep the referee's order markers private."""
    payload = json.loads(MARKER.sub("(hidden)", json.dumps(payload)))
    message = payload.get("message")
    if isinstance(message, dict) and message.get("role") == "tool":
        message["content"] = json.loads(message["content"])
        message["content"].get("order", {}).pop("internal_ref", None)
    return payload


@app.post("/api/runs/{run_id}/decision")
def decide(run_id: RunId, decision: Decision):
    with connect() as conn:
        if not ledger.decide(conn, run_id, approved=decision.approved, decided_by="local operator"):
            raise HTTPException(409, "That run isn't waiting for a decision.")
    return {"ok": True}


@app.get("/api/scoreboard")
def scoreboard():
    with connect() as conn:
        totals = conn.execute(
            """
            SELECT (SELECT count(*) FROM core.runs) AS runs,
                   (SELECT count(*) FROM core.runs WHERE status = 'PAID') AS paid,
                   (SELECT count(*) FROM core.runs WHERE status = 'NEEDS_HUMAN') AS needs_human,
                   (SELECT count(*) FROM chaos.kills) AS kills,
                   (SELECT clock_timestamp() - started_at < interval '10 seconds'
                    FROM referee.last_check) AS referee_awake
            """
        ).fetchone()
        breaks = conn.execute(
            "SELECT rule, run_id, detail, found_at FROM referee.breaks ORDER BY found_at DESC"
        ).fetchall()
    return {**totals, "referee_awake": bool(totals["referee_awake"]), "breaks": breaks}
