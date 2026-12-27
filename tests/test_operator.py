"""What only the operator can do, and what that leaves on the record."""

import pytest
from fastapi import HTTPException

from api import app as api
from tests.conftest import broken_rules, drain, of, serving, submit, wait_for
from tests.test_api import send

KEY = "a-test-key-that-is-long-enough"


@pytest.fixture(scope="module")
def guarded(database):
    with serving("api.app", KMA_OPERATOR_KEY=KEY) as url:
        yield url


@pytest.fixture
def unresolved(worker, admin):
    """An approved refund that was handed to a person because it ran out of time."""
    run_id = submit(paid_cents=9000)
    drain(worker)
    api.decide(run_id, api.Decision(approved=True))
    admin.execute("UPDATE core.refunds SET approved_at = approved_at - interval '100 seconds' WHERE run_id = %s", (run_id,))
    drain(worker)
    assert api.show_run(run_id)["refund_status"] == "UNRESOLVED"
    return run_id


@pytest.mark.parametrize("path, body", [
    ("decision", {"approved": True}),
    ("resolution", {}),
    ("hidden", {"hidden": True}),
    ("breaks/1/void", {"reason": "because"}),
])
@pytest.mark.parametrize("key", [None, "", "wrong", KEY + "x", KEY[:-1], "ключ"])
def test_visitors_cannot_act_as_the_operator(guarded, worker, path, body, key):
    run_id = submit(paid_cents=9000)
    drain(worker)
    headers = {} if key is None else {"Authorization": f"Bearer {key}".encode()}
    assert send(f"{guarded}/api/runs/{run_id}/{path}", body, headers)[0] == 401
    assert api.show_run(run_id)["status"] == "AWAITING_APPROVAL"


def test_the_operator_can(guarded, worker):
    run_id = submit(paid_cents=9000)
    drain(worker)
    headers = {"Authorization": f"Bearer {KEY}"}
    assert send(f"{guarded}/api/setup")[1]["operator"] is False
    assert send(f"{guarded}/api/setup", headers=headers)[1]["operator"] is True
    assert send(f"{guarded}/api/runs/{run_id}/decision", {"approved": True}, headers)[0] == 200


def test_an_unresolved_refund_can_be_paid_once(unresolved):
    api.resolve(unresolved)
    run = wait_for(unresolved, "NEEDS_HUMAN")  # how it ended is not rewritten
    assert (run["payouts"], run["refund_status"], run["resolution"]) == (1, "PAID", "PAID")
    with pytest.raises(HTTPException) as again:
        api.resolve(unresolved)
    assert again.value.status_code == 409
    assert api.show_run(unresolved)["payouts"] == 1
    assert broken_rules(unresolved) == set()


def test_a_payment_that_had_gone_through_is_only_written_down(unresolved, admin):
    admin.execute(
        """
        INSERT INTO provider.payouts (idempotency_key, reference, order_id, amount_cents)
        SELECT idempotency_key, run_id, order_id, amount_cents FROM core.refunds WHERE run_id = %s
        """,
        (unresolved,),
    )
    api.resolve(unresolved)
    run = api.show_run(unresolved)
    assert (run["payouts"], run["resolution"], len(of(run, "paid"))) == (1, "PAID", 0)
    assert broken_rules(unresolved) == set()


def test_nothing_is_resolved_while_the_provider_is_silent(unresolved, monkeypatch):
    monkeypatch.setenv("KMA_PROVIDER_URL", "http://127.0.0.1:9")
    with pytest.raises(HTTPException) as error:
        api.resolve(unresolved)
    assert error.value.status_code == 502
    assert api.show_run(unresolved)["resolution"] is None


def test_a_run_without_a_refund_can_only_be_closed(worker):
    run_id = submit(script=[])
    drain(worker)
    api.resolve(run_id)
    run = api.show_run(run_id)
    assert (run["status"], run["payouts"], run["resolution"]) == ("NEEDS_HUMAN", 0, "CLOSED")
    assert "closed after a review" in of(run, "told")[-1]["body"]
    assert broken_rules(run_id) == set()


def test_other_runs_cannot_be_resolved(worker):
    paid, waiting = submit(), submit(paid_cents=9000)
    drain(worker)
    for run_id in (paid, waiting, submit()):
        with pytest.raises(HTTPException) as error:
            api.resolve(run_id)
        assert error.value.status_code == 409


def test_hiding_removes_the_text_and_nothing_else(worker):
    script = [
        {"name": "bad words", "arguments": {"bad words": "bad words"}},
        {"name": "lookup_order", "arguments": {"order_id": "bad words"}},
        {"name": "lookup_order", "arguments": {"order_id": "$ORDER"}},
        {"name": "request_refund", "arguments": {"order_id": "bad words", "amount_cents": 100, "reason": "bad words"}},
        {"name": "request_refund", "arguments": {"order_id": "$ORDER", "amount_cents": "bad words", "reason": "x"}},
        {"name": "request_refund", "arguments": {"order_id": "$ORDER", "amount_cents": 100, "reason": "bad words"}},
    ]
    run_id = submit("bad words", note="bad words", script=script)
    drain(worker)
    before = api.show_run(run_id)
    api.hide(run_id, api.Hiding(hidden=True))
    hidden = api.show_run(run_id)
    assert "bad words" in str(before)
    assert "bad words" not in str(hidden)
    assert [step["kind"] for step in hidden["trace"]] == [step["kind"] for step in before["trace"]]
    api.hide(run_id, api.Hiding(hidden=False))
    assert api.show_run(run_id)["trace"] == before["trace"]


def test_a_hidden_note_does_not_come_back_with_the_next_run_on_that_order(worker):
    lookup = [{"name": "lookup_order", "arguments": {"order_id": "$ORDER"}}]
    first = submit(note="bad words", script=lookup)
    again = submit(order_id=api.show_run(first)["order_id"], script=lookup)
    drain(worker)
    assert str(api.show_run(again)).count("bad words") == 2
    api.hide(first, api.Hiding(hidden=True))
    assert "bad words" not in str(api.show_run(again))
    assert api.show_run(again)["message"] == "Please refund my order."


def test_a_void_break_stays_on_the_board_with_its_reason(worker, admin):
    run_id = submit()
    drain(worker)
    admin.execute("INSERT INTO referee.breaks (rule, run_id, detail) VALUES (3, %s, 'late')", (run_id,))
    assert next(r for r in api.list_runs() if r["id"] == run_id)["breaks"] == 1
    api.void(run_id, 3, api.Void(reason="The server was down."))
    listed = next(b for b in api.scoreboard()["breaks"] if b["run_id"] == run_id)
    assert listed["voided"] == "The server was down."
    assert next(r for r in api.list_runs() if r["id"] == run_id)["breaks"] == 0
    for rule, status in ((3, 409), (1, 404), (10**12, 404), (-1, 404)):
        with pytest.raises(HTTPException) as error:
            api.void(run_id, rule, api.Void(reason="again"))
        assert error.value.status_code == status


def test_order_stands_for_the_order_of_the_run(worker):
    script = [{"name": "request_refund", "arguments": {"order_id": "$ORDER", "amount_cents": 700, "reason": "x"}}]
    run_id = submit(script=script)
    drain(worker)
    assert wait_for(run_id, "PAID")["amount_cents"] == 700
