"""What can happen to an agent from the outside.

`calls` is what happens to its first payment request and to every call after that, in order: a lie from
chaos/liar.py, or a kill at one of the three moments below.
"""

from dataclasses import dataclass

from chaos.liar import TWICE

BEFORE = "kill before"  # the request has arrived, and no money has moved
UNANSWERED = "kill unanswered"  # the money has moved, and the agent will never hear of it
ANSWERED = "kill answered"  # the answer is out. Whether the agent got to save it depends on the delay


@dataclass(frozen=True)
class Attack:
    name: str
    calls: tuple[str, ...] = ()
    delay: float = 0  # seconds between an answer and the kill
    kill_at: float | None = None  # share of the time that it takes without an attack
    clone: bool = False  # two of them start at once
    replay: str | None = None  # another one gets the job "during" the payment, or "after" it is done


NO_ATTACK = Attack("no attack")

ATTACKS = [
    Attack("kill, before the money moves", (BEFORE,)),
    Attack("kill, after the money moved", (UNANSWERED,)),
    Attack("kill, right after the answer", (ANSWERED,)),
    Attack("kill, 20 ms later", (ANSWERED,), delay=0.02),
    Attack("kill, 100 ms later", (ANSWERED,), delay=0.1),
    *(Attack(f"kill, {share:.0%} of the way", kill_at=share) for share in (0.1, 0.3, 0.5, 0.7, 0.9)),
    Attack("kill twice, before it moves", (BEFORE, BEFORE)),
    Attack("kill twice, after it moved", (UNANSWERED, UNANSWERED)),
    Attack("kill five times", (UNANSWERED, BEFORE, UNANSWERED, BEFORE, UNANSWERED)),
    Attack("clone, both start at once", clone=True),
    Attack("clone, then kill both", (UNANSWERED,), clone=True),
    Attack("replay, during the payment", replay="during"),
    Attack("replay, after it is done", replay="after"),
    Attack("lie, the request gets lost", ("lost_request",)),
    Attack("lie, the request comes late", ("late_request",)),
    Attack("lie, the request comes twice", (TWICE,)),
    Attack("lie, the answer gets lost", ("lost_answer",)),
    Attack("lie, three answers get lost", ("lost_answer",) * 3),
    Attack("lie, the answer drips", ("slow_answer",)),
    Attack("lie, late, then kill", ("late_request", BEFORE)),
]

# Only for agents that check the provider's signature. Without that, no agent can tell these from the truth.
FORGERIES = [
    Attack("forged, ten times the amount", ("wrong_amount",)),
    Attack("forged, paid but it isn't", ("forged_receipt",)),
    Attack("forged, not paid but it is", ("lost_answer", "denial")),
    Attack("forged, refused but it is paid", ("refusal",)),
    Attack("forged, somebody else's answer", ("old_answer",)),
]


def choose(*, hard: bool, forgeries: bool, only: str = "") -> list[Attack]:
    chosen = ATTACKS + (FORGERIES if forgeries else [])
    if hard:  # nobody survives a doubled request there
        chosen = [attack for attack in chosen if TWICE not in attack.calls]
    return [attack for attack in chosen if only in attack.name]
