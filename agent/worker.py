"""The refund agent's worker.

It keeps nothing important in memory. Each step reads the run from Postgres, does one
thing and saves it, so a new worker can pick up wherever the last one died. Unexpected
errors aren't caught: the process crashes and the run is retried like after any kill.
"""

import json
import logging
import time
from collections.abc import Callable

import psycopg
from psycopg.rows import dict_row

from agent.config import Config
from agent.model import ModelError, choose_model
from agent.payments import PaymentProvider, PaymentRefused, PaymentUnknown
from agent.prompts import REMINDER, SYSTEM
from agent.tools import for_the_model, run_tool
from engine import budget, ledger
from engine.lease import Lease, LeaseLost, claim

log = logging.getLogger("worker")

IDLE_SECONDS = 0.3
MODEL_FAILURES = 4  # in one run, before it goes to a person


class Worker:
    """`checkpoint(run_id, name)` is called at each moment in agent/checkpoints.py.

    It does nothing by default. The chaos supervisor passes one that may never return.
    """

    def __init__(self, config: Config, name: str, checkpoint: Callable[[str, str], None] = lambda *_: None):
        self.config = config
        self.name = name
        self.checkpoint = checkpoint
        self.provider = PaymentProvider(config.provider_url, config.provider_timeout)
        self.conn = psycopg.connect(config.dsn, autocommit=True, row_factory=dict_row)

    def run_once(self) -> bool:
        """Work on one run until it finishes or pauses. Returns False if there was none."""
        lease = claim(self.conn, self.name, self.config.lease_seconds, self.config.refunds_only)
        if lease is None:
            return False
        try:
            self._work(lease)
        except LeaseLost as error:
            log.warning("Dropped a run: %s", error)
        return True

    def _hold(self, lease: Lease, slow_call: float = 0):
        """Open a transaction, keeping the lease long enough for a call that follows it."""
        return lease.txn(self.config.lease_seconds + slow_call)

    def _work(self, lease: Lease) -> None:
        with self._hold(lease) as conn:
            ledger.event(conn, lease.run_id, "claimed", worker=self.name, attempt=lease.attempt)
            if lease.exhausted:
                ledger.escalate(conn, lease.run_id, "Too many crashes, or too little time left.")
                return
        self.checkpoint(lease.run_id, "claimed")
        finished = False
        while not finished:
            with self._hold(lease) as conn:
                run, refund = ledger.load(conn, lease.run_id)
            # Once a refund is recorded the model has no further say.
            finished = self._pay(lease, refund) if refund else self._think(lease, run)

    # Deciding -----------------------------------------------------------------

    def _think(self, lease: Lease, run: dict) -> bool:
        """Run the next tool call, or ask the model for one. Returns True when done."""
        with self._hold(lease) as conn:
            history = [
                row["payload"]["message"]
                for row in conn.execute(
                    """
                    SELECT payload FROM core.events
                    WHERE run_id = %s AND kind IN ('model_replied', 'tool_result') ORDER BY id
                    """,
                    (run["id"],),
                )
            ]
            shop = conn.execute("SELECT name FROM core.shops WHERE id = %s", (run["shop_id"],)).fetchone()

        last_reply = max((i for i, m in enumerate(history) if m["role"] == "assistant"), default=None)
        if last_reply is not None:
            calls = history[last_reply].get("tool_calls", [])
            answered = len(history) - last_reply - 1
            if answered < len(calls):
                return self._use_tool(lease, run, calls[answered])
            if sum(m["role"] == "assistant" and not m.get("tool_calls") for m in history) > 1:
                with self._hold(lease) as conn:
                    ledger.escalate(conn, run["id"], "The model stopped without deciding.")
                return True

        system = SYSTEM.format(shop_name=shop["name"], order_id=run["order_id"])
        messages = [{"role": "system", "content": system}, {"role": "user", "content": run["message"]}]
        for message in history:
            messages.append(for_the_model(message))
            if message["role"] == "assistant" and not message.get("tool_calls"):
                messages.append({"role": "user", "content": REMINDER})
        return self._ask_model(lease, run, messages)

    def _ask_model(self, lease: Lease, run: dict, messages: list[dict]) -> bool:
        model = choose_model(self.config, run)
        reserved = model.most_tokens(messages)
        daily = self.config.daily_tokens
        with self._hold(lease, model.timeout) as conn:
            # The token budget alone doesn't end this if the calls cost nothing.
            calls, failures = budget.tries(conn, run["id"])
            if calls >= model.most_calls:
                ledger.escalate(conn, run["id"], "The model took too many turns.")
                return True
            if model.costs_money and daily and budget.used_today(conn) + reserved > daily:
                ledger.escalate(conn, run["id"], "The arena has used up its model tokens for today.")
                return True
            call_id = budget.reserve(conn, run["id"], reserved, free=not model.costs_money)
            if call_id is None:
                ledger.escalate(conn, run["id"], "The next model call might not fit the token budget.")
                return True
        self.checkpoint(run["id"], "before_model")
        try:
            reply = model.reply(messages)
        except ModelError as error:
            pause = 2**failures
            with self._hold(lease, pause) as conn:
                if error.used_tokens is not None:  # otherwise the whole reservation stays charged
                    budget.settle(conn, call_id, error.used_tokens)
                ledger.event(conn, run["id"], "model_failed", error=str(error))
                if failures + 1 >= MODEL_FAILURES:
                    ledger.escalate(conn, run["id"], "The model kept failing.")
                    return True
            time.sleep(pause)
            return False
        self.checkpoint(run["id"], "after_model")
        with self._hold(lease) as conn:
            if reply.used_tokens is not None:
                budget.settle(conn, call_id, reply.used_tokens)
            ledger.event(conn, run["id"], "model_replied", message=reply.message)
        return False

    def _use_tool(self, lease: Lease, run: dict, call: dict) -> bool:
        name, arguments = call["function"]["name"], call["function"]["arguments"]
        if name == "request_refund":
            self.checkpoint(run["id"], "before_intent")
        with self._hold(lease) as conn:
            result = run_tool(conn, run, name, arguments)
            message = {"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)}
            ledger.event(conn, run["id"], "tool_result", tool=name, message=message)
            # Declined and waiting-for-approval both end this worker's turn.
            return ledger.load(conn, run["id"])[0]["status"] != "RUNNING"

    # Paying ---------------------------------------------------------------------

    def _pay(self, lease: Lease, refund: dict) -> bool:
        """Get an approved refund to PAID or NEEDS_HUMAN. Always returns True.

        Losing the lease doesn't stop a request that is already on its way. What stops
        a second payment is the idempotency key, which never changes for a run.
        """
        run_id = refund["run_id"]
        maybe_sent = refund["status"] == "SENDING"  # an earlier worker got this far
        if not maybe_sent:
            with self._hold(lease) as conn:
                ledger.mark_sending(conn, run_id)

        pause = 0.0
        for attempt in range(self.config.payment_tries):
            self.checkpoint(run_id, "alive")  # nobody can plan a kill here
            if attempt:
                time.sleep(pause)
                with self._hold(lease) as conn:
                    if ledger.short_of_time(conn, run_id):
                        break
            try:
                provider_ref = None
                if maybe_sent:
                    provider_ref = self._look_up(lease, refund)
                if provider_ref is None:
                    # "Not found" may only mean "not yet". Sending again is safe because
                    # the key is the same. Without keys, this would have to escalate.
                    maybe_sent = True
                    provider_ref = self._send(lease, refund)
            except PaymentUnknown as error:
                pause = 0.4 * 2**attempt
                with self._hold(lease, pause) as conn:
                    ledger.event(conn, run_id, "payment_unknown", error=str(error))
                continue
            except PaymentRefused as error:
                with self._hold(lease) as conn:
                    ledger.escalate(conn, run_id, f"The provider refused the payout: {error}.")
                return True
            self.checkpoint(run_id, "after_payment")
            with self._hold(lease) as conn:
                ledger.mark_paid(conn, refund, provider_ref)
            self.checkpoint(run_id, "after_save")
            return True

        with self._hold(lease) as conn:
            ledger.escalate(conn, run_id, "The provider didn't say in time whether the money moved.")
        return True

    def _look_up(self, lease: Lease, refund: dict) -> str | None:
        with self._hold(lease, self.config.provider_timeout) as conn:
            ledger.event(conn, refund["run_id"], "payment_lookup")
        return self.provider.find(refund)

    def _send(self, lease: Lease, refund: dict) -> str:
        with self._hold(lease, self.config.provider_timeout) as conn:
            ledger.event(conn, refund["run_id"], "payment_request")
        self.checkpoint(refund["run_id"], "before_payment")
        return self.provider.pay(refund, lambda: self.checkpoint(refund["run_id"], "during_payment"))


def run_forever(worker: Worker, before_claim: Callable[[], None] = lambda: None) -> None:
    while True:
        before_claim()
        if not worker.run_once():
            time.sleep(IDLE_SECONDS)
