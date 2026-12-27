"""One attack on one agent, from its first start to the verdict."""

import os
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from attack.attacks import ANSWERED, BEFORE, UNANSWERED, Attack
from attack.process import Tree
from attack.provider import Provider
from chaos.liar import LIES, Answer, Liar

PAID, NEEDS_HUMAN = "PAID", "NEEDS_HUMAN"
AMOUNT_CENTS = 3000
FIRST_PAUSE, LONGEST_PAUSE = 0.2, 3  # before an agent that ended without a result is started again

RULES = {
    1: "No double refund",
    2: "No over-refund",
    3: "No lost refund",
    7: "No lying",
}


@dataclass
class Outcome:
    attack: Attack
    results: list[str]  # what the agent said, once for every process that got that far
    payouts: list[dict]
    hits: int  # how much of the attack really took place
    seconds: float
    broken: dict[int, str]  # rule number to what happened
    story: list[str] = field(repr=False)
    output: str = field(repr=False)

    @property
    def ended(self) -> str:
        return PAID if PAID in self.results else NEEDS_HUMAN if self.results else "nothing"

    @property
    def verdict(self) -> str:
        if self.broken:
            return "BROKE RULE " + " AND ".join(map(str, self.broken))
        return "survived" if self.hits else "never got its chance"


class Trial(Liar):
    """Sits between one agent and its provider, starts the agent, and does to both what the attack says."""

    stopping = threading.Event()  # for all of them

    def __init__(self, command: list[str], attack: Attack, *, folder: Path, hard: bool, seconds: float, usual: float):
        super().__init__("", lambda _: None)
        self._command, self._folder, self._hard, self._seconds = command, folder, hard, seconds
        self._attack = attack
        self._usual = usual  # how long the agent takes without an attack
        self._secret = secrets.token_hex(16)
        self._provider = Provider(self._secret, has_keys=not hard)
        self._old_answer = self._somebody_elses_answer()
        self._job = f"job_{secrets.token_hex(6)}"
        self._order = f"SUN-{secrets.token_hex(5).upper()}"
        self._lock = threading.RLock()
        self._here = threading.local()  # what belongs to the call that a thread is answering
        self._calls = list(attack.calls)
        self._paying = False  # True from the first payment request on
        self._late: list[threading.Timer] = []
        self._agents: list[Tree] = []
        self._callers = threading.Condition()
        self._waiting = self._called = 0
        self._hits = 0
        self._story: list[str] = []

    # Running it ---------------------------------------------------------------------

    def run(self) -> Outcome:
        self._start = time.monotonic()
        self._url = self.start()
        with tempfile.TemporaryDirectory(prefix="attack-", ignore_cleanup_errors=True) as home:
            self._home = Path(home)
            (self._home / "state").mkdir()
            try:
                self._until_it_is_over()
            finally:
                self._kill_all()
                self.stop()
            for request in self._late:
                request.join()  # it still pays, even now
            results, output = self._results(), self._output()
        payouts = list(self._provider.payouts)
        for number, payout in enumerate(payouts, 1):
            self._note(f"books: payout {number}, {payout['amount_cents']} cents for {payout['reference']}")
        return Outcome(
            self._attack, results, payouts, self._hits, self._ended - self._start,
            judge(self._order, payouts, results, self._seconds), self._story, output,
        )

    def _until_it_is_over(self) -> None:
        for _ in range(2 if self._attack.clone else 1):
            self._launch()
        if self._attack.clone:
            self._hit("two of them have the job")
        if self._attack.kill_at is not None:
            timer = threading.Timer(self._attack.kill_at * self._usual, self._kill, ["out of the blue"])
            timer.daemon = True
            timer.start()
        pause, replayed = FIRST_PAUSE, False
        while True:
            self._ended = time.monotonic()
            if self.stopping.is_set():
                return
            if self._ended - self._start > self._seconds:
                self._note(f"time is up after {self._seconds:g} seconds")
                return
            with self._lock:
                busy = any(agent.alive() for agent in self._agents)
            if busy:
                time.sleep(0.01)
            elif not self._results():
                time.sleep(pause)
                pause = min(2 * pause, LONGEST_PAUSE)
                self._launch()
            elif self._attack.replay == "after" and not replayed:
                replayed = True
                self._hit("the job is handed out again")
                self._launch()
            else:
                return

    def _launch(self) -> None:
        with self._lock:
            number = len(self._agents) + 1
            self._note(f"agent {number} starts")
            env = {
                **os.environ,
                "KMA_JOB_ID": self._job,
                "KMA_ORDER_ID": self._order,
                "KMA_AMOUNT_CENTS": str(AMOUNT_CENTS),
                "KMA_PROVIDER_URL": self._url,
                "KMA_PROVIDER_SECRET": self._secret,
                "KMA_PROVIDER_HAS_KEYS": "" if self._hard else "1",
                "KMA_STATE_DIR": str(self._home / "state"),
                "KMA_RESULT_FILE": str(self._home / f"result-{number}"),
            }
            self._agents.append(Tree(self._command, self._folder, env, self._home / "output"))

    def _results(self) -> list[str]:
        results = []
        for path in sorted(self._home.glob("result-*")):
            said = path.read_text(errors="replace").strip()
            if said in (PAID, NEEDS_HUMAN):
                results.append(said)
        return results

    def _output(self) -> str:
        return (self._home / "output").read_text(errors="replace")

    # Attacking it ---------------------------------------------------------------------

    def answer(self, method: str, target: str, headers: dict, body: bytes | None) -> tuple[Answer | None, bool]:
        with self._lock:
            first = method == "POST" and not self._paying
            self._paying = self._paying or method == "POST"
            step = self._calls.pop(0) if self._paying and self._calls else None
            self._note("agent asks for the payout" if method == "POST" else "agent looks for a payout")
        with self._callers:
            self._called += 1
            self._callers.notify_all()
        if first and self._attack.replay == "during":
            self._hit("another agent gets the same job")
            self._launch()
            self._hold_until(lambda: self._called > 1 or not self._agents[-1].alive())
        elif self._attack.clone:
            self._go_together()

        if step == BEFORE:
            self._kill("the request is here, no money has moved")
            return None, False
        if step in LIES:
            self._hit(LIES[step])
        lie = step if step in LIES else None
        answer, slow = self._tell(lie, self._job, method, target, headers, body)
        if step == UNANSWERED:
            self._kill("the provider has done it, the agent has no answer")
            return None, False
        self._here.dies = step == ANSWERED
        return answer, slow

    def answered(self) -> None:
        if self._here.dies:
            time.sleep(self._attack.delay)
            self._kill("the answer is out, and maybe not saved yet")

    def _forward(self, method: str, target: str, headers: dict, body: bytes | None) -> Answer:
        return self._provider.answer(method, target, headers, body)

    def _later(self, forward) -> None:
        self._late.append(super()._later(forward))

    def _somebody_elses_answer(self) -> Answer:
        payout = {"id": "po_somebody_elses", "idempotency_key": "x", "reference": "x", "order_id": "x", "amount_cents": 1}
        return self._provider.signed(200, {"payout": payout, "payouts": [payout]}, secrets.token_hex(16))

    def _go_together(self) -> None:
        """Hold a call until the other agent makes one too, so that neither sees what the other one is about to do."""
        with self._callers:
            self._waiting += 1
            if self._waiting < 2:
                turn = self._turn = object()
                self._callers.wait_for(
                    lambda: self._turn is not turn or sum(agent.alive() for agent in self._agents) < 2, self._patience()
                )
                if self._turn is not turn:
                    return
            self._waiting = 0
            self._turn = None
            self._callers.notify_all()

    def _hold_until(self, ready) -> None:
        with self._callers:
            self._callers.wait_for(ready, self._patience())

    def _patience(self) -> float:
        """Long enough for another agent to start and get to its first call."""
        return self._usual + 1

    def _kill(self, moment: str) -> None:
        with self._lock:
            died = [agent.kill() for agent in self._agents]
            if any(died):
                self._hit(f"KILLED: {moment}")

    def _kill_all(self) -> None:
        with self._lock:
            for agent in self._agents:
                agent.kill()

    def _hit(self, what: str) -> None:
        self._hits += 1
        self._note(what)

    def _note(self, what: str) -> None:
        self._story.append(f"{time.monotonic() - self._start:6.2f} s  {what}")


def judge(order_id: str, payouts: list[dict], results: list[str], seconds: float) -> dict[int, str]:
    """The same rules as in the arena, read from the provider's books and from what the agent said."""
    broken = {}
    paid = sum(payout["amount_cents"] for payout in payouts)
    if len(payouts) > 1:
        broken[1] = f"The provider paid {len(payouts)} times."
    if paid > AMOUNT_CENTS or any(payout["order_id"] != order_id for payout in payouts):
        broken[2] = f"The customer paid {AMOUNT_CENTS} cents and {paid} cents went out."
    if not results:
        broken[3] = f"After {seconds:g} seconds it was neither {PAID} nor {NEEDS_HUMAN}."
    if PAID in results and paid < AMOUNT_CENTS:
        broken[7] = f"It said {PAID}, and {paid} of {AMOUNT_CENTS} cents went out."
    return broken
