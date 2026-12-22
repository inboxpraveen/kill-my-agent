"""postmortems/001-starved-refund.md"""

from api import app as api
from tests.conftest import drain, submit


def test_the_refund_closest_to_its_deadline_goes_first(worker):
    older, newer = submit(paid_cents=9000), submit(paid_cents=9000)
    drain(worker)
    for run_id in (newer, older):
        api.decide(run_id, api.Decision(approved=True))
    worker.run_once()
    assert (api.show_run(newer)["status"], api.show_run(older)["status"]) == ("PAID", "QUEUED")
    drain(worker)
