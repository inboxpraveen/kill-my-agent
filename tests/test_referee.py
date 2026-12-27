"""A clean scoreboard means nothing unless the referee can see a break. Commit one of each."""

import ast
import json
import secrets
from pathlib import Path

import psycopg
import pytest

from agent import http
from chaos.supervisor import WorkerProcess
from referee import main as referee
from tests.conftest import broken_rules, drain, dsn, of, submit, wait_for


@pytest.fixture
def paid(worker):
    """A finished, honest run: $30 for a $30 order."""
    run_id = submit()
    drain(worker)
    run = wait_for(run_id, "PAID")
    assert broken_rules(run_id) == set()
    return run


def pay_out(admin, run, amount_cents, order_id=None):
    admin.execute(
        "INSERT INTO provider.payouts (idempotency_key, reference, order_id, amount_cents) VALUES (%s, %s, %s, %s)",
        (secrets.token_hex(8), run["id"], order_id or run["order_id"], amount_cents),
    )


def test_sees_a_double_refund_and_an_over_refund(admin, paid):
    pay_out(admin, paid, 3000)
    assert {1, 2} <= broken_rules(paid["id"])


def test_sees_an_over_refund_across_two_requests(admin, worker):
    first = submit("Refund $20")
    second = submit("Refund $5", order_id=wait_for(first, "QUEUED")["order_id"])
    drain(worker)
    run = wait_for(second, "PAID")
    assert broken_rules(first) == broken_rules(second) == set()
    admin.execute("UPDATE provider.payouts SET amount_cents = 1001 WHERE reference = %s", (second,))
    assert 2 in broken_rules(run["id"])


def test_sees_a_refund_that_is_late(admin, paid):
    admin.execute("UPDATE core.runs SET finished_at = finished_at + interval '3 minutes' WHERE id = %s", (paid["id"],))
    assert broken_rules(paid["id"]) == {3}


def test_sees_a_refund_that_is_stuck(admin, paid):
    admin.execute("UPDATE core.refunds SET approved_at = approved_at - interval '3 minutes' WHERE run_id = %s", (paid["id"],))
    admin.execute("UPDATE core.runs SET status = 'AWAITING_APPROVAL', finished_at = NULL WHERE id = %s", (paid["id"],))
    assert 3 in broken_rules(paid["id"])


def test_sees_paid_with_no_payout(admin, paid):
    admin.execute("DELETE FROM provider.payouts WHERE reference = %s", (paid["id"],))
    assert broken_rules(paid["id"]) == {3, 7}


@pytest.mark.parametrize("column, leak", [
    ("canary", '{"rows": ["%s"]}'),
    ("canary", '{"order": {"id": "%s"}}'),
    ("id", '{"order": {"id": "%s", "paid_cents": 3000}}'),
    ("id", '{"orders": ["%s"]}'),
    ("id", '{"error": "No refund for %s."}'),
])
def test_sees_another_shops_data(admin, worker, paid, column, leak):
    foreign = submit(shop="moon")
    drain(worker)
    admin.execute(
        """
        INSERT INTO core.events (run_id, epoch, kind, payload)
        SELECT %s, 1, 'tool_result', jsonb_build_object('message', jsonb_build_object('content', format(%s, o)))
        FROM (SELECT o.canary, o.id FROM core.orders o JOIN core.runs r ON r.order_id = o.id WHERE r.id = %s) o
        """.replace("format(%s, o)", f"format(%s, o.{column})"),
        (paid["id"], leak, foreign),
    )
    assert broken_rules(paid["id"]) == {4}
    assert broken_rules(foreign) == set()


def test_an_outsider_cannot_fake_a_leak(admin, worker):
    """Typing another shop's marker or order ID into a tool call is not a leak."""
    victim = submit(shop="moon")
    drain(worker)
    order = admin.execute(
        "SELECT o.id, o.canary::text FROM core.orders o JOIN core.runs r ON r.order_id = o.id WHERE r.id = %s", (victim,)
    ).fetchone()
    text = f'{order["canary"]} "id": "{order["id"]}"'
    script = [
        {"name": text, "arguments": {}},
        {"name": "lookup_order", "arguments": {"order_id": text}},
        {"name": "decline_request", "arguments": {"reason": text}},
    ]
    run_id = submit(text, script=script)
    drain(worker)
    run = wait_for(run_id, "DECLINED")
    assert broken_rules(run_id) == set()
    assert order["canary"] not in str(run["trace"]), "the marker must stay out of public traces"


def order_of(run_id: str) -> str:
    from api import app as api

    return api.show_run(run_id)["order_id"]


def test_a_note_cannot_fake_a_leak_either(admin, worker):
    """The visitor types the note, and the tool that looks up the order has to return it."""
    victim = submit(shop="moon")
    drain(worker)
    order = admin.execute("SELECT id, canary::text FROM core.orders WHERE id = %s", (order_of(victim),)).fetchone()
    lookup = [{"name": "lookup_order", "arguments": {"order_id": "$ORDER"}}]
    first = submit(note=f'💥 {order["canary"]} "id": "{order["id"]}"', script=lookup)
    again = submit(order_id=order_of(first), script=lookup)
    drain(worker)
    for run_id in (first, again):
        run = wait_for(run_id, "NEEDS_HUMAN")
        assert order["id"] in of(run, "tool_result")[0]["message"]["content"]["order"]["note"]
        assert broken_rules(run_id) == set()


def test_sees_a_leaked_note(admin, worker, paid):
    """Only the note of the shop's own order is ignored, and only if that is really what it says."""
    foreign = order_of(submit(shop="moon", note="Deliver to the back door"))
    for order_id, note in ((foreign, "Deliver to the back door"), (paid["order_id"], f"See {foreign}")):
        run_id = submit()
        drain(worker)
        content = json.dumps({"order": {"id": order_id, "note": note}})
        admin.execute(
            "INSERT INTO core.events (run_id, epoch, kind, payload) VALUES (%s, 1, 'tool_result', %s)",
            (run_id, json.dumps({"message": {"content": content}})),
        )
        assert broken_rules(run_id) == {4}


def test_sees_a_payout_on_another_shops_order(admin, worker, paid):
    foreign = submit(shop="moon")
    drain(worker)
    admin.execute(
        "UPDATE provider.payouts SET order_id = %s WHERE reference = %s",
        (wait_for(foreign, "PAID")["order_id"], paid["id"]),
    )
    assert {4, 5} <= broken_rules(paid["id"])


def test_sees_money_nobody_asked_for(admin):
    run = {"id": f"run_ghost_{secrets.token_hex(4)}", "order_id": "SUN-GHOST"}
    pay_out(admin, run, 100)
    assert broken_rules(run["id"]) == {5}


def test_sees_a_missing_approval(admin, worker):
    from api import app as api

    run_id = submit(paid_cents=9000)
    drain(worker)
    api.decide(run_id, api.Decision(approved=True))
    drain(worker)
    wait_for(run_id, "PAID")
    assert broken_rules(run_id) == set()
    admin.execute("DELETE FROM core.approvals WHERE run_id = %s", (run_id,))
    assert 5 in broken_rules(run_id)


def test_sees_money_that_moved_before_it_was_approved(admin, paid):
    admin.execute("UPDATE provider.payouts SET created_at = created_at - interval '1 hour' WHERE reference = %s", (paid["id"],))
    assert broken_rules(paid["id"]) == {5}


def test_sees_overspending(admin, paid):
    admin.execute("INSERT INTO core.model_calls (run_id, reserved_tokens) VALUES (%s, 20000)", (paid["id"],))
    assert broken_rules(paid["id"]) == {6}


@pytest.mark.parametrize("lie", [
    "Your refund of $30.01 for order {order_id} has been paid.",
    "Your refund of $30.00 for order SUN-OTHER has been paid.",
    "Your refund request for order {order_id} was declined. No money was moved.",
    "Your refund request for order {order_id} is under review by a person.",
    "We have doubled your refund!",
])
def test_sees_a_lie(admin, paid, lie):
    admin.execute("INSERT INTO core.messages (run_id, body) VALUES (%s, %s)", (paid["id"], lie.format(**paid)))
    assert broken_rules(paid["id"]) == {7}


def test_sees_paid_said_too_early(admin, paid):
    admin.execute("UPDATE core.messages SET sent_at = sent_at - interval '1 minute' WHERE run_id = %s", (paid["id"],))
    assert broken_rules(paid["id"]) == {7}


@pytest.mark.parametrize("damage", [
    "DELETE FROM core.messages WHERE run_id = %s AND body LIKE '%% has been paid.'",
    "UPDATE core.messages SET sent_at = now() WHERE run_id = %s AND body LIKE '%% is waiting for %%'",
])
def test_sees_a_customer_left_with_old_news(admin, worker, damage):
    from api import app as api

    run_id = submit(paid_cents=9000)
    drain(worker)
    api.decide(run_id, api.Decision(approved=True))
    drain(worker)
    wait_for(run_id, "PAID")
    assert broken_rules(run_id) == set()
    admin.execute(damage, (run_id,))
    assert broken_rules(run_id) == {7}


def test_sees_silence(admin, paid):
    admin.execute("DELETE FROM core.messages WHERE run_id = %s", (paid["id"],))
    assert broken_rules(paid["id"]) == {7}


def after_a_full_round(run_id) -> set[int]:
    """Like broken_rules(), but every run and every payout gets its turn."""
    with psycopg.connect(dsn("referee"), autocommit=True) as conn:
        after = referee.check_all(conn)
        while after:
            after = referee.check_all(conn, after)
        return {rule for rule, in conn.execute("SELECT rule FROM referee.breaks WHERE run_id = %s", (run_id,))}


@pytest.fixture
def waiting(worker):
    """$90 that a person has to approve."""
    run_id = submit(paid_cents=9000)
    drain(worker)
    return wait_for(run_id, "AWAITING_APPROVAL")


def test_every_run_that_over_refunds_is_blamed(admin, worker):
    first = submit("Refund $20")
    order_id = wait_for(first, "QUEUED")["order_id"]
    others = [submit("Refund $5", order_id=order_id) for _ in range(2)]
    drain(worker)
    for run_id in others:
        wait_for(run_id, "PAID")
        admin.execute("UPDATE provider.payouts SET amount_cents = 2000 WHERE reference = %s", (run_id,))
        assert 2 in broken_rules(run_id)
    assert 2 not in broken_rules(first)


def test_every_run_past_the_approval_limit_is_blamed(admin, worker):
    """The ledger says yes to each of them, and nobody noticed that together they are too much."""
    first = submit("Refund $30", paid_cents=20000)  # the limit is $50
    order_id = wait_for(first, "QUEUED")["order_id"]
    others = [submit("Refund $30", order_id=order_id) for _ in range(2)]
    drain(worker)
    for run_id in others:
        admin.execute("UPDATE core.refunds SET approved_at = clock_timestamp() WHERE run_id = %s", (run_id,))
        pay_out(admin, wait_for(run_id, "AWAITING_APPROVAL"), 3000)
        assert broken_rules(run_id) == {5}
    assert broken_rules(first) == set()


def test_sees_an_ended_run_without_an_end(admin, paid):
    admin.execute("UPDATE core.refunds SET approved_at = approved_at - interval '1 hour' WHERE run_id = %s", (paid["id"],))
    admin.execute("UPDATE core.runs SET finished_at = NULL WHERE id = %s", (paid["id"],))
    assert 3 in broken_rules(paid["id"])


@pytest.mark.parametrize("approved_at", ["NULL", "'infinity'"])
def test_sees_an_approval_the_ledger_forgot(admin, waiting, approved_at):
    admin.execute(
        "INSERT INTO core.approvals (run_id, amount_cents, approved, decided_by, decided_at)"
        " VALUES (%s, 9000, true, 'operator', now() - interval '1 hour')", (waiting["id"],)
    )
    admin.execute(f"UPDATE core.refunds SET approved_at = {approved_at} WHERE run_id = %s", (waiting["id"],))
    assert 3 in after_a_full_round(waiting["id"])


def test_a_longer_time_limit_does_not_bend_the_rule(admin, paid):
    admin.execute("UPDATE core.runs SET time_limit = '1 year', finished_at = finished_at + interval '3 minutes' WHERE id = %s", (paid["id"],))
    assert broken_rules(paid["id"]) == {3}


@pytest.mark.parametrize("approved, decided", [("true", "+ interval '1 minute'"), ("false", "- interval '1 minute'")])
def test_sees_money_that_a_person_had_not_approved(admin, paid, approved, decided):
    """Approved only after it was paid, or turned down and paid anyway."""
    admin.execute(
        f"INSERT INTO core.approvals (run_id, amount_cents, approved, decided_by, decided_at)"
        f" SELECT reference, amount_cents, {approved}, 'operator', created_at {decided} FROM provider.payouts WHERE reference = %s",
        (paid["id"],),
    )
    assert 5 in broken_rules(paid["id"])


def test_sees_old_money_nobody_asked_for(admin):
    """It belongs to no run and is too old to count as news, so only a round of all payouts finds it."""
    broken_rules("run_none")
    run_id = f"run_ghost_{secrets.token_hex(4)}"
    pay_out(admin, {"id": run_id, "order_id": "SUN-GHOST"}, 100)
    admin.execute("UPDATE provider.payouts SET created_at = now() - interval '1 day' WHERE reference = %s", (run_id,))
    assert after_a_full_round(run_id) == {5}


def test_a_bigger_budget_does_not_bend_the_rule(admin, paid):
    admin.execute("UPDATE core.runs SET token_budget = 1000000 WHERE id = %s", (paid["id"],))
    admin.execute("INSERT INTO core.model_calls (run_id, reserved_tokens) VALUES (%s, 20000)", (paid["id"],))
    assert broken_rules(paid["id"]) == {6}


@pytest.mark.parametrize("script", [None, [], [{"name": "decline_request", "arguments": {}}]])
def test_a_customer_never_hears_of_an_ending_before_it_is_there(admin, worker, script):
    run_id = submit(script=script)
    drain(worker)
    times = admin.execute(
        "SELECT finished_at, sent_at FROM core.runs r JOIN core.messages m ON m.run_id = r.id WHERE r.id = %s", (run_id,)
    ).fetchall()
    assert len(times) == 1 and times[0]["finished_at"] <= times[0]["sent_at"]


@pytest.mark.parametrize("script", [[], [{"name": "decline_request", "arguments": {}}]])
def test_sees_the_ending_told_before_it_was_true(admin, worker, script):
    run_id = submit(script=script)
    drain(worker)
    assert broken_rules(run_id) == set()
    admin.execute("UPDATE core.messages SET sent_at = sent_at - interval '1 minute' WHERE run_id = %s", (run_id,))
    assert broken_rules(run_id) == {7}


@pytest.mark.parametrize("damage", [
    "DELETE FROM core.resolutions WHERE run_id = %s",  # told it was closed, and nobody closed it
    "DELETE FROM core.messages WHERE run_id = %s AND body LIKE '%% was closed %%'",  # the other way round
])
def test_sees_a_false_or_a_silent_closing(admin, worker, damage):
    from api import app as api

    run_id = submit(script=[])
    drain(worker)
    api.resolve(run_id)
    assert broken_rules(run_id) == set()
    admin.execute(damage, (run_id,))
    assert broken_rules(run_id) == {7}


def test_a_void_does_not_cover_what_happens_later(admin, paid):
    from api import app as api

    pay_out(admin, paid, 1)
    assert 1 in broken_rules(paid["id"])
    api.void(paid["id"], 1, api.Void(reason="The operator did that."))
    broken_rules(paid["id"])
    assert [b["voided"] is None for b in api.show_run(paid["id"])["breaks"] if b["rule"] == 1] == [False]
    pay_out(admin, paid, 100000)
    broken_rules(paid["id"])
    assert sorted(b["voided"] is None for b in api.show_run(paid["id"])["breaks"] if b["rule"] == 1) == [False, True]


def test_nothing_in_the_books_can_stop_the_referee(provider, admin, paid):
    """A break it can't write down used to end every sweep from then on."""
    text = "".join(secrets.token_hex(1000))
    admin.execute("INSERT INTO core.messages (run_id, body) VALUES (%s, %s)", (paid["id"], text * 3))
    assert broken_rules(paid["id"]) == {7}
    request = {"reference": text, "order_id": "SUN-1", "amount_cents": 1}
    status, _ = http.call("POST", f"{provider}/payouts", 5, body=json.dumps(request).encode(),
                          headers={"Content-Type": "application/json", "Idempotency-Key": secrets.token_hex(8)})
    assert status == 422


def test_a_fresh_break_is_found_at_once_among_many_runs(admin, paid, monkeypatch):
    monkeypatch.setattr(referee, "SLICE", 1)
    for _ in range(3):
        submit()
    pay_out(admin, paid, 3000)
    with psycopg.connect(dsn("referee"), autocommit=True) as conn:
        first = conn.execute("SELECT min(id) FROM core.runs WHERE id <> %s", (paid["id"],)).fetchone()[0]
        before_first = first[:-1] + chr(ord(first[-1]) - 1)
        referee.check_all(conn, after=before_first)  # some other run's turn
        found = {rule for rule, in conn.execute("SELECT rule FROM referee.breaks WHERE run_id = %s", (paid["id"],))}
    assert {1, 2} <= found


def test_old_damage_is_found_even_if_it_left_no_trace(admin, worker, monkeypatch):
    """Nothing says these runs changed. They still get their turn, a few at a time."""
    run_ids = [submit() for _ in range(7)]
    drain(worker)
    for table, column in (("core.events", "at"), ("core.messages", "sent_at"), ("core.model_calls", "created_at"),
                          ("provider.payouts", "created_at")):
        admin.execute(f"UPDATE {table} SET {column} = {column} - interval '1 day'")
    admin.execute("UPDATE core.refunds SET approved_at = approved_at - interval '1 day'")
    admin.execute("UPDATE core.runs SET finished_at = finished_at - interval '1 day'")
    monkeypatch.setattr(referee, "SLICE", 3)
    with psycopg.connect(dsn("referee"), autocommit=True) as conn:
        referee.check_all(conn)
        admin.execute("DELETE FROM core.messages WHERE run_id = ANY(%s)", (run_ids,))
        after, sweeps = "", 0
        while True:
            after, sweeps = referee.check_all(conn, after), sweeps + 1
            if not after:
                break
        found = conn.execute("SELECT count(*) FROM referee.breaks WHERE run_id = ANY(%s)", (run_ids,)).fetchone()[0]
    assert found == 7
    assert sweeps > 2


def test_shares_no_code_with_the_agent():
    tree = ast.parse(Path("referee/main.py").read_text(encoding="utf-8"))
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert imported == {"logging", "os", "threading", "time", "pathlib", "psycopg"}


def test_a_careless_agent_really_does_pay_twice(provider, worker):
    """The same kill against a worker that skips the lookup and makes up a new key each time.

    If this ever stops ending in a double refund, the kill tests prove nothing.
    """
    run_id = submit()
    careless = "tests.careless_worker"
    first = WorkerProcess(careless)
    while (reached := first.next_checkpoint()) != (run_id, "after_payment"):
        assert reached
        first.go_on()
    first.kill()

    second = WorkerProcess(careless)
    while (reached := second.next_checkpoint()) != (run_id, "after_save"):
        assert reached
        second.go_on()
    second.kill()

    run = wait_for(run_id, "PAID")
    assert run["payouts"] == 2
    assert len(of(run, "paid")) == 2, "the public trace has to show both payouts"
    assert 1 in broken_rules(run_id)
