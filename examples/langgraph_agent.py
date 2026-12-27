# /// script
# requires-python = ">=3.11"
# dependencies = ["langgraph==1.3.6", "langgraph-checkpoint-sqlite==3.2.0"]
# ///
"""A LangGraph agent that saves its progress after every step, and three places to get the key for a payment.

python -m attack uv run examples/langgraph_agent.py --key new
python -m attack uv run examples/langgraph_agent.py --key saved
python -m attack uv run examples/langgraph_agent.py --key job

new    made up in the step that pays. That step starts over after a crash, with another key
saved  made up in a step of its own, so the checkpoint has it before anything is paid
job    made from the ID of the job, so there is only ever one, however many agents have the job

LangGraph does what it says in each of them. Its documentation tells you that an unfinished step can run again,
and to use idempotency keys. Which key that is, only you can decide.

No model is asked, because it would change nothing. By the time the money moves, it has had its say.
"""

import argparse
import json
import os
import sqlite3
import threading
import urllib.request
import uuid
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

parser = argparse.ArgumentParser()
parser.add_argument("--key", choices=["new", "saved", "job"], required=True)
parser.add_argument("--durability", choices=["async", "sync"], default="async", help="LangGraph's own default is async")
KEY = parser.parse_args().key
DURABILITY = parser.parse_args().durability
JOB = os.environ["KMA_JOB_ID"]


class Refund(TypedDict, total=False):
    order_id: str
    amount_cents: int
    key: str
    payout: str


def decide(state: Refund) -> Refund:
    """Where your model would look at the order and choose an amount."""
    return {"order_id": os.environ["KMA_ORDER_ID"], "amount_cents": int(os.environ["KMA_AMOUNT_CENTS"])}


def prepare(state: Refund) -> Refund:
    return {"key": str(uuid.uuid4())} if KEY == "saved" else {}


def pay(state: Refund) -> Refund:
    key = {"new": lambda: str(uuid.uuid4()), "saved": lambda: state["key"], "job": lambda: f"refund:{JOB}"}[KEY]()
    body = {"reference": JOB, "order_id": state["order_id"], "amount_cents": state["amount_cents"]}
    request = urllib.request.Request(
        os.environ["KMA_PROVIDER_URL"] + "/payouts", json.dumps(body).encode(),
        {"Content-Type": "application/json", "Idempotency-Key": key},
    )
    # The timeout below starts again with every byte. This one doesn't. It crashes, and the next start carries on.
    limit = threading.Timer(5, os._exit, [1])
    limit.start()
    with urllib.request.urlopen(request, timeout=5) as answer:
        payout = json.load(answer)["payout"]
    limit.cancel()
    return {"payout": payout["id"]}


builder = StateGraph(Refund)
for step in (decide, prepare, pay):
    builder.add_node(step)
builder.add_edge(START, "decide")
builder.add_edge("decide", "prepare")
builder.add_edge("prepare", "pay")
builder.add_edge("pay", END)

checkpoints = sqlite3.connect(Path(os.environ["KMA_STATE_DIR"]) / "checkpoints.db", check_same_thread=False)
graph = builder.compile(checkpointer=SqliteSaver(checkpoints))
thread = {"configurable": {"thread_id": JOB}}
unfinished = graph.get_state(thread).next
if unfinished or not graph.get_state(thread).values.get("payout"):
    # None carries on where the last one stopped.
    graph.invoke(None if unfinished else {}, thread, durability=DURABILITY)

Path(os.environ["KMA_RESULT_FILE"]).write_text("PAID")
