"""Runs the workers, kills them on request and replaces them.

A kill is SIGKILL sent from outside the worker (TerminateProcess on Windows). The worker
gets no warning, no cleanup and no chance to save anything.
"""

import logging
import os
import subprocess
import sys
import threading
import time

import psycopg

from chaos.child import READY

log = logging.getLogger("supervisor")


class WorkerProcess:
    def __init__(self, module: str = "chaos.child", env: dict | None = None):
        env = {**os.environ, **(env or {})}
        env.pop("KMA_CHAOS_DSN", None)  # the agent has no business with this
        self._process = subprocess.Popen(
            [sys.executable, "-m", module],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env,
        )
        self.pid = self._process.pid

    def next_checkpoint(self) -> tuple[str, str] | None:
        """Wait for the worker to reach a checkpoint. Returns None if it died instead."""
        line = self._process.stdout.readline()
        return tuple(line.split()) if line else None

    def go_on(self) -> None:
        try:
            self._process.stdin.write("\n")
            self._process.stdin.flush()
        except OSError:
            pass  # it died, which next_checkpoint() will report

    def kill(self) -> None:
        self._process.kill()
        self._process.wait()


def wants_kill(conn: psycopg.Connection, run_id: str, point: str, pid: int) -> bool:
    """Use up one planned kill. It commits first, or the next worker would die here too."""
    with conn.transaction():
        planned = conn.execute(
            """
            UPDATE chaos.kill_plans SET times_left = times_left - 1
            WHERE run_id = %s AND point = %s AND times_left > 0 RETURNING 1
            """,
            (run_id, point),
        ).fetchone()
        if planned:
            conn.execute(
                "INSERT INTO chaos.kills (run_id, point, pid) VALUES (%s, %s, %s)", (run_id, point, pid)
            )
    return planned is not None


def supervise_one(dsn: str, env: dict) -> None:
    """Start a worker and watch it until it dies, by our hand or its own."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        worker = WorkerProcess(env=env)
        try:
            while reached := worker.next_checkpoint():
                run_id, point = reached
                if point != READY and wants_kill(conn, run_id, point, worker.pid):
                    log.info("Killing worker %s at %s of %s", worker.pid, point, run_id)
                    return
                worker.go_on()
            log.warning("Worker %s died on its own", worker.pid)
        finally:
            worker.kill()


def supervise_forever(dsn: str, env: dict) -> None:
    while True:
        try:
            supervise_one(dsn, env)
        except Exception:
            log.exception("The supervisor hit a problem and will start a new worker")
        time.sleep(0.5)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    dsn = os.environ["KMA_CHAOS_DSN"]
    # The extra worker only finishes refunds. It never waits on the model, so approved
    # money keeps moving when the model endpoint hangs and ties up all the others.
    workers = [{}] * int(os.environ.get("KMA_WORKERS", "2")) + [{"KMA_REFUNDS_ONLY": "1"}]
    for env in workers:
        threading.Thread(target=supervise_forever, args=(dsn, env)).start()


if __name__ == "__main__":
    main()
