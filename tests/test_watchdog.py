"""A worker that freezes is replaced, wherever it froze."""

import time

import pytest

from chaos import supervisor
from chaos.supervisor import WorkerProcess
from tests.conftest import dsn, submit, wait_for


def test_a_quiet_worker_is_killed(provider):
    worker = WorkerProcess()
    try:
        while worker.next_checkpoint() != ("-", "ready"):
            worker.go_on()
        started = time.monotonic()  # nobody lets it go on, so it stays silent
        assert worker.next_checkpoint(patience=1) is None
        assert time.monotonic() - started < 5
    finally:
        worker.kill()


@pytest.mark.parametrize("point, patience", [("claimed", 2), ("before_model", 2 + 3)])
def test_only_waiting_for_the_model_buys_more_time(provider, monkeypatch, point, patience):
    monkeypatch.setattr(supervisor, "QUIET_SECONDS", 2)
    monkeypatch.setattr(supervisor, "MODEL_SECONDS", 3)
    given = []

    class Fake:
        pid = 1

        def __init__(self, env):
            self.steps = iter([("run_x", point), None])

        def next_checkpoint(self, patience):
            given.append(patience)
            return next(self.steps)

        def go_on(self):
            pass

        kill = go_on

    monkeypatch.setattr(supervisor, "WorkerProcess", Fake)
    supervisor.supervise_one(dsn("chaos"), {})
    assert given == [2, patience]


@pytest.mark.parametrize("breaks", ["process", "record"])
def test_a_clone_that_fails_to_start_gives_its_place_back(provider, monkeypatch, breaks):
    def fail(*_, **__):
        raise OSError

    monkeypatch.setattr(supervisor, "WorkerProcess" if breaks == "process" else "record", fail)
    for _ in range(5):
        with pytest.raises(OSError):
            supervisor.start_twin(None, dsn("chaos"), {}, "run_x", "claimed", 1)
    assert supervisor.twin_places.acquire(blocking=False)
    supervisor.twin_places.release()


def test_a_frozen_worker_is_replaced_and_its_run_finishes(provider, monkeypatch):
    """Freezes the only worker there is, so nothing but a replacement can finish the run."""
    import threading

    monkeypatch.setattr(supervisor, "QUIET_SECONDS", 3)
    started = []

    class Freezing(WorkerProcess):
        def __init__(self, env):
            super().__init__(env=env)
            started.append(self)

        def go_on(self):
            if len(started) > 1 or self.last[1] != "claimed":  # the first one is never let go
                super().go_on()

        def next_checkpoint(self, patience):
            self.last = super().next_checkpoint(patience)
            return self.last

    monkeypatch.setattr(supervisor, "WorkerProcess", Freezing)
    run_id = submit()
    threads = [threading.Thread(target=supervisor.supervise_one, args=(dsn("chaos"), {})) for _ in range(2)]
    threads[0].start()
    threads[0].join(timeout=20)
    assert not threads[0].is_alive()
    threads[1].start()
    try:
        assert wait_for(run_id, "PAID")["payouts"] == 1
    finally:
        started[-1].kill()
        threads[1].join()
