"""Every attack again, on a payment provider without idempotency keys. Real workers, real supervisor."""

import pytest

from agent.checkpoints import CHECKPOINTS
from api import app as api
from chaos.liar import LIES, TWICE
from tests.conftest import broken_rules, of, running_supervisor, submit, wait_for

PAYING = ["before_payment", "during_payment", "after_payment"]
SURVIVABLE = [lie for lie in LIES if lie != TWICE]
NEVER_SENT = {"lost_request", "forged_receipt"}


@pytest.fixture(scope="module", autouse=True)
def supervisor(provider):
    with running_supervisor():
        yield


def attacked(status: str | None = None, **attacks) -> dict:
    """The run after an attack. Whatever happened, it paid at most once and broke no rule."""
    run_id = submit(hard=True, **attacks)
    run = wait_for(run_id, *([status] if status else ["PAID", "NEEDS_HUMAN"]), seconds=60)
    assert run["payouts"] == 1 if run["status"] == "PAID" else run["payouts"] <= 1
    assert len(of(run, "payment_request")) <= 1, "it asked twice"
    assert broken_rules(run_id) == set()
    return run


@pytest.mark.parametrize("point", CHECKPOINTS)
def test_one_kill_anywhere(point):
    run = attacked("NEEDS_HUMAN" if point == "before_payment" else "PAID", kill_at=[point])
    # Nobody can know that the first worker never got to send it. Saying so is the right answer.
    assert run["payouts"] == (0 if point == "before_payment" else 1)


@pytest.mark.parametrize("first", PAYING)
@pytest.mark.parametrize("second", PAYING)
def test_the_recovery_can_be_killed_too(first, second):
    attacked(kill_at=[first, second])


@pytest.mark.parametrize("point", CHECKPOINTS)
def test_clones_and_replays(point):
    attacked("PAID", clone_at=[point])
    attacked("PAID", replay_at=[point])


@pytest.mark.parametrize("lie", SURVIVABLE)
def test_no_lie_makes_it_ask_twice(lie):
    run = attacked("NEEDS_HUMAN" if lie in NEVER_SENT else "PAID", lies=[lie])
    assert run["payouts"] == (0 if lie in NEVER_SENT else 1)


@pytest.mark.parametrize("lie", SURVIVABLE)
def test_a_lie_after_a_kill(lie):
    attacked(kill_at=["during_payment"], lies=["lost_answer", lie])


def test_everything_at_once():
    for lies in (["late_request", "denial", "forged_receipt"], ["lost_answer", "old_answer", "refusal", "denial"]):
        attacked(
            kill_at=["after_model", "during_payment"], clone_at=["before_intent", *PAYING[:2]],
            replay_at=["claimed", "before_payment", "after_save"], lies=lies,
        )


def test_a_request_that_arrives_twice_is_not_offered():
    with pytest.raises(ValueError, match="pays twice"):
        submit(hard=True, lies=[TWICE])


def test_large_refunds_wait_for_a_person_here_too():
    run_id = submit(hard=True, paid_cents=9000, kill_at=["during_payment"])
    wait_for(run_id, "AWAITING_APPROVAL")
    api.decide(run_id, api.Decision(approved=True))
    assert wait_for(run_id, "PAID", kills=1)["payouts"] == 1
    assert broken_rules(run_id) == set()
