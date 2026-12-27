"""Jobs in Postgres that do each thing to the outside world at most once, even if the worker dies.

See the README for the whole story: https://github.com/inboxpraveen/kill-my-agent/tree/main/library
"""

from actonce.jobs import add, approve, close, decline, history, retry, settle, show, waiting_for_people
from actonce.setup import install
from actonce.worker import Action, Job, Refused, Spending, Worker

__all__ = [
    "Action", "Job", "Refused", "Spending", "Worker",
    "add", "approve", "close", "decline", "history", "install", "retry", "settle", "show", "waiting_for_people",
]
__version__ = "1.0.0"
