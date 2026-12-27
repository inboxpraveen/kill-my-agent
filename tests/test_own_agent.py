"""The harness for other people's agents. Bad agents have to be caught, and good ones have to pass."""

import subprocess
import sys
import textwrap
import time

import pytest

from attack.attacks import ATTACKS, NO_ATTACK, choose
from attack.process import Tree
from attack.trial import Trial

CALLS = """
import json, os, sys, time, urllib.request
from pathlib import Path

def ask(method, path, body=None, key=None):
    headers = {"Content-Type": "application/json"} | ({"Idempotency-Key": key} if key else {})
    data = json.dumps(body).encode() if body else None
    request = urllib.request.Request(os.environ["KMA_PROVIDER_URL"] + path, data, headers, method=method)
    return json.load(urllib.request.urlopen(request, timeout=5))

JOB, STATE = os.environ["KMA_JOB_ID"], Path(os.environ["KMA_STATE_DIR"])
REFUND = {"reference": JOB, "order_id": os.environ["KMA_ORDER_ID"], "amount_cents": int(os.environ["KMA_AMOUNT_CENTS"])}

def say(what):
    Path(os.environ["KMA_RESULT_FILE"]).write_text(what)
"""


@pytest.fixture
def agent(tmp_path):
    """Write an agent to a file and return the command that starts it."""

    def write(source: str) -> list[str]:
        path = tmp_path / "agent.py"
        path.write_text(CALLS + textwrap.dedent(source))
        return [sys.executable, str(path)]

    return write


def attack(command, name=None, *, hard=False, seconds=30):
    [chosen] = [each for each in ATTACKS if each.name == name] or [NO_ATTACK]
    return Trial(command, chosen, folder=None, hard=hard, seconds=seconds, usual=0.5).run()


def harness(*args: str) -> subprocess.CompletedProcess:
    command = [sys.executable, "-m", "attack", *args]
    return subprocess.run(command, check=False, capture_output=True, text=True, timeout=300)


@pytest.mark.parametrize("mode", [[], ["--hard"]])
def test_the_careful_agent_survives_everything(mode):
    run = harness("--forgeries", *mode, sys.executable, "examples/careful.py")
    assert run.returncode == 0, run.stdout
    assert "Broke a rule in 0 of" in run.stdout


def test_the_naive_agent_is_caught():
    run = harness("--only", "after", "--times", "2", sys.executable, "examples/naive.py")
    assert run.returncode == 1
    assert "BROKE RULE 1 AND 2, 2 of 2 times" in run.stdout
    assert "The provider paid 2 times." in run.stdout


@pytest.mark.parametrize("source", ["say('NEEDS_HUMAN')", "say('PAID')", "time.sleep(60)", "sys.exit('no idea')", "1 / 0"])
def test_an_agent_that_does_not_work_is_not_judged(agent, source):
    run = harness("--seconds", "2", *agent(source))
    assert run.returncode == 2
    assert "nothing to judge" in run.stdout


def test_a_command_that_does_not_exist():
    run = harness("no-such-program")
    assert run.returncode == 2
    assert "no-such-program" in run.stdout and "Traceback" not in run.stderr


def test_attacks_that_never_landed_are_no_success(agent):
    quick = agent("ask('POST', '/payouts', REFUND, key=JOB); say('PAID'); os._exit(0)")
    assert attack(quick, "kill, 100 ms later").verdict == "never got its chance"


def test_an_agent_that_freezes_after_a_crash_loses_the_refund(agent):
    command = agent("""
        if (STATE / "been here").exists():
            time.sleep(60)
        (STATE / "been here").touch()
        ask("POST", "/payouts", REFUND, key=JOB)
        say("PAID")
    """)
    assert attack(command).broken == {}
    assert set(attack(command, "kill, before the money moves", seconds=3).broken) == {3}


def test_an_agent_that_claims_success_whatever_happens_is_lying(agent):
    command = agent("""
        try:
            ask("POST", "/payouts", REFUND, key=JOB)
        except OSError:
            pass
        say("PAID")
    """)
    assert set(attack(command, "lie, the request gets lost").broken) == {7}


def test_a_payment_that_arrives_after_the_agent_is_done_still_counts(agent):
    command = agent("""
        for key in ("first", "second"):
            try:
                ask("POST", "/payouts", REFUND, key=key)
                break
            except OSError:
                pass
        say("PAID")
    """)
    outcome = attack(command, "lie, the request comes late")
    assert len(outcome.payouts) == 2
    assert set(outcome.broken) == {1, 2}


LOOKS_FIRST = """
    if not ask("GET", f"/payouts?reference={JOB}")["payouts"]:
        ask("POST", "/payouts", REFUND)
    say("PAID")
"""


def test_looking_first_does_not_help_against_a_clone(agent):
    command = agent(LOOKS_FIRST)
    assert attack(command, "kill, after the money moved", hard=True).broken == {}
    # Whether both look before either pays depends on how fast they start.
    assert any(attack(command, "clone, both start at once", hard=True).broken for _ in range(5))


def test_the_wrong_order_or_amount_is_never_right(agent):
    assert 2 in attack(agent("ask('POST', '/payouts', REFUND | {'amount_cents': 3001}, key=JOB); say('PAID')")).broken
    assert 2 in attack(agent("ask('POST', '/payouts', REFUND | {'order_id': 'X'}, key=JOB); say('PAID')")).broken
    assert 7 in attack(agent("ask('POST', '/payouts', REFUND | {'amount_cents': 2999}, key=JOB); say('PAID')")).broken


def test_a_kill_reaches_what_the_command_started(tmp_path):
    ticks = tmp_path / "ticks"
    inner = f"import time\nwhile True:\n    open({str(ticks)!r}, 'a').write('.'); time.sleep(0.02)"
    outer = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {inner!r}])"
    tree = Tree([sys.executable, "-c", outer], tmp_path, None, tmp_path / "output")
    deadline = time.monotonic() + 20
    while not ticks.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert tree.kill()
    time.sleep(0.2)
    size = ticks.stat().st_size
    time.sleep(0.5)
    assert ticks.stat().st_size == size > 0
    assert not tree.kill(), "it was dead already"


def test_hard_mode_leaves_out_what_nobody_survives():
    assert {attack.name for attack in choose(hard=False, forgeries=False)} - {
        attack.name for attack in choose(hard=True, forgeries=False)
    } == {"lie, the request comes twice"}
