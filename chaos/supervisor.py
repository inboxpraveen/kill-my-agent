"""Runs the workers, attacks them on request and replaces them.

A kill is SIGKILL sent from outside the worker (TerminateProcess on Windows). The worker
gets no warning, no cleanup and no chance to save anything. A worker that goes quiet for too
long is replaced the same way.

A clone is a second process with a copy of the worker's lease, let go at the same moment as the
original. A replay hands the job to another worker while the first one still has it, or after it
is done.

Everything between the workers and the payment provider goes through chaos/liar.py.
"""

import logging
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager

import psycopg

from agent.checkpoints import CHECKPOINTS, DROPPED
from agent.config import Config
from chaos.liar import Liar

log = logging.getLogger("supervisor")

# A healthy worker reaches a checkpoint well within this, unless it is waiting for the model.
# The database gets as long to answer a question.
QUIET_SECONDS = float(os.environ.get("KMA_QUIET_SECONDS", "30"))
MODEL_SECONDS = float(os.environ.get("KMA_MODEL_TIMEOUT", Config.model_timeout))
# How long a worker is held while another one takes its job, or its twin starts. Somebody who is free
# takes it at once, and if nobody is, every second here is one that the others wait for.
HANDOVER_SECONDS = float(os.environ.get("KMA_HANDOVER_SECONDS", "1"))
TWIN_SECONDS = 10
# Every twin is a process of its own, and the memory for them has a limit.
twin_places = threading.BoundedSemaphore(3)


class WorkerProcess:
    def __init__(self, module: str = "chaos.child", env: dict | None = None):
        env = {**os.environ, **(env or {})}
        env.pop("KMA_CHAOS_DSN", None)  # the agent has no business with this
        self._process = subprocess.Popen(
            [sys.executable, "-m", module],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env,
        )
        self.pid = self._process.pid
        self.epoch = 0  # its lease number at the last checkpoint

    def next_checkpoint(self, patience: float = QUIET_SECONDS) -> tuple[str, str] | None:
        """Wait for the worker to reach a checkpoint. Returns None if it died or went quiet."""
        timer = threading.Timer(patience, self._process.kill)
        timer.start()
        try:
            line = self._process.stdout.readline()
        finally:
            timer.cancel()
        if not line:
            return None
        run_id, point, epoch = line.split()
        self.epoch = int(epoch)
        return run_id, point

    def go_on(self) -> None:
        try:
            self._process.stdin.write("\n")
            self._process.stdin.flush()
        except OSError:
            pass  # it died, which next_checkpoint() will report

    def kill(self) -> None:
        self._process.kill()
        self._process.wait()


def give_up() -> None:
    """Nothing can interrupt a query whose answer got lost. Docker starts all of this again."""
    log.error("The database has stopped answering")
    os._exit(1)


@contextmanager
def or_give_up():
    timer = threading.Timer(QUIET_SECONDS, give_up)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def attack(conn: psycopg.Connection, dsn: str, env: dict, worker: WorkerProcess, run_id: str, point: str) -> bool:
    """Do what was planned for this moment. Returns True if the worker has to die."""
    if point == DROPPED:
        record(conn, run_id, "dropped", None, worker.pid)
    if point not in CHECKPOINTS:
        return False
    planned = use_up(conn, run_id, point, worker.pid)
    if "replay" in planned:
        hand_out_again(conn, run_id)
    if "clone" in planned and not start_twin(conn, dsn, env, run_id, point, worker.epoch):
        conn.execute(
            "UPDATE chaos.plans SET times_left = times_left + 1 WHERE run_id = %s AND point = %s AND action = 'clone'",
            (run_id, point),
        )
    return "kill" in planned


def use_up(conn: psycopg.Connection, run_id: str, point: str, pid: int) -> set[str]:
    """Cross off one of each planned attack. It commits first, or the next worker would die here too."""
    with conn.transaction():
        planned = {
            action for action, in conn.execute(
                """
                UPDATE chaos.plans SET times_left = times_left - 1
                WHERE run_id = %s AND point = %s AND times_left > 0 RETURNING action
                """,
                (run_id, point),
            )
        }
        for action in planned - {"clone"}:  # a clone is only one once it runs
            record(conn, run_id, action, point, pid)
    return planned


def record(conn: psycopg.Connection, run_id: str, action: str, point: str | None, pid: int) -> None:
    conn.execute(
        "INSERT INTO chaos.strikes (run_id, action, point, pid) VALUES (%s, %s, %s, %s)", (run_id, action, point, pid)
    )


def hand_out_again(conn: psycopg.Connection, run_id: str) -> None:
    """Give the job to another worker, and wait a little for one to take it, so both are at it."""
    number = conn.execute("SELECT core.redeliver(%s)", (run_id,)).fetchone()[0]
    deadline = time.monotonic() + HANDOVER_SECONDS
    while number is not None and time.monotonic() < deadline:
        if conn.execute("SELECT core.lease_number(%s)", (run_id,)).fetchone()[0] != number:
            return
        time.sleep(0.05)


def start_twin(conn: psycopg.Connection, dsn: str, env: dict, run_id: str, point: str, epoch: int) -> bool:
    """Start a second worker with the same lease number, ready to go on at the same moment as the first.

    Without a free place it doesn't wait for one. Otherwise a few runs full of clones could hold up everybody.
    """
    if not twin_places.acquire(blocking=False):
        return False
    twin = None
    try:
        twin = WorkerProcess(env={**env, "KMA_TWIN_OF": f"{run_id} {epoch}"})
        if twin.next_checkpoint(TWIN_SECONDS) is None:
            raise RuntimeError("the twin died before it started")
        record(conn, run_id, "clone", point, twin.pid)
        threading.Thread(target=follow_twin, args=(dsn, env, twin)).start()
    except BaseException:
        if twin:
            twin.kill()
        twin_places.release()
        raise
    return True


def follow_twin(dsn: str, env: dict, twin: WorkerProcess) -> None:
    try:
        twin.go_on()
        watch(dsn, env, twin)
    finally:
        twin_places.release()


def watch(dsn: str, env: dict, worker: WorkerProcess) -> None:
    """Follow a worker until it dies, by our hand or its own."""
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            patience = QUIET_SECONDS
            while reached := worker.next_checkpoint(patience):
                run_id, point = reached
                patience = QUIET_SECONDS + (MODEL_SECONDS if point == "before_model" else 0)
                with or_give_up():
                    fatal = attack(conn, dsn, env, worker, run_id, point)
                if fatal:
                    log.info("Killing worker %s at %s of %s", worker.pid, point, run_id)
                    return
                worker.go_on()
            log.info("Worker %s is done, died on its own or went quiet", worker.pid)
    finally:
        worker.kill()


def supervise_one(dsn: str, env: dict) -> None:
    watch(dsn, env, WorkerProcess(env=env))


def supervise_forever(dsn: str, env: dict) -> None:
    while True:
        try:
            supervise_one(dsn, env)
        except Exception:
            log.exception("The supervisor hit a problem and will start a new worker")
        time.sleep(0.5)


def next_lie(dsn: str, run_id: str) -> str | None:
    """Use up the next lie that a visitor planned for this run."""
    with or_give_up(), psycopg.connect(dsn, autocommit=True) as conn:
        told = conn.execute(
            """
            UPDATE chaos.lies SET told_at = clock_timestamp()
            WHERE id = (SELECT id FROM chaos.lies WHERE run_id = %s AND told_at IS NULL
                        ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING lie
            """,
            (run_id,),
        ).fetchone()
    return told[0] if told else None


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    dsn = os.environ["KMA_CHAOS_DSN"]
    liar = Liar(os.environ["KMA_PROVIDER_URL"], lambda run_id: next_lie(dsn, run_id))
    os.environ["KMA_PROVIDER_URL"] = liar.start()
    # The extra worker takes nothing that has to wait for the model, so approved money and visitors
    # who are the model themselves keep moving when the endpoint hangs and ties up all the others.
    workers = [{}] * int(os.environ.get("KMA_WORKERS", "2")) + [{"KMA_REFUNDS_ONLY": "1"}]
    threads = [threading.Thread(target=supervise_forever, args=(dsn, env)) for env in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()  # once this function is over, Python refuses to start the threads that the liar needs


if __name__ == "__main__":
    main()
