"""A worker process that asks its supervisor for permission to live at each checkpoint.

It writes "<run id> <checkpoint> <lease number>" to stdout and waits for a line on stdin. If the
supervisor has other plans, the process is killed right there, in the middle of its work.

With KMA_TWIN_OF="<run id> <lease number>" it starts as the copy of another worker: it carries on
with that lease, and is done when that run is.
"""

import logging
import os
import socket
import sys

from agent.config import Config
from agent.worker import Worker, run_forever

READY = "ready"


def ask(run_id: str, point: str, epoch: int = 0) -> None:
    try:
        print(run_id, point, epoch, flush=True)
        answer = sys.stdin.readline()
    except OSError:
        answer = ""
    if not answer:
        os._exit(1)  # the supervisor is gone


def main(worker_class: type[Worker] = Worker) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    worker = worker_class(Config.from_env(), f"{socket.gethostname()}:{os.getpid()}", ask)
    if original := os.environ.get("KMA_TWIN_OF"):
        run_id, epoch = original.split()
        ask("-", READY)
        return worker.resume(run_id, int(epoch))
    # Asking before every claim keeps a worker that lost its supervisor from taking a run.
    run_forever(worker, before_claim=lambda: ask("-", READY))


if __name__ == "__main__":
    main()
