"""The refund agent's worker.

It keeps nothing important in memory. Each step reads the run from Postgres, does one
thing and saves it, so a new worker can pick up wherever the last one died. Unexpected
errors aren't caught: the process crashes and the run is retried like after any kill.

It never waits for better times either. It puts the run back, and whoever is free takes
it up again when the wait is over.
"""

import json
import logging
import time
from collections.abc import Callable

import psycopg
from psycopg.rows import dict_row

from agent.checkpoints import DROPPED
from agent.config import Config
from agent.model import ModelError, choose_model
from agent.payments import KeylessProvider, PaymentProvider, PaymentRefused, PaymentUnknown
from agent.prompts import REMINDER, SYSTEM
from agent.tools import for_the_model, run_tool
from engine import budget, ledger
from engine.lease import Lease, LeaseLost, claim, put_back, take_redelivery

log = logging.getLogger("worker")

IDLE_SECONDS = 0.3
MODEL_FAILURES = 4  # in one run, before it goes to a person


class Worker:
    """`checkpoint(run_id, name, lease number)` is called at each moment in agent/checkpoints.py.

    It does nothing by default. The chaos supervisor passes one that may never return.
    """

    def __init__(self, config: Config, name: str, checkpoint: Callable[[str, str, int], None] = lambda *_: None):
        self.config = config
        self.name = name
        self.checkpoint = checkpoint
        provider = config.provider_url, config.provider_secret, config.provider_timeout
        self.providers = {False: PaymentProvider(*provider), True: KeylessProvider(*provider)}  # by hard mode
        self.conn = psycopg.connect(config.dsn, autocommit=True, row_factory=dict_row)

    def run_once(self) -> bool:
        """Work on one run until it finishes or pauses. Returns False if there was none."""
        lease = claim(self.conn, self.name, self.config.lease_seconds, self.config.refunds_only)
        if lease is None:
            return take_redelivery(self.conn, self.name)
        self._until_lost(lease, self._begin)
        return True

    def resume(self, run_id: str, epoch: int) -> None:
        """Carry on with a lease that this worker was given a copy of."""
        self._until_lost(Lease(self.conn, run_id, epoch, attempt=0, exhausted=False), self._carry_on)

    def _until_lost(self, lease: Lease, work: Callable[[Lease], None]) -> None:
        try:
            work(lease)
        except LeaseLost as error:
            log.warning("Dropped a run: %s", error)
            self._reach(lease, DROPPED)

    def _reach(self, lease: Lease, point: str) -> None:
        self.checkpoint(lease.run_id, point, lease.epoch)

    def _hold(self, lease: Lease, slow_call: float = 0):
        """Open a transaction, keeping the lease long enough for a call that follows it."""
        return lease.txn(self.config.lease_seconds + slow_call)

    def _begin(self, lease: Lease) -> None:
        with self._hold(lease) as conn:
            ledger.event(conn, lease.run_id, "claimed", worker=self.name, attempt=lease.attempt)
            if lease.exhausted:
                ledger.escalate(conn, lease.run_id, "Too many crashes, or too little time left.")
                return
        self._reach(lease, "claimed")
        self._work(lease)

    def _carry_on(self, lease: Lease) -> None:
        with self._hold(lease) as conn:
            ledger.event(conn, lease.run_id, "carried_on", worker=self.name)
        self._work(lease)

    def _work(self, lease: Lease) -> None:
        finished = False
        while not finished:
            with self._hold(lease) as conn:
                run, refund = ledger.load(conn, lease.run_id)
            # Once a refund is recorded the model has no further say.
            finished = self._pay(lease, refund, self.providers[run["hard"]]) if refund else self._think(lease, run)

    # Deciding -----------------------------------------------------------------

    def _think(self, lease: Lease, run: dict) -> bool:
        """Run the next tool call, or ask the model for one. Returns True when this worker's turn is over."""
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
        self._reach(lease, "before_model")
        try:
            reply = model.reply(messages)
        except ModelError as error:
            with self._hold(lease) as conn:
                if error.used_tokens is not None:  # otherwise the whole reservation stays charged
                    budget.settle(conn, call_id, error.used_tokens)
                ledger.event(conn, run["id"], "model_failed", error=str(error))
                if failures + 1 >= MODEL_FAILURES:
                    ledger.escalate(conn, run["id"], "The model kept failing.")
                else:
                    put_back(conn, 2**failures)
            return True
        self._reach(lease, "after_model")
        with self._hold(lease) as conn:
            if reply.used_tokens is not None:
                budget.settle(conn, call_id, reply.used_tokens)
            ledger.event(conn, run["id"], "model_replied", message=reply.message)
        return False

    def _use_tool(self, lease: Lease, run: dict, call: dict) -> bool:
        name, arguments = call["function"]["name"], call["function"]["arguments"]
        if name == "request_refund":
            self._reach(lease, "before_intent")
        with self._hold(lease) as conn:
            result = run_tool(conn, run, name, arguments)
            # Not escaped to ASCII, which would make a note in another script cost the model several times more.
            content = json.dumps(result, ensure_ascii=False)
            message = {"role": "tool", "tool_call_id": call["id"], "content": content}
            ledger.event(conn, run["id"], "tool_result", tool=name, message=message)
            # Declined and waiting-for-approval both end this worker's turn.
            return ledger.load(conn, run["id"])[0]["status"] != "RUNNING"

    # Paying ---------------------------------------------------------------------

    def _pay(self, lease: Lease, refund: dict, provider: PaymentProvider) -> bool:
        """Try once to get an approved refund paid. Always returns True, because that ends the turn.

        Losing the lease doesn't stop a request that is already on its way. What stops a second
        payment is the idempotency key, which never changes for a run. Without keys it is that a
        refund becomes SENDING once, and only the worker that did it ever sends the request.
        """
        run_id = refund["run_id"]
        maybe_sent = refund["status"] == "SENDING"  # an earlier try got this far
        if not maybe_sent:
            with self._hold(lease) as conn:
                ledger.mark_sending(conn, run_id)
        try:
            provider_ref = self._look_up(lease, refund, provider) if maybe_sent else None
            if provider_ref is None:
                # "Not found" may only mean "not yet".
                if maybe_sent and not provider.can_repeat:
                    raise PaymentUnknown("It isn't there yet, and asking again could pay twice")
                provider_ref = self._send(lease, refund, provider)
        except PaymentUnknown as error:
            with self._hold(lease) as conn:
                failed = ledger.failed_tries(conn, run_id)
                ledger.event(conn, run_id, "payment_unknown", error=str(error))
                if failed + 1 >= self.config.payment_tries:
                    ledger.escalate(conn, run_id, "The provider didn't say in time whether the money moved.")
                else:
                    put_back(conn, 0.4 * 2**failed)
            return True
        except PaymentRefused as error:
            with self._hold(lease) as conn:
                ledger.escalate(conn, run_id, f"The provider refused the payout: {error}.")
            return True
        self._reach(lease, "after_payment")
        with self._hold(lease) as conn:
            ledger.mark_paid(conn, refund, provider_ref)
        self._reach(lease, "after_save")
        return True

    def _look_up(self, lease: Lease, refund: dict, provider: PaymentProvider) -> str | None:
        with self._hold(lease, self.config.provider_timeout) as conn:
            ledger.event(conn, refund["run_id"], "payment_lookup")
        return provider.find(refund)

    def _send(self, lease: Lease, refund: dict, provider: PaymentProvider) -> str:
        with self._hold(lease, self.config.provider_timeout) as conn:
            ledger.event(conn, refund["run_id"], "payment_request")
        self._reach(lease, "before_payment")
        return provider.pay(refund, lambda: self._reach(lease, "during_payment"))


def run_forever(worker: Worker, before_claim: Callable[[], None] = lambda: None) -> None:
    while True:
        before_claim()
        if not worker.run_once():
            time.sleep(IDLE_SECONDS)
