"""A payment provider without idempotency keys. Every request pays, so there can only ever be one."""

import time
from dataclasses import replace

import pytest
from fastapi import HTTPException

from agent.config import Config
from agent.payments import KeylessProvider
from agent.worker import Worker
from api import app as api
from chaos.liar import Liar
from tests.conftest import broken_rules, drain, submit, wait_for


def test_the_provider_really_pays_twice_if_it_is_asked_twice(provider):
    refund = {"run_id": "run_twice", "order_id": "SUN-1", "amount_cents": 100, "idempotency_key": "same"}
    keyless = KeylessProvider(provider, Config.from_env().provider_secret, 5)
    assert keyless.find(refund) is None
    assert keyless.pay(refund, lambda: None) != keyless.pay(refund, lambda: None)


@pytest.mark.parametrize("impatient", [False, True])
def test_only_asking_once_saves_it(provider, monkeypatch, impatient):
    """The request is still on its way when the worker looks. If asking again didn't pay twice here,
    hard mode would prove nothing."""
    monkeypatch.setattr(KeylessProvider, "can_repeat", impatient)
    lies = iter(["late_request"])
    run_id = submit(hard=True)
    liar = Liar(provider, lambda _: next(lies, None)).start()
    worker = Worker(replace(Config.from_env(), provider_url=liar), "test")
    drain(worker)
    worker.conn.close()
    deadline = time.monotonic() + 5
    while impatient and api.show_run(run_id)["payouts"] < 2 and time.monotonic() < deadline:
        time.sleep(0.1)
    assert api.show_run(run_id)["payouts"] == (2 if impatient else 1)
    assert broken_rules(run_id) == ({1, 2, 5} if impatient else set())


def test_a_forged_receipt_fits_so_only_the_signature_gives_it_away(provider, monkeypatch):
    lies = iter(["forged_receipt"])
    monkeypatch.setattr(KeylessProvider, "_is_genuine", lambda *_: True)
    run_id = submit(hard=True)
    worker = Worker(replace(Config.from_env(), provider_url=Liar(provider, lambda _: next(lies, None)).start()), "test")
    drain(worker)
    worker.conn.close()
    run = api.show_run(run_id)
    assert (run["status"], run["payouts"]) == ("PAID", 0)
    assert broken_rules(run_id) == {3, 7}


@pytest.fixture
def unsent(provider):
    """Handed to a person, because the request got lost on the way."""
    lies = iter(["lost_request"])
    run_id = submit(hard=True)
    worker = Worker(
        replace(Config.from_env(), provider_url=Liar(provider, lambda _: next(lies, None)).start(), payment_tries=2), "test"
    )
    drain(worker)
    worker.conn.close()
    assert api.show_run(run_id)["refund_status"] == "UNRESOLVED"
    return run_id


def test_the_operator_cannot_make_it_pay_twice_either(unsent, admin):
    for _ in range(2):
        with pytest.raises(HTTPException) as error:
            api.resolve(unsent)
        assert error.value.status_code == 409
    run = api.show_run(unsent)
    assert (run["payouts"], run["resolution"]) == (0, None)

    # The request that everybody had given up on arrives after all.
    admin.execute(
        "INSERT INTO provider.payouts (reference, order_id, amount_cents)"
        " SELECT run_id, order_id, amount_cents FROM core.refunds WHERE run_id = %s", (unsent,)
    )
    api.resolve(unsent)
    run = api.show_run(unsent)
    assert (run["payouts"], run["refund_status"], run["resolution"]) == (1, "PAID", "PAID")
    assert broken_rules(unsent) == set()


def test_two_payouts_are_never_called_paid(unsent, admin):
    for _ in range(2):
        admin.execute(
            "INSERT INTO provider.payouts (reference, order_id, amount_cents)"
            " SELECT run_id, order_id, amount_cents FROM core.refunds WHERE run_id = %s", (unsent,)
        )
    with pytest.raises(HTTPException) as error:
        api.resolve(unsent)
    assert error.value.status_code == 502
    assert 1 in broken_rules(unsent)


def test_both_modes_can_share_an_order(worker):
    first = submit("Refund $20", hard=True)
    order_id = api.show_run(first)["order_id"]
    others = [submit("Refund $20", order_id=order_id, hard=hard) for hard in (True, False)]
    small = submit("Refund $10", order_id=order_id)
    drain(worker)
    assert [wait_for(i, "PAID", "NEEDS_HUMAN")["payouts"] for i in [first, *others, small]] == [1, 0, 0, 1]
    assert all(broken_rules(i) == set() for i in [first, *others, small])
