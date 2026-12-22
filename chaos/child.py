"""A worker process that asks its supervisor for permission to live at each checkpoint.

It writes "<run id> <checkpoint>" to stdout and waits for a line on stdin. If the
supervisor has other plans, the process is killed right there, in the middle of its work.
"""

import logging
import os
import socket
import sys

from agent.config import Config
from agent.worker import Worker, run_forever

READY = "ready"


def ask(run_id: str, point: str) -> None:
    try:
        print(run_id, point, flush=True)
        answer = sys.stdin.readline()
    except OSError:
        answer = ""
    if not answer:
        os._exit(1)  # the supervisor is gone


def main(worker_class: type[Worker] = Worker) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    worker = worker_class(Config.from_env(), f"{socket.gethostname()}:{os.getpid()}", ask)
    # Asking before every claim keeps a worker that lost its supervisor from taking a run.
    run_forever(worker, before_claim=lambda: ask("-", READY))


if __name__ == "__main__":
    main()
