"""postmortems/004-mass-approval.md"""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

from api import app as api
from tests.conftest import drain, submit, wait_for


def approve(run_id):
    try:
        api.decide(run_id, api.Decision(approved=True))
        return 200
    except HTTPException as error:
        return error.status_code


def test_no_more_refunds_are_approved_than_can_be_finished_in_time(worker, monkeypatch):
    monkeypatch.setattr(api, "MAX_APPROVED", 2, raising=False)
    runs = [submit(paid_cents=9000) for _ in range(4)]
    drain(worker)
    for run_id in runs[:2]:
        api.decide(run_id, api.Decision(approved=True))
    with pytest.raises(HTTPException) as error:
        api.decide(runs[2], api.Decision(approved=True))
    assert error.value.status_code == 503
    assert api.show_run(runs[2])["status"] == "AWAITING_APPROVAL"
    api.decide(runs[3], api.Decision(approved=False))  # turning one down moves no money

    drain(worker)
    api.decide(runs[2], api.Decision(approved=True))
    drain(worker)
    assert wait_for(runs[2], "PAID")["payouts"] == 1


def test_approvals_at_the_same_moment_cannot_share_the_last_place(worker, monkeypatch):
    monkeypatch.setattr(api, "MAX_APPROVED", 1)
    for _ in range(3):
        runs = [submit(paid_cents=9000) for _ in range(8)]
        drain(worker)
        with ThreadPoolExecutor(8) as pool:
            assert sorted(pool.map(approve, runs)) == [200] + [503] * 7
        drain(worker)
