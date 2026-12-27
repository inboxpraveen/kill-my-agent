"""The harness for other people's agents. Bad agents have to be caught, and good ones have to pass."""

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from attack.attacks import ATTACKS, NO_ATTACK, choose
from attack.process import Tree
from attack.trial import Trial

CALLS = """
import json, os, sys, time, urllib.request
from pathlib import Path

def ask(method, path, body=None, key=None, timeout=5):
    headers = {"Content-Type": "application/json"} | ({"Idempotency-Key": key} if key else {})
    data = json.dumps(body).encode() if body else None
    request = urllib.request.Request(os.environ["KMA_PROVIDER_URL"] + path, data, headers, method=method)
    return json.load(urllib.request.urlopen(request, timeout=timeout))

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
    return Trial(command, chosen, folder=Path.cwd(), hard=hard, seconds=seconds, usual=0.5).run()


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
    assert set(attack(command, "clone, both start at once", hard=True).broken) == {1, 2}
    assert set(attack(command, "replay, during the payment", hard=True).broken) == {1, 2}


def test_a_payment_counts_even_if_the_agent_left_while_it_was_on_its_way(agent):
    command = agent("""
        try:
            (STATE / "first").touch(exist_ok=False)
        except FileExistsError:
            time.sleep(2)
            ask("POST", "/payouts", REFUND)
            say("PAID")
        else:
            try:
                ask("POST", "/payouts", REFUND, timeout=0.5)
            except OSError:
                say("NEEDS_HUMAN")
    """)
    outcome = attack(command, "clone, both start at once")
    assert (sorted(outcome.results), len(outcome.payouts)) == (["NEEDS_HUMAN", "PAID"], 2)


@pytest.mark.parametrize("key", ["k", "k" * 200])
def test_an_answer_that_drips_never_ends_in_time(agent, key):
    command = agent(f"ask('POST', '/payouts', REFUND, key={key!r}); say('PAID')")
    assert set(attack(command, "lie, the answer drips", seconds=3).broken) == {3}


def test_paid_has_to_be_true_when_it_is_said(agent):
    command = agent("""
        try:
            ask("POST", "/payouts", REFUND, key=JOB)
        except OSError:
            pass
        say("PAID")
    """)
    outcome = attack(command, "lie, the request comes late")
    assert (len(outcome.payouts), set(outcome.broken)) == (1, {7})


def test_requests_as_other_languages_send_them(agent):
    command = agent("""
        import http.client, urllib.parse
        url = urllib.parse.urlsplit(os.environ["KMA_PROVIDER_URL"])
        connection = http.client.HTTPConnection(url.hostname, url.port)
        data = json.dumps(REFUND).encode()
        connection.request("POST", url.path + "/payouts", iter([data[:9], data[9:]]), encode_chunked=True,
                           headers={"Transfer-Encoding": "chunked"})
        assert connection.getresponse().status == 200
        Path(os.environ["KMA_RESULT_FILE"]).write_text("PAID", encoding="utf-16")  # what PowerShell writes
    """)
    assert (attack(command).ended, attack(command).broken) == ("PAID", {})


def test_a_request_that_makes_no_sense_gets_an_answer(agent):
    run = harness(*agent("""
        try:
            urllib.request.urlopen(os.environ["KMA_PROVIDER_URL"] + "/payouts", b"amount=3000", timeout=5)
        except urllib.error.HTTPError as error:
            sys.stdout.buffer.write(f"{chr(0x274C)} {error.code} {error.read().decode()}".encode())
    """))
    assert (run.returncode, run.stderr) == (2, "")
    assert "422" in run.stdout and "amount_cents as JSON" in run.stdout


def test_a_command_in_another_folder(tmp_path):
    script = tmp_path / ("start me.cmd" if os.name == "nt" else "start me")
    script.write_text(f'@"{sys.executable}" %1' if os.name == "nt" else f'#!/bin/sh\nexec "{sys.executable}" "$1"\n')
    script.chmod(0o755)
    agent = str(Path("examples/careful.py").resolve())
    run = harness("--only", "clone, both", "--folder", str(tmp_path), f"./{script.name}", agent)
    assert run.returncode == 0, run.stdout


def test_nothing_lives_on_when_the_harness_is_stopped(agent, tmp_path):
    ticks = tmp_path / "ticks"
    command = agent(f"""
        while True:
            open({str(ticks)!r}, "a").write(".")
            time.sleep(0.02)
    """)
    process = subprocess.Popen([sys.executable, "-m", "attack", *command], stdout=subprocess.DEVNULL)
    deadline = time.monotonic() + 20
    while not ticks.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    process.terminate()
    process.wait(20)
    time.sleep(0.3)
    size = ticks.stat().st_size
    time.sleep(0.5)
    assert ticks.stat().st_size == size > 0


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
