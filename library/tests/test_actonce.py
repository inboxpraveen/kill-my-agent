import random
import threading
import time
from pathlib import Path

import psycopg
import pytest
from helpers import Killed, Provider

import actonce

README = Path(__file__).parent.parent / "README.md"


def paying(provider: Provider, **options):
    """A handler that pays, and then writes that down."""

    options = {"look_up": provider.find, "can_repeat": provider.has_keys, "seconds": 5, **options}

    def handler(job):
        receipt = job.once("pay", provider.pay, request=job.data, **options)
        job.write("tell", lambda conn: actonce.jobs.note(conn, job.id, "told"))
        return receipt

    return handler


def kinds(conn, job_id):
    return [event["kind"] for event in actonce.history(conn, job_id)]


# Installing and adding ----------------------------------------------------------------


def test_installing_again_and_at_the_same_time_does_no_harm(dsn):
    def install():
        with psycopg.connect(dsn) as conn:
            actonce.install(conn)

    threads = [threading.Thread(target=install) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM actonce.versions").fetchone() == (1,)


def test_a_job_is_part_of_your_own_transaction(conn):
    with pytest.raises(ZeroDivisionError), conn.transaction():
        actonce.add(conn, "a", {})
        1 / 0  # noqa: B018
    assert actonce.show(conn, "a") is None


def test_the_same_job_twice_is_one_job(conn):
    assert actonce.add(conn, "a", {"cents": 1})
    assert not actonce.add(conn, "a", {"cents": 1})
    with pytest.raises(ValueError, match="other data"):
        actonce.add(conn, "a", {"cents": 2})


# Remembering --------------------------------------------------------------------------


def test_steps_and_writes_are_done_once_however_often_the_handler_starts(conn, finish):
    conn.execute("CREATE TABLE IF NOT EXISTS mails (body text)")
    conn.execute("TRUNCATE mails")
    calls, crashes = [], [Killed(), Killed()]

    def handler(job):
        plan = job.step("plan", lambda: calls.append(1) or {"answer": (1, 2)})
        job.write("mail", lambda c: c.execute("INSERT INTO mails VALUES ('hi')") and None)
        if crashes:
            raise crashes.pop()
        return plan

    actonce.add(conn, "a", {})
    job = finish("a", handler)
    assert (job["status"], job["result"], job["attempts"]) == ("DONE", {"answer": [1, 2]}, 3)
    assert len(calls) == 1
    assert conn.execute("SELECT count(*) FROM mails").fetchone() == (1,)


def test_the_first_run_sees_what_every_later_run_will_see(conn, finish):
    seen = []
    actonce.add(conn, "a", {})
    finish("a", lambda job: seen.append(job.step("pair", lambda: (1, 2))))
    assert seen == [[1, 2]]


def test_a_write_that_fails_leaves_nothing_behind(conn, finish):
    conn.execute("CREATE TABLE IF NOT EXISTS mails (body text)")
    conn.execute("TRUNCATE mails")
    errors = [ValueError("once")]

    def write(c):
        c.execute("INSERT INTO mails VALUES ('hi')")
        if errors:
            raise errors.pop()

    actonce.add(conn, "a", {})
    assert finish("a", lambda job: job.write("mail", write))["status"] == "DONE"
    assert conn.execute("SELECT count(*) FROM mails").fetchone() == (1,)


def test_a_handler_that_always_fails_ends_with_a_person(conn, finish):
    def handler(job):
        raise ValueError("bug")

    actonce.add(conn, "a", {}, max_attempts=2)
    job = finish("a", handler)
    assert (job["status"], job["reason"]) == ("NEEDS_HUMAN", "Too many crashes")
    assert kinds(conn, "a").count("failed") == 2


def test_the_job_is_for_the_handler_alone(conn, finish):
    def in_a_thread(job):
        job.once("pay", lambda action: job.step("x", lambda: 1), can_repeat=True)

    def inside_a_write(job):
        job.write("a", lambda conn: job.step("x", lambda: 1))

    for name, handler in {"a": in_a_thread, "b": inside_a_write}.items():
        actonce.add(conn, name, {}, max_attempts=1)
        assert finish(name, handler, tries=1)["status"] == "NEEDS_HUMAN"
        assert "only from the handler" in str(actonce.history(conn, name))


# At most once --------------------------------------------------------------------------


@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize("problem", [Killed(), OSError("reset"), TimeoutError()])
@pytest.mark.parametrize("has_keys", [True, False])
@pytest.mark.parametrize("times", [1, 2])
def test_one_payment_whatever_happens(conn, finish, moment, problem, has_keys, times):
    provider = Provider(has_keys)
    provider.trouble = [(moment, problem)] * times
    actonce.add(conn, "a", {"cents": 3000})
    job = finish("a", paying(provider))
    if has_keys or moment == "after":
        assert (job["status"], provider.paid) == ("DONE", ["a/pay"])
        assert job["result"] == {"receipt": "a/pay", "request": {"cents": 3000}}
        assert kinds(conn, "a").count("told") == 1
    else:  # nobody can know that it never got there
        assert (job["status"], provider.paid) == ("NEEDS_HUMAN", [])
        assert job["actions"]["pay"]["status"] == "SENDING"
    if not has_keys:
        assert provider.sends["a/pay"] == 1


def test_without_keys_and_without_a_way_to_look_one_try_is_all(conn, finish):
    provider = Provider(has_keys=False)
    provider.trouble = [("after", OSError())]
    actonce.add(conn, "a", {})
    job = finish("a", paying(provider, look_up=None))
    assert (job["status"], job["reason"]) == ("NEEDS_HUMAN", "Nobody knows whether pay happened")
    assert provider.sends["a/pay"] == 1


def test_a_refusal_is_final(conn, finish):
    provider = Provider(has_keys=True)
    provider.trouble = [("before", actonce.Refused("no such account"))]
    seen = []

    def handler(job):
        try:
            return paying(provider)(job)
        except actonce.Refused as error:
            seen.append(str(error))
            if len(seen) == 1:
                raise Killed from error
            return "refused"

    actonce.add(conn, "a", {})
    assert finish("a", handler)["result"] == "refused"
    assert seen == ["no such account"] * 2
    assert provider.sends["a/pay"] == 1


def test_a_refusal_that_nobody_expects_goes_to_a_person(conn, finish):
    provider = Provider(has_keys=True)
    provider.trouble = [("before", actonce.Refused("no"))]
    actonce.add(conn, "a", {})
    assert finish("a", paying(provider))["reason"] == "Refused: no"


def test_a_handler_cannot_catch_the_end_of_its_turn(conn, finish):
    provider = Provider(has_keys=True)
    provider.trouble = [("after", OSError())]

    def handler(job):
        try:
            return paying(provider)(job)
        except Exception:  # noqa: BLE001
            return "swallowed"

    actonce.add(conn, "a", {})
    assert finish("a", handler)["result"] != "swallowed"


def test_a_changed_mind_after_a_crash_does_not_change_the_request(conn, finish):
    provider = Provider(has_keys=True)
    provider.trouble = [("before", Killed())]
    amounts = [100, 999]
    actonce.add(conn, "a", {})
    job = finish("a", lambda job: job.once("pay", provider.pay, request=amounts.pop(0), can_repeat=True, seconds=1))
    assert job["result"]["request"] == 100


@pytest.mark.parametrize("has_keys", [True, False])
def test_an_exact_copy_of_the_worker_changes_nothing(conn, start, has_keys):
    """Both hold the same lease number, and go on at the same moment."""
    provider = Provider(has_keys)
    for number in range(15):
        job_id = f"job-{number}"
        actonce.add(conn, job_id, {})
        barrier = threading.Barrier(2)

        def handler(job, barrier=barrier):
            barrier.wait(5)
            return paying(provider)(job)

        original, copy = start(handler), start(handler)
        row = original._claim()
        original._claim = copy._claim = lambda row=row: row
        threads = [threading.Thread(target=worker.run_once) for worker in (original, copy)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        assert actonce.show(conn, job_id)["status"] == "DONE"
        assert provider.paid.count(f"{job_id}/pay") == provider.sends[f"{job_id}/pay"] == 1
        for worker in (original, copy):
            worker.conn.close()


@pytest.mark.parametrize("has_keys", [True, False])
def test_a_worker_that_comes_back_late_changes_nothing(conn, start, finish, has_keys):
    provider = Provider(has_keys)
    asleep, awake = threading.Event(), threading.Event()

    def slow_pay(action):
        receipt = provider.pay(action)
        asleep.set()
        awake.wait(10)
        return receipt

    actonce.add(conn, "a", {})
    late = start(lambda job: job.once("pay", slow_pay, can_repeat=has_keys, look_up=provider.find, seconds=0.5))
    # Its process froze, so its own time limit doesn't run out either.
    thread = threading.Thread(target=lambda: _frozen(late, awake))
    thread.start()
    asleep.wait(10)
    job = finish("a", paying(provider))
    awake.set()
    thread.join(10)
    assert (job["status"], provider.paid) == ("DONE", ["a/pay"])
    assert kinds(conn, "a").count("done") == 1


def _frozen(worker, awake):
    within = actonce.worker._within
    actonce.worker._within = lambda seconds, do: within(20, do)
    try:
        worker.run_once()
    finally:
        actonce.worker._within = within


def test_the_database_itself_refuses_what_must_not_happen(conn, finish):
    provider = Provider(has_keys=False)
    provider.trouble = [("before", OSError())]
    actonce.add(conn, "a", {})
    finish("a", paying(provider))
    for change, complaint in {
        "sends = sends + 1": "must not be sent again",
        "sends = 0": "has been sent",
        "status = 'READY'": "can't go from SENDING to READY",
        "request = '1'": "can no longer change",
        "key = 'x'": "can no longer change",
        "can_repeat = true": "can no longer change",
    }.items():
        with pytest.raises(psycopg.errors.RaiseException, match=complaint):
            conn.execute(f"UPDATE actonce.actions SET {change} WHERE job_id = 'a'")
    actonce.add(conn, "b", {})
    finish("b", lambda job: None)
    with pytest.raises(psycopg.errors.RaiseException, match="is done"):
        conn.execute("UPDATE actonce.jobs SET status = 'QUEUED' WHERE id = 'b'")


# People --------------------------------------------------------------------------------


def test_an_approval_holds_everything_until_a_person_has_decided(conn, start, finish):
    provider = Provider(has_keys=True)
    handler = paying(provider, needs_approval=True)
    actonce.add(conn, "a", {"cents": 9000}, time_limit=100)
    assert finish("a", handler)["status"] == "WAITING"
    assert not start(handler).run_once()
    [waiting] = actonce.waiting_for_people(conn)
    assert (waiting["id"], waiting["reason"], provider.paid) == ("a", "pay", [])
    with pytest.raises(ValueError):
        actonce.approve(conn, "a", "something else", by="me")
    assert actonce.approve(conn, "a", "pay", by="me")
    assert not actonce.approve(conn, "a", "pay", by="me")
    assert finish("a", handler)["status"] == "DONE"
    assert provider.paid == ["a/pay"]


def test_a_declined_action_never_happens(conn, finish):
    provider = Provider(has_keys=True)
    actonce.add(conn, "a", {})
    finish("a", paying(provider, needs_approval=True))
    assert actonce.decline(conn, "a", "pay", by="me", reason="too much")
    assert finish("a", paying(provider, needs_approval=True))["reason"] == "Refused: too much"
    assert provider.paid == []


def unknown(conn, finish, provider):
    provider.trouble = [("before", OSError())]
    actonce.add(conn, "a", {})
    assert finish("a", paying(provider))["status"] == "NEEDS_HUMAN"


def test_trying_again_only_looks_if_it_must_not_be_repeated(conn, finish):
    provider = Provider(has_keys=False)
    unknown(conn, finish, provider)
    assert actonce.retry(conn, "a", by="me")
    assert finish("a", paying(provider))["status"] == "NEEDS_HUMAN"
    provider.paid.append("a/pay")  # the request was only late
    assert actonce.retry(conn, "a", by="me")
    assert finish("a", paying(provider))["status"] == "DONE"
    assert not actonce.retry(conn, "a", by="me")
    assert provider.sends["a/pay"] == 1


@pytest.mark.parametrize("receipt", [{"receipt": "by phone"}, None])
def test_a_person_can_say_what_happened(conn, finish, receipt):
    provider = Provider(has_keys=False)
    unknown(conn, finish, provider)
    with pytest.raises(ValueError):
        actonce.settle(conn, "a", "something else", receipt, by="me")
    assert actonce.settle(conn, "a", "pay", receipt, by="me")
    job = finish("a", paying(provider))
    assert (job["status"], job["result"]) == (("DONE", receipt) if receipt else ("NEEDS_HUMAN", None))
    assert not actonce.settle(conn, "b", "pay", receipt, by="me")
    assert provider.sends["a/pay"] == 1


# The six postmortems of the arena, as far as they apply here ----------------------------


def test_001_the_job_closest_to_its_deadline_goes_first(conn, start):
    actonce.add(conn, "old", {})
    actonce.add(conn, "relaxed", {}, time_limit=1000)
    actonce.add(conn, "urgent", {}, time_limit=100)
    order = []
    worker = start(lambda job: order.append(job.id))
    while worker.run_once():
        pass
    assert order == ["urgent", "relaxed", "old"]


def test_001_jobs_that_keep_crashing_move_back(conn, start):
    for number in range(5):
        actonce.add(conn, f"bad-{number}", {})
    conn.execute("UPDATE actonce.jobs SET attempts = 2, created_at = created_at - interval '10 seconds'")
    actonce.add(conn, "good", {})
    order = []
    start(lambda job: order.append(job.id)).run_once()
    assert order == ["good"]


def test_002_an_answer_that_never_ends_is_no_answer(conn, finish):
    provider = Provider(has_keys=True)
    slow = [0.8]

    def drip(action):
        receipt = provider.pay(action)
        if slow:
            time.sleep(slow.pop())
        return receipt

    actonce.add(conn, "a", {})
    job = finish("a", lambda job: job.once("pay", drip, can_repeat=True, seconds=0.2))
    assert (job["status"], provider.paid) == ("DONE", ["a/pay"])
    assert "No answer after 0.2 seconds" in str(actonce.history(conn, "a"))


def test_003_a_worker_frozen_in_a_transaction_does_not_keep_the_job(conn, start, finish):
    actonce.add(conn, "a", {})
    frozen = start(lambda job: None)
    job = actonce.Job(frozen, frozen._claim())
    with pytest.raises(psycopg.Error), job._hold():
        assert finish("a", lambda job: "done")["result"] == "done"
        frozen.conn.execute("SELECT 1")  # it wakes up, and the database has moved on


def test_004_jobs_that_run_out_of_time_together_are_handed_over_together(conn, start):
    for number in range(500):
        actonce.add(conn, f"job-{number}", {}, time_limit=1)
    time.sleep(0.8)
    started = time.monotonic()
    assert not start(lambda job: None).run_once()
    assert time.monotonic() - started < 2
    assert len(actonce.waiting_for_people(conn)) == 500


def test_005_a_database_that_falls_silent_is_given_up(conn, dsn, start):
    actonce.add(conn, "a", {})
    worker = start(lambda job: None, db_seconds=0.5)
    with conn.transaction():
        conn.execute("LOCK TABLE actonce.jobs")  # to the worker that looks the same
        with pytest.raises(psycopg.OperationalError):
            worker.run_once()
    assert worker.conn.closed


def test_006_a_bill_counts_even_if_what_came_with_it_was_useless(conn, finish):
    def handler(job):
        with job.spend(100) as spending:
            spending.used = 900
            raise ValueError("no message in the answer")

    actonce.add(conn, "a", {}, budget=1000, max_attempts=5)
    job = finish("a", handler)
    assert (job["status"], job["reason"]) == ("NEEDS_HUMAN", "The next call might not fit the budget")
    assert conn.execute("SELECT sum(used) FROM actonce.spending").fetchone() == (1800,)


def test_a_step_can_spend(conn, finish):
    def handler(job):
        def ask():
            with job.spend(100) as spending:
                spending.used = 7
            return "answer"

        return job.step("ask", ask)

    actonce.add(conn, "a", {}, budget=100)
    assert finish("a", handler)["result"] == "answer"
    assert conn.execute("SELECT sum(used) FROM actonce.spending").fetchone() == (7,)


def test_a_budget_is_reserved_before_it_is_spent(conn, finish):
    asked = []

    def handler(job):
        for _ in range(10):
            with job.spend(300, seconds=0.2) as spending:
                asked.append(1)
                if len(asked) == 1:
                    raise Killed
                spending.used = 100
        return "all"

    actonce.add(conn, "a", {}, budget=1000)
    assert finish("a", handler)["status"] == "NEEDS_HUMAN"
    assert len(asked) == 6  # 300 for the one that was killed, then 100 each until 300 more might not fit


# The README ------------------------------------------------------------------------------


def test_the_example_in_the_readme_works(conn, dsn):
    [code] = [block for block in README.read_text(encoding="utf-8").split("```") if block.startswith("python\nimport psycopg")]
    code = code.removeprefix("python\n").replace("postgresql://localhost/shop", dsn).replace(".run()", ".run_once()")
    conn.execute("DROP TABLE IF EXISTS mails; CREATE TABLE mails (body text)")

    class Bank:
        def pay(self, request, idempotency_key):
            return {"id": "po_1", "for": idempotency_key, **request}

        def find(self, key):
            return None

    exec(code, {"bank": Bank(), "decide_amount": lambda order: 3000})  # noqa: S102
    job = actonce.show(conn, "refund:order-17")
    assert job["result"] == {"id": "po_1", "for": "refund:order-17/pay", "order": "order-17", "cents": 3000}
    assert conn.execute("SELECT body FROM mails").fetchall() == [("Refunded 3000 cents: po_1",)]


# For good measure ------------------------------------------------------------------------


def test_a_worker_goes_on_when_its_connection_was_cut(conn, dsn):
    done = []
    worker = actonce.Worker(dsn, lambda job: done.append(job.id), lease_seconds=0.3)
    thread = threading.Thread(target=worker.run)
    thread.start()
    for name in ("a", "b"):
        actonce.add(conn, name, {})
        deadline = time.monotonic() + 15
        while name not in done and time.monotonic() < deadline:
            time.sleep(0.05)
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid()"
                     " AND usename = current_user AND query LIKE '%%actonce%%'")
    worker.stop()
    thread.join(10)
    assert not thread.is_alive()
    assert done == ["a", "b"]


@pytest.mark.parametrize("seed", range(25))
def test_any_mix_of_trouble(conn, finish, seed):
    dice = random.Random(seed)
    has_keys = dice.random() < 0.5
    provider = Provider(has_keys)
    provider.trouble = [
        (dice.choice(["before", "after"]), dice.choice([Killed(), OSError(), TimeoutError()]))
        for _ in range(dice.randint(0, 4))
    ]
    actonce.add(conn, "a", {})
    job = finish("a", paying(provider), seconds=40)
    assert len(provider.paid) <= 1
    assert job["status"] in ("DONE", "NEEDS_HUMAN")
    assert (job["status"] != "DONE") or provider.paid == ["a/pay"]
    if not has_keys:
        assert provider.sends["a/pay"] == 1
