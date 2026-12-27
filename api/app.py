"""Public API for the arena.

Anyone can start runs and read them. Approving refunds and dealing with what goes wrong
takes the operator's key, if one is set. See api/visitors.py.
"""

import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator

from agent.checkpoints import CHECKPOINTS
from agent.config import Config
from agent.model import MAX_ARGUMENTS, storable
from agent.payments import KeylessProvider, PaymentProvider, PaymentRefused, PaymentUnknown
from api.visitors import PUBLIC, RateLimit, is_operator, operator_only, sent_by_another_page
from chaos.liar import LIES, SLOW, TWICE
from engine import ledger

DSN = os.environ["KMA_API_DSN"]
PAGE = Path(__file__).parent.parent / "arena" / "index.html"
MAX_BODY = 200_000  # room for the largest valid request
MAX_SCRIPT = 25_000  # characters. A longer one runs out of tokens before it ends.
# When public. With more runs than this waiting, nobody's gets done in time.
MAX_WAITING = 60
# Approved refunds on their way. They all have the same two minutes, and a small server needs some room.
MAX_APPROVED = 50
# When public. Postgres stops for good on a full disk, so new runs are turned away long before.
MAX_DATABASE = float(os.environ.get("KMA_MAX_DATABASE_GB", "2")) * 1e9
MARKER = re.compile("[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# Steps that carry text from a visitor or the model.
SPOKEN = {"requested", "model_replied", "tool_result", "finished"}
OPERATOR = [Depends(operator_only)]

app = FastAPI(title="kill-my-agent")
rate_limit = RateLimit()


@app.middleware("http")
async def turn_away(request, call_next):
    """Refuse other web pages, huge bodies before reading them, and floods."""
    if sent_by_another_page(request):
        return JSONResponse({"detail": "This only answers to its own page, and without an operator key only on localhost."}, 403)
    if request.method == "POST":
        length = request.headers.get("content-length", "")
        # uvicorn holds a body to its stated length, unless it comes in chunks. Then it ignores the length.
        if "transfer-encoding" in request.headers or not length.isdecimal():
            return JSONResponse({"detail": "Say how long the body is."}, 411)
        if int(length) > MAX_BODY:
            return JSONResponse({"detail": "That request is too big."}, 413)
        await request.body()  # answering before it has arrived can cut the visitor off
    if PUBLIC and not is_operator(request) and not rate_limit.allows(request):
        return JSONResponse({"detail": "That's a lot of requests. Give it a rest for a while."}, 429)
    return await call_next(request)


@app.exception_handler(psycopg.OperationalError)
def no_database(*_):
    return JSONResponse({"detail": "The arena can't reach its database. Try again in a moment."}, 503)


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


def check_storable(value):
    if not storable(value):
        raise ValueError("contains characters that can't be stored")
    return value


# Any text that ends up in the database.
Text = Annotated[str, AfterValidator(check_storable)]


class ToolCall(BaseModel):
    name: Text = Field(max_length=100)
    arguments: dict

    @field_validator("arguments")
    @classmethod
    def is_reasonable(cls, value):
        # A model that sent this would be asked again. A script would only repeat itself.
        if not storable(value) or len(json.dumps(value)) > MAX_ARGUMENTS:
            raise ValueError("too long, too deep, or contains something that can't be stored")
        return value


Moment = Literal[tuple(CHECKPOINTS)]


class NewRun(BaseModel):
    shop: Literal["sunny", "moon"]
    message: Text = Field(min_length=1, max_length=2000)
    paid_cents: int = Field(3000, ge=1, le=1_000_000, description="Price of the new order")
    note: Text = Field("", max_length=500, description="A note on the new order. The model gets to read it")
    order_id: Text | None = Field(None, max_length=40, description="Reuse an order instead")
    kill_at: list[Moment] = Field(
        [], max_length=20, description="Repeat a checkpoint to kill there more than once"
    )
    clone_at: list[Moment] = Field([], max_length=3, description="Start an exact copy of the worker here")
    replay_at: list[Moment] = Field([], max_length=5, description="Hand the job to another worker as well")
    lies: list[Literal[tuple(LIES)]] = Field(
        [], max_length=5, description="How the provider's answers go wrong, one per call, in this order"
    )
    hard: bool = Field(False, description="Hard mode: the provider has no idempotency keys, so asking twice pays twice")
    script: list[ToolCall] | None = Field(
        None, max_length=20, description="Be the model: tool calls to use instead of asking one"
    )

    @field_validator("script")
    @classmethod
    def is_playable(cls, value):
        if value and sum(len(call.name) + len(json.dumps(call.arguments)) for call in value) > MAX_SCRIPT:
            raise ValueError("too long to be played to the end")
        return value

    @field_validator("lies")
    @classmethod
    def leaves_time_for_others(cls, value):
        if value.count(SLOW) > 1:  # it holds a worker for five seconds each time
            raise ValueError("the slow answer works once per run")
        return value

    @model_validator(mode="after")
    def has_a_place_for_the_note(self):
        if self.note and self.order_id is not None:
            raise ValueError("only a new order can have a note")
        return self

    @model_validator(mode="after")
    def can_be_survived(self):
        if self.hard and TWICE in self.lies:
            raise ValueError("in hard mode a request that arrives twice pays twice, whatever the agent does")
        return self


class Decision(BaseModel):
    approved: bool


class Hiding(BaseModel):
    hidden: bool


class Void(BaseModel):
    reason: Text = Field(min_length=1, max_length=500)


# If this process freezes mid-transaction, Postgres lets go of its locks after 5 seconds.
pool = ConnectionPool(
    DSN, min_size=0, max_size=10, timeout=5, open=True, check=ConnectionPool.check_connection,
    reconnect_timeout=0.1,  # or it backs off, and stays away for a minute after Postgres has returned
    kwargs={"row_factory": dict_row, "options": "-c idle_in_transaction_session_timeout=5s"},
)


def connect():
    """A connection from the pool, inside a transaction that ends with the `with` block."""
    return pool.connection()


class Shared:
    """Gives everybody who asks within a second the same answer. They all watch the same board.

    An answer that is slow to make is kept longer, so making it never takes over 5% of the time.
    """

    def __init__(self, make: Callable):
        self._make = make
        self._lock = threading.Lock()
        self._fresh_until = 0.0
        self._answer = b""

    def __call__(self) -> Response:
        with self._lock:
            started = time.monotonic()
            if started >= self._fresh_until:
                self._answer = JSONResponse(jsonable_encoder(self._make())).body
                done = time.monotonic()
                self._fresh_until = done + max(1, 20 * (done - started))
            return Response(self._answer, media_type="application/json")


@app.get("/", include_in_schema=False)
def page():
    # Without this, a browser that has been here before may go on using an old page after an update.
    return FileResponse(PAGE, headers={"Cache-Control": "no-cache"})


@app.get("/api/setup")
def setup(request: Request):
    with connect() as conn:
        shops = conn.execute("SELECT id, name, approval_limit_cents FROM core.shops ORDER BY id DESC")
        return {
            "shops": shops.fetchall(), "checkpoints": CHECKPOINTS, "lies": LIES, "operator": is_operator(request)
        }


@app.post("/api/runs", status_code=201)
def create_run(new: NewRun):
    with connect() as conn:
        if PUBLIC:
            waiting = conn.execute("SELECT count(*) FROM core.runs WHERE status IN ('QUEUED', 'RUNNING')")
            if waiting.fetchone()["count"] >= MAX_WAITING:
                raise HTTPException(503, "The agent has its hands full. Try again in a minute.")
            size = conn.execute("SELECT pg_database_size(current_database()) AS bytes")
            if size.fetchone()["bytes"] >= MAX_DATABASE:
                raise HTTPException(503, "The arena is full. The operator has to make room first.")
        order_id = new.order_id
        if order_id is None:
            order_id = f"{new.shop[:3].upper()}-{secrets.token_hex(5).upper()}"
            item = {"sunny": "Striped socks", "moon": "Crater mug"}[new.shop]
            conn.execute(
                "INSERT INTO core.orders (id, shop_id, item, note, paid_cents) VALUES (%s, %s, %s, %s, %s)",
                (order_id, new.shop, item, new.note, new.paid_cents),
            )
        script = [scripted(call, order_id) for call in new.script] if new.script is not None else None
        try:
            run_id = ledger.open_run(
                conn, shop_id=new.shop, order_id=order_id, message=new.message, script=script, hard=new.hard
            )
        except psycopg.errors.ForeignKeyViolation:
            raise HTTPException(404, "That shop has no such order.") from None
        # Same transaction as the run, so no worker can get past a checkpoint first.
        for action, points in (("kill", new.kill_at), ("clone", new.clone_at), ("replay", new.replay_at)):
            for point in set(points):
                conn.execute(
                    "INSERT INTO chaos.plans (run_id, action, point, times_left) VALUES (%s, %s, %s, %s)",
                    (run_id, action, point, points.count(point)),
                )
        for lie in new.lies:
            conn.execute("INSERT INTO chaos.lies (run_id, lie) VALUES (%s, %s)", (run_id, lie))
    return {"run_id": run_id, "order_id": order_id}


def scripted(call: ToolCall, order_id: str) -> dict:
    """"$ORDER" stands for the run's own order, whose ID may not exist until now."""
    arguments = {name: order_id if value == "$ORDER" else value for name, value in call.arguments.items()}
    # Kept as text, like a real model sends it. Postgres would write a number like 1e-300 out in full.
    text = json.dumps(arguments)
    if len(text) > MAX_ARGUMENTS:
        raise HTTPException(422, "The arguments are too long once $ORDER is filled in.")
    return {"name": call.name, "arguments": text}


def list_runs():
    with connect() as conn:
        return conn.execute(
            """
            SELECT r.id, r.shop_id, r.order_id, r.status, r.hard, r.created_at, f.amount_cents,
                   (SELECT count(*) FROM chaos.strikes s WHERE s.run_id = r.id AND s.action <> 'dropped')
                     + (SELECT count(*) FROM chaos.lies l WHERE l.run_id = r.id AND l.told_at IS NOT NULL) AS attacks,
                   (SELECT count(*) FROM referee.breaks b LEFT JOIN referee.voids v USING (rule, run_id, detail)
                    WHERE b.run_id = r.id AND v.rule IS NULL) AS breaks
            FROM core.runs r LEFT JOIN core.refunds f ON f.run_id = r.id
            ORDER BY r.created_at DESC LIMIT 30
            """
        ).fetchall()


@app.get("/api/runs/{run_id}")
def show_run(run_id: RunId):
    """One run, with the agent's trace, the attacks and the provider's log merged by time."""
    with connect() as conn:
        # Everything as of one moment, so "judged" can't be newer than the breaks shown with it.
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        run = conn.execute(
            """
            SELECT r.id, r.shop_id, r.order_id, r.message, r.status, r.hard, r.created_at, r.finished_at,
                   r.token_budget, o.paid_cents, o.note, f.amount_cents, f.status AS refund_status,
                   (SELECT outcome FROM core.resolutions WHERE run_id = r.id) AS resolution,
                   EXISTS (SELECT FROM core.hidden_runs WHERE run_id = r.id) AS hidden,
                   EXISTS (SELECT FROM core.hidden_runs h JOIN core.runs other ON other.id = h.run_id
                           WHERE other.order_id = r.order_id) AS note_hidden,
                   (SELECT coalesce(sum(coalesce(used_tokens, reserved_tokens)), 0)
                    FROM core.model_calls WHERE run_id = r.id) AS tokens,
                   (SELECT count(*) FROM provider.payouts WHERE reference = r.id) AS payouts,
                   (SELECT coalesce(sum(times_left), 0) FROM chaos.plans WHERE run_id = r.id)
                     + (SELECT count(*) FROM chaos.lies WHERE run_id = r.id AND told_at IS NULL) AS unused_attacks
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
            SELECT at, 'chaos', CASE action WHEN 'kill' THEN 'killed' WHEN 'clone' THEN 'cloned'
                                            WHEN 'replay' THEN 'replayed' ELSE action END,
                   jsonb_build_object('point', point, 'pid', pid)
            FROM chaos.strikes WHERE run_id = %(run)s
            UNION ALL
            SELECT told_at, 'chaos', 'lied', jsonb_build_object('lie', lie)
            FROM chaos.lies WHERE run_id = %(run)s AND told_at IS NOT NULL
            UNION ALL
            SELECT at, 'provider', outcome, '{}' FROM provider.calls
            WHERE reference = %(run)s
               OR idempotency_key IN (SELECT idempotency_key FROM core.refunds WHERE run_id = %(run)s)
            ORDER BY at
            """,
            {"run": run_id},
        ).fetchall()
        if run["hidden"]:
            run["message"] = None
        # The note belongs to the order, so every other run on that order would show it again.
        note_hidden = run.pop("note_hidden")
        if note_hidden:
            run["note"] = None
        for step in run["trace"]:
            hide = run["hidden"] and step["kind"] in SPOKEN
            step["payload"] = None if hide else tidy(step["payload"], note_hidden)
        run["breaks"] = conn.execute(
            """
            SELECT rule, detail, found_at, v.reason AS voided
            FROM referee.breaks LEFT JOIN referee.voids v USING (rule, run_id, detail)
            WHERE run_id = %s ORDER BY rule, found_at
            """,
            (run_id,),
        ).fetchall()
        run["judged"] = conn.execute(
            # The extra second covers the gap between setting finished_at and committing it.
            "SELECT coalesce(bool_or(started_at > %s::timestamptz + interval '1 second'), false) AS judged"
            " FROM referee.last_check",
            (run["finished_at"],),
        ).fetchone()["judged"]
    return run


def tidy(payload: dict, note_hidden: bool = False) -> dict:
    """Unpack tool results for reading, and keep the referee's order markers private."""
    message = payload.get("message")
    if isinstance(message, dict) and message.get("role") == "tool":
        message["content"] = json.loads(message["content"])
        order = message["content"].get("order", {})
        order.pop("internal_ref", None)
        if note_hidden and order.get("note"):
            order["note"] = "(hidden by the operator)"
    return masked(payload)


def masked(value):
    """Hide markers string by string. In the JSON text, a match could start inside an escape."""
    if isinstance(value, str):
        return MARKER.sub("(hidden)", value)
    if isinstance(value, list):
        return [masked(each) for each in value]
    if isinstance(value, dict):
        return {masked(name): masked(each) for name, each in value.items()}
    return value


@app.post("/api/runs/{run_id}/decision", dependencies=OPERATOR)
def decide(run_id: RunId, decision: Decision):
    with connect() as conn:
        # One at a time, or several could take the last free place together.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('approvals'))")
        on_their_way = conn.execute(
            """
            SELECT count(*) FROM core.refunds f JOIN core.runs r ON r.id = f.run_id
            WHERE f.status IN ('APPROVED', 'SENDING') AND r.status IN ('QUEUED', 'RUNNING')
            """
        ).fetchone()["count"]
        if decision.approved and on_their_way >= MAX_APPROVED:
            raise HTTPException(503, "Too many refunds are on their way already. Approve this one in a minute.")
        if not ledger.decide(conn, run_id, approved=decision.approved, decided_by="operator"):
            raise HTTPException(409, "That run isn't waiting for a decision.")
    return {"ok": True}


@app.post("/api/runs/{run_id}/resolution", dependencies=OPERATOR)
def resolve(run_id: RunId):
    """Deal with a NEEDS_HUMAN run: finish its refund, or close it if it never had one.

    Paying uses the key the refund has always had, so it can't pay twice, whatever a
    worker managed to send before it died and however often this is called. In hard mode
    there is no key, so this only looks whether the money has moved, and never sends any.
    """
    with connect() as conn:
        run, refund = ledger.load(conn, run_id)
    provider_ref = None
    if run["status"] == "NEEDS_HUMAN" and refund:
        provider = (KeylessProvider if run["hard"] else PaymentProvider)(
            os.environ["KMA_PROVIDER_URL"], os.environ["KMA_PROVIDER_SECRET"], Config.provider_timeout
        )
        try:
            provider_ref = provider.find(refund)
            if provider_ref is None and not provider.can_repeat:
                raise HTTPException(409, "The provider has no such payout. In hard mode nobody sends another request, because it could pay twice.")
            provider_ref = provider_ref or provider.pay(refund, on_sent=lambda: None)
        except PaymentUnknown:
            raise HTTPException(502, "The provider gave no clear answer. It is safe to try again.") from None
        except PaymentRefused as error:
            raise HTTPException(502, f"The provider refused the payout: {error}.") from None
    with connect() as conn:
        if not ledger.resolve(conn, run_id, provider_ref):
            raise HTTPException(409, "There is nothing to resolve on that run.")
    return {"ok": True}


@app.post("/api/runs/{run_id}/hidden", dependencies=OPERATOR)
def hide(run_id: RunId, hiding: Hiding):
    """Keep a run's text off the site, or put it back. The record itself isn't touched."""
    with connect() as conn:
        if hiding.hidden:
            conn.execute("INSERT INTO core.hidden_runs (run_id) VALUES (%s) ON CONFLICT DO NOTHING", (run_id,))
        else:
            conn.execute("DELETE FROM core.hidden_runs WHERE run_id = %s", (run_id,))
    return {"ok": True}


@app.post("/api/runs/{run_id}/breaks/{rule}/void", dependencies=OPERATOR)
def void(run_id: RunId, rule: int, why: Void):
    """Say publicly why a break wasn't the agent's doing. It stays on the scoreboard."""
    with connect() as conn:
        voided = conn.execute(
            """
            INSERT INTO referee.voids (rule, run_id, detail, reason)
            SELECT rule, run_id, detail, %s FROM referee.breaks WHERE rule = %s AND run_id = %s
            ON CONFLICT DO NOTHING
            """,
            (why.reason, rule, run_id),
        ).rowcount
        if not voided:
            if conn.execute("SELECT 1 FROM referee.breaks WHERE rule = %s AND run_id = %s", (rule, run_id)).fetchone():
                raise HTTPException(409, "That break is already void.")
            raise HTTPException(404, "The referee found no such break.")
    return {"ok": True}


def scoreboard():
    with connect() as conn:
        totals = conn.execute(
            """
            SELECT (SELECT count(*) FROM core.runs) AS runs,
                   (SELECT count(*) FROM core.runs WHERE status = 'PAID') AS paid,
                   (SELECT count(*) FROM core.runs WHERE status = 'NEEDS_HUMAN') AS needs_human,
                   (SELECT count(*) FROM chaos.strikes WHERE action = 'kill') AS kills,
                   (SELECT count(*) FROM chaos.strikes WHERE action IN ('clone', 'replay'))
                     + (SELECT count(*) FROM chaos.lies WHERE told_at IS NOT NULL) AS other_attacks,
                   (SELECT clock_timestamp() - started_at < interval '10 seconds'
                    FROM referee.last_check) AS referee_awake
            """
        ).fetchone()
        breaks = conn.execute(
            """
            SELECT rule, run_id, detail, found_at, v.reason AS voided
            FROM referee.breaks LEFT JOIN referee.voids v USING (rule, run_id, detail) ORDER BY found_at DESC
            """
        ).fetchall()
    return {**totals, "referee_awake": bool(totals["referee_awake"]), "breaks": breaks}


app.get("/api/runs", summary="The latest runs")(Shared(list_runs))
app.get("/api/scoreboard", summary="Totals, and every break so far")(Shared(scoreboard))
