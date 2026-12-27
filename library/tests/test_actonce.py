import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from helpers import Killed, Provider, firewall

import actonce

README = Path(__file__).parent.parent / "README.md"


def paying(provider: Provider, **options):
    """A handler that pays, and then writes that down."""

    options = {"look_up": provider.find, "can_repeat_for": 3600 * provider.has_keys, "seconds": 5, **options}

    def handler(job):
        receipt = job.once("pay", provider.pay, request=job.data, **options)
        job.write("tell", lambda conn: actonce.jobs.note(conn, job.id, "told"))
        return receipt

    return handler


def kinds(conn, job_id):
    return [event["kind"] for event in actonce.history(conn, job_id)]


# Installing and adding ----------------------------------------------------------------


@pytest.mark.parametrize("level", list(psycopg.IsolationLevel))
@pytest.mark.parametrize("autocommit", [True, False])
def test_installing_again_and_at_the_same_time_does_no_harm(empty_dsn, level, autocommit):
    def install():
        with psycopg.connect(empty_dsn, autocommit=autocommit, prepare_threshold=0) as conn:
            conn.isolation_level = level
            actonce.install(conn)

    with ThreadPoolExecutor(4) as pool:
        for done in [pool.submit(install) for _ in range(4)]:
            done.result()
    with psycopg.connect(empty_dsn) as conn:
        assert conn.execute("SELECT count(*) FROM actonce.versions").fetchone() == (1,)


def test_once_installed_it_needs_no_special_rights(conn, dsn):
    conn.execute("SET default_transaction_read_only = on")
    actonce.install(conn)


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
    assert (job["status"], job["reason"]) == ("NEEDS_HUMAN", "Attempt 2 failed too. ValueError: bug")
    assert kinds(conn, "a").count("failed") == 2


def test_a_job_that_always_loses_its_worker_ends_with_a_person(conn, finish):
    def handler(job):
        raise Killed

    actonce.add(conn, "a", {}, max_attempts=2)
    assert finish("a", handler)["reason"] == "No result after 2 attempts"


def test_the_job_is_for_the_handler_alone(conn, finish):
    def in_a_thread(job):
        job.once("pay", lambda action: job.step("x", lambda: 1), request=None)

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
    job = finish("a", lambda job: job.once("pay", provider.pay, request=amounts.pop(0), can_repeat_for=99, seconds=1))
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
    late = start(lambda job: job.once("pay", slow_pay, request={}, look_up=provider.find, seconds=0.5,
                                      can_repeat_for=3600 * has_keys))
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
        "can_repeat_for = 99": "can no longer change",
        "first_sent_at = now()": "can no longer change",
    }.items():
        with pytest.raises(psycopg.errors.RaiseException, match=complaint):
            conn.execute(f"UPDATE actonce.actions SET {change} WHERE job_id = 'a'")
    actonce.add(conn, "b", {})
    finish("b", lambda job: None)
    with pytest.raises(psycopg.errors.RaiseException, match="is over"):
        conn.execute("UPDATE actonce.jobs SET status = 'QUEUED' WHERE id = 'b'")


def test_a_no_to_the_second_request_says_nothing_about_the_first(conn, finish):
    provider = Provider(has_keys=True)
    provider.trouble = [("after", OSError("reset")), ("before", actonce.Refused("a request with this key is running"))]
    actonce.add(conn, "a", {})
    assert finish("a", paying(provider, look_up=None))["result"]["receipt"] == "a/pay"
    assert provider.paid == ["a/pay"]


def test_a_no_from_looking_says_nothing_either(conn, finish):
    provider = Provider(has_keys=False)
    provider.trouble = [("after", OSError("reset")), ("before", actonce.Refused("404"))]
    actonce.add(conn, "a", {})
    assert finish("a", paying(provider))["status"] == "DONE"


def test_nothing_is_repeated_once_the_other_side_may_have_forgotten_the_key(conn, finish):
    provider = Provider(has_keys=True)
    provider.trouble = [("after", OSError())] * 3
    actonce.add(conn, "a", {})
    options = {"look_up": None, "can_repeat_for": 60, "seconds": 1}
    assert finish("a", paying(provider, **options))["status"] == "NEEDS_HUMAN"
    assert provider.sends["a/pay"] == 3
    provider.paid.clear()  # it forgets. The next request would pay again
    conn.execute("ALTER TABLE actonce.actions DISABLE TRIGGER USER")
    conn.execute("UPDATE actonce.actions SET first_sent_at = first_sent_at - interval '58 seconds'")
    conn.execute("ALTER TABLE actonce.actions ENABLE TRIGGER USER")
    assert actonce.retry(conn, "a", by="me")
    assert finish("a", paying(provider, **options))["status"] == "NEEDS_HUMAN"
    assert provider.sends["a/pay"] == 3
    conn.execute("SELECT pg_sleep(2)")
    with pytest.raises(psycopg.errors.RaiseException, match="must not be sent again"):
        conn.execute("UPDATE actonce.actions SET sends = sends + 1")


@pytest.mark.parametrize("empty", [[], {}, "", False])
def test_finding_an_empty_list_is_finding_nothing(conn, finish, empty):
    provider = Provider(has_keys=False)
    provider.trouble = [("before", OSError())]
    actonce.add(conn, "a", {})
    assert finish("a", paying(provider, look_up=lambda action: empty))["status"] == "NEEDS_HUMAN"


@pytest.mark.parametrize(("receipt", "kept"), [
    ({"amount": Decimal("30.00")}, {"amount": "30.00"}),
    ({"text": "a\0b" + chr(0xD800)}, {"text": "a" + chr(0xFFFD) + "b" + chr(0xFFFD)}),
    ({(1, 2): float("nan")}, "{(1, 2): nan}"),
])
def test_a_receipt_is_kept_whatever_it_looks_like(conn, finish, receipt, kept):
    actonce.add(conn, "a", {})
    assert finish("a", lambda job: job.once("pay", lambda action: receipt, request=None))["result"] == kept


class Response:
    status_code = 402


async def pay_later(action):
    return "paid"


@pytest.mark.parametrize("send", [lambda action: Response(), pay_later])
@pytest.mark.filterwarnings("ignore:coroutine")
def test_an_object_is_no_receipt(conn, finish, send):
    """It could be an error, or a coroutine that nobody has started."""
    actonce.add(conn, "a", {})
    assert finish("a", lambda job: job.once("pay", send, request=None))["status"] == "NEEDS_HUMAN"
    assert "This is no receipt" in str(actonce.history(conn, "a"))


def test_finding_an_object_is_finding_nothing(conn, finish):
    provider = Provider(has_keys=False)
    provider.trouble = [("before", OSError())]
    actonce.add(conn, "a", {})
    assert finish("a", paying(provider, look_up=lambda action: Response()))["status"] == "NEEDS_HUMAN"


@pytest.mark.parametrize("has_keys", [True, False])
def test_a_clock_that_was_set_back_does_not_allow_another_request(conn, finish, has_keys):
    provider = Provider(has_keys)
    provider.trouble = [("after", OSError())] * 3
    actonce.add(conn, "a", {})
    assert finish("a", paying(provider, look_up=None))["status"] == "NEEDS_HUMAN"
    sends = provider.sends["a/pay"]
    conn.execute("ALTER TABLE actonce.actions DISABLE TRIGGER USER")
    conn.execute("UPDATE actonce.actions SET first_sent_at = clock_timestamp() + interval '1 hour'")
    conn.execute("ALTER TABLE actonce.actions ENABLE TRIGGER USER")
    actonce.retry(conn, "a", by="me")
    assert finish("a", paying(provider, look_up=None))["status"] == "NEEDS_HUMAN"
    assert provider.sends["a/pay"] == sends
    with pytest.raises(psycopg.errors.RaiseException, match="must not be sent again"):
        conn.execute("UPDATE actonce.actions SET sends = sends + 1")


@pytest.mark.parametrize("wrong", [-1, 90, float("nan")])
def test_a_time_in_which_nothing_can_be_repeated_is_an_error(conn, finish, wrong):
    actonce.add(conn, "a", {}, max_attempts=1)
    job = finish("a", lambda job: job.once("pay", lambda action: 1, request=None, can_repeat_for=wrong))
    assert "more than 91 seconds" in job["reason"]


def test_a_worker_that_froze_for_a_moment_does_not_send_either(conn, finish, monkeypatch):
    """Its lease isn't over yet, but it would be before the call is."""
    provider = Provider(has_keys=False)
    within = actonce.worker._within
    monkeypatch.setattr(actonce.worker, "_within", lambda seconds, do: time.sleep(1.2) or within(seconds, do))
    actonce.add(conn, "a", {})
    assert finish("a", paying(provider, look_up=None))["status"] == "NEEDS_HUMAN"
    assert provider.sends["a/pay"] == 0
    assert "This worker was frozen" in str(actonce.history(conn, "a"))


def test_a_worker_that_froze_before_it_sent_does_not_send(conn, start, finish, monkeypatch):
    provider = Provider(has_keys=False)
    actonce.add(conn, "a", {})
    within = actonce.worker._within

    def freeze(seconds, do):
        monkeypatch.setattr(actonce.worker, "_within", within)
        assert finish("a", paying(provider, seconds=0.2))["status"] == "NEEDS_HUMAN"
        assert actonce.settle(conn, "a", "pay", happened=False, by="me")
        return within(seconds, do)

    monkeypatch.setattr(actonce.worker, "_within", freeze)
    start(paying(provider, seconds=0.2)).run_once()
    assert provider.sends["a/pay"] == 0


def test_a_name_can_be_used_only_once(conn, finish):
    """Otherwise the second one would get the result of the first, and nobody would notice."""
    sent = []

    def handler(job):
        for order in (1, 2):
            job.once("pay", lambda action: sent.append(action.request), request=order)

    def two_kinds(job):
        job.step("mail", lambda: 1)
        job.write("mail", lambda conn: 2)

    for name, wrong in {"a": handler, "b": two_kinds}.items():
        actonce.add(conn, name, {}, max_attempts=1)
        assert "a name of its own" in finish(name, wrong)["reason"]
    assert sent == [1]


def test_a_step_that_failed_can_be_tried_again_in_the_same_run(conn, finish):
    answers = [ValueError("busy"), None]

    def ask():
        if error := answers.pop(0):
            raise error
        return "answer"

    def handler(job):
        try:
            return job.step("ask", ask)
        except ValueError:
            return job.step("ask", ask)

    actonce.add(conn, "a", {})
    assert (finish("a", handler)["result"], kinds(conn, "a").count("failed")) == ("answer", 0)


def test_what_would_make_the_key_ambiguous_is_an_error(conn, finish):
    actonce.add(conn, "a", {}, max_attempts=1)
    assert "slash" in finish("a", lambda job: job.once("b/c", lambda action: 1, request=None))["reason"]


# People --------------------------------------------------------------------------------


def test_an_approval_holds_everything_until_a_person_has_decided(conn, start, finish):
    provider = Provider(has_keys=True)
    handler = paying(provider, needs_approval=True)
    actonce.add(conn, "a", {"cents": 9000}, time_limit=100)
    assert finish("a", handler)["status"] == "WAITING"
    assert not start(handler).run_once()
    [waiting] = actonce.waiting_for_people(conn)
    assert (waiting["id"], waiting["reason"], provider.paid) == ("a", "pay", [])
    assert waiting["actions"] == [{"name": "pay", "status": "WAITING", "key": "a/pay", "request": {"cents": 9000}}]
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
    happened = {"happened": bool(receipt), "receipt": receipt, "by": "me"}
    with pytest.raises(ValueError):
        actonce.settle(conn, "a", "something else", **happened)
    with pytest.raises(ValueError):
        actonce.settle(conn, "a", "pay", **{**happened, "happened": not receipt})
    assert actonce.settle(conn, "a", "pay", **happened)
    job = finish("a", paying(provider))
    assert (job["status"], job["result"]) == (("DONE", receipt) if receipt else ("NEEDS_HUMAN", None))
    assert not actonce.settle(conn, "b", "pay", **happened)
    assert provider.sends["a/pay"] == 1


def test_a_person_can_close_a_job(conn, start, finish):
    provider = Provider(has_keys=True)
    handler = paying(provider, needs_approval=True)
    actonce.add(conn, "a", {})
    assert not actonce.close(conn, "a", by="me")
    finish("a", handler)
    assert actonce.close(conn, "a", by="me", reason="the customer wrote again")
    assert (actonce.waiting_for_people(conn), start(handler).run_once()) == ([], False)
    assert not actonce.approve(conn, "a", "pay", by="me")
    assert not actonce.retry(conn, "a", by="me")
    assert (actonce.show(conn, "a")["status"], provider.paid) == ("CLOSED", [])


@pytest.mark.parametrize("receipt", [{"receipt": "by phone"}, None])
def test_a_person_can_end_an_unclear_job_without_its_handler(conn, start, finish, receipt):
    """If they paid by hand, a handler that tries another way would pay again."""
    provider = Provider(has_keys=False)
    unknown(conn, finish, provider)
    with pytest.raises(ValueError, match="unknown=True"):
        actonce.close(conn, "a", by="me")
    assert actonce.show(conn, "a")["status"] == "NEEDS_HUMAN"
    assert actonce.close(conn, "a", by="me", unknown=True)
    assert actonce.settle(conn, "a", "pay", happened=bool(receipt), receipt=receipt, by="me")
    with pytest.raises(ValueError, match="Nothing is open"):
        actonce.settle(conn, "a", "pay", happened=False, by="me")
    assert not start(paying(provider)).run_once()
    job = actonce.show(conn, "a")
    assert (job["status"], job["actions"]["pay"]["status"]) == ("CLOSED", "DONE" if receipt else "REFUSED")


def test_a_person_can_raise_the_budget(conn, finish):
    def handler(job):
        with job.spend(100):
            return "answer"

    actonce.add(conn, "a", {}, budget=50)
    assert "budget" in finish("a", handler)["reason"]
    assert actonce.retry(conn, "a", by="me", budget=100)
    assert finish("a", handler)["result"] == "answer"


def test_without_autocommit_nothing_is_saved_until_you_commit(conn, dsn, finish):
    provider = Provider(has_keys=True)
    with psycopg.connect(dsn) as yours:
        actonce.add(yours, "a", {})
        yours.execute("SELECT 1")
        yours.rollback()
        assert actonce.show(conn, "a") is None
        actonce.add(yours, "a", {})
        yours.commit()
        finish("a", paying(provider, needs_approval=True))
        with pytest.raises(ValueError):  # leaves nothing half done, even if you commit after it
            actonce.approve(yours, "a", "something else", by="me")
        yours.commit()
        assert actonce.show(conn, "a")["status"] == "WAITING"
        assert actonce.approve(yours, "a", "pay", by="me")
        assert actonce.show(conn, "a")["status"] == "WAITING"
        yours.commit()
    assert finish("a", paying(provider))["status"] == "DONE"


# The six postmortems of the arena, as far as they apply here ----------------------------


@pytest.mark.parametrize(("patient", "expected"), [
    (False, ["urgent", "relaxed", "old", "new"]), (True, ["old", "new", "urgent", "relaxed"]),
])
def test_001_the_job_closest_to_its_deadline_goes_first(conn, start, monkeypatch, patient, expected):
    monkeypatch.setattr(actonce.Worker, "_patient_turn", lambda self: patient)
    actonce.add(conn, "old", {})
    actonce.add(conn, "new", {})
    actonce.add(conn, "relaxed", {}, time_limit=1000)
    actonce.add(conn, "urgent", {}, time_limit=100)
    order = []
    worker = start(lambda job: order.append(job.id))
    while worker.run_once():
        pass
    assert order == expected


def test_001_some_turns_go_to_the_jobs_without_a_deadline():
    turns = sum(actonce.Worker._patient_turn() for _ in range(4000))
    assert 800 < turns < 1200


def test_001_jobs_that_keep_crashing_move_back(conn, start):
    for number in range(5):
        actonce.add(conn, f"bad-{number}", {})
    conn.execute("UPDATE actonce.jobs SET attempts = 2, created_at = created_at - interval '10 seconds'")
    actonce.add(conn, "good", {})
    order = []
    start(lambda job: order.append(job.id)).run_once()
    assert order == ["good"]


def test_001_a_worker_that_died_in_a_slow_step_does_not_keep_the_job_past_its_deadline(conn, finish):
    def die():
        raise Killed

    def handler(job):
        job.step("ask", die)

    actonce.add(conn, "a", {}, time_limit=1)
    job = finish("a", handler, seconds=10)
    assert (job["status"], job["reason"]) == ("NEEDS_HUMAN", "Too little time left")


def test_a_payment_that_is_running_at_the_deadline_can_finish(conn, start):
    left = []

    def pay(action):
        left.extend(conn.execute("SELECT extract(epoch FROM free_at - clock_timestamp()) FROM actonce.jobs").fetchone())
        return "receipt"

    actonce.add(conn, "a", {}, time_limit=2)
    start(lambda job: job.once("pay", pay, request=None, seconds=30)).run_once()
    assert left[0] > 29


def test_002_an_answer_that_never_ends_is_no_answer(conn, finish):
    provider = Provider(has_keys=True)
    slow = [0.8]

    def drip(action):
        receipt = provider.pay(action)
        if slow:
            time.sleep(slow.pop())
        return receipt

    actonce.add(conn, "a", {})
    job = finish("a", lambda job: job.once("pay", drip, request=None, can_repeat_for=99, seconds=0.2))
    assert (job["status"], provider.paid) == ("DONE", ["a/pay"])
    assert "No answer after 0.2 seconds" in str(actonce.history(conn, "a"))


def test_003_a_worker_frozen_in_a_transaction_does_not_keep_the_job(conn, start, finish):
    actonce.add(conn, "a", {})
    frozen = start(lambda job: None)
    job = actonce.Job(frozen, frozen._claim())
    with pytest.raises(actonce.worker._DatabaseLost), job._hold():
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


def test_spending_does_not_shorten_the_lease_of_the_step_around_it(conn, start):
    left = []

    def handler(job):
        def ask():
            with job.spend(1) as spending:
                spending.used = 1
            left.extend(conn.execute("SELECT extract(epoch FROM free_at - clock_timestamp()) FROM actonce.jobs").fetchone())

        job.step("ask", ask, seconds=300)
        left.extend(conn.execute("SELECT extract(epoch FROM free_at - clock_timestamp()) FROM actonce.jobs").fetchone())

    actonce.add(conn, "a", {})
    start(handler).run_once()
    assert left[0] > 290
    assert left[1] < 1.1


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


@pytest.mark.parametrize("bad", [lambda: datetime.now(UTC), lambda: float("nan"), lambda: 1 / 0])
def test_a_bad_job_does_not_take_the_worker_with_it(conn, start, bad):
    worker = start(lambda job: bad() if job.id == "bad" else "fine")
    actonce.add(conn, "bad", {}, max_attempts=1)
    actonce.add(conn, "good", {})
    assert worker.run_once() and worker.run_once()
    assert [actonce.show(conn, name)["status"] for name in ("bad", "good")] == ["NEEDS_HUMAN", "DONE"]


def test_an_error_can_say_anything(conn, finish, monkeypatch):
    monkeypatch.setattr(actonce.worker.log, "disabled", True)  # pytest-xdist can't pass on half a character

    def fail(error):
        raise error("a\0b" + chr(0xD800))

    for name, error in {"a": ValueError, "b": actonce.Refused}.items():
        actonce.add(conn, name, {}, max_attempts=1)
        assert "a" + chr(0xFFFD) + "b" + chr(0xFFFD) in finish(name, lambda job, error=error: fail(error))["reason"]


def test_the_break_does_not_grow_forever(conn, start):
    actonce.add(conn, "a", {}, max_attempts=5000)
    conn.execute("UPDATE actonce.jobs SET attempts = 3000")
    start(lambda job: 1 / 0).run_once()
    [(seconds,)] = conn.execute("SELECT extract(epoch FROM free_at - clock_timestamp()) FROM actonce.jobs").fetchall()
    assert 290 < seconds <= 300


def test_trouble_with_another_database_is_a_failure_like_any_other(conn, finish):
    def handler(job):
        raise psycopg.OperationalError("the other one is down")

    actonce.add(conn, "a", {}, max_attempts=1)
    assert "the other one is down" in finish("a", handler)["reason"]


def test_an_error_in_your_own_sql_is_one_too(conn, finish):
    def write(c):
        c.execute("SET LOCAL lock_timeout = '50ms'")
        c.execute("LOCK TABLE actonce.versions")

    actonce.add(conn, "a", {}, max_attempts=1)
    with conn.transaction():
        conn.execute("LOCK TABLE actonce.versions")
        assert "LockNotAvailable" in finish("a", lambda job: job.write("x", write))["reason"]


def test_a_result_survives_a_connection_that_was_cut_meanwhile(conn, start):
    calls = []

    def ask():
        calls.append(1)
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid()"
                     " AND usename = current_user AND datname = current_database()")
        return "paid for"

    actonce.add(conn, "a", {})
    start(lambda job: [job.step("ask", ask), job.once("pay", lambda action: ask(), request=None)]).run_once()
    assert (actonce.show(conn, "a")["result"], len(calls)) == (["paid for", "paid for"], 2)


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


def test_a_result_survives_a_connection_that_went_silent(conn, dsn, finish, monkeypatch):
    """No error, no end, just nothing. A firewall that forgets a quiet connection looks like this."""
    monkeypatch.setattr(actonce.worker, "PING_SECONDS", 0.5)
    parts = psycopg.conninfo.conninfo_to_dict(dsn)
    actonce.add(conn, "a", {})
    with firewall(parts["host"], int(parts["port"])) as (port, forget):
        worker = actonce.Worker(psycopg.conninfo.make_conninfo(dsn, port=port), None, lease_seconds=1)
        worker.handler = lambda job: job.once("pay", lambda action: forget() or "receipt", request=None, seconds=5)
        worker.run_once()
        worker.conn.close()
    assert actonce.show(conn, "a")["result"] == "receipt"


def test_a_database_that_only_reads_is_waited_for(conn, start):
    """Like a standby after a failover, or one with a full disk."""
    def read_only(setting):
        conn.execute(f"ALTER ROLE CURRENT_USER SET default_transaction_read_only = {setting}")
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid()"
                     " AND usename = current_user AND datname = current_database()")

    def pay(action):
        read_only("on")
        threading.Timer(1, read_only, ["off"]).start()
        return "receipt"

    actonce.add(conn, "a", {})
    worker = start(lambda job: job.once("pay", pay, request=None))
    worker.run_once()
    assert actonce.show(conn, "a")["result"] == "receipt"
    try:
        read_only("on")
        with pytest.raises(psycopg.OperationalError, match="only reads"):
            worker.run_once()
    finally:
        read_only("off")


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
    job = finish("a", paying(provider), seconds=90)
    assert len(provider.paid) <= 1
    assert job["status"] in ("DONE", "NEEDS_HUMAN")
    assert (job["status"] != "DONE") or provider.paid == ["a/pay"]
    if not has_keys:
        assert provider.sends["a/pay"] == 1
