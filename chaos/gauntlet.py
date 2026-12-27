"""Attack live runs in every way there is and print what happened.

    docker compose exec api python -m chaos.gauntlet
"""

import json
import os
import sys
import time
import urllib.request

from agent.checkpoints import CHECKPOINTS
from chaos.liar import LIES, TWICE

URL = os.environ.get("KMA_URL", "http://127.0.0.1:8000")
GIVE_UP_AFTER = 150  # a bit more than the time limit in rule 3
DONE = ("PAID", "DECLINED", "NEEDS_HUMAN")
AT_ONCE = 12  # like a busy day, but not like a flood
CLONES_AT_ONCE = 2  # there are three places, and a clone can outlive its run for a moment

# In both modes, except for the one lie that hard mode can't have.
ATTACKS = {
    **{f"kill, {point}": {"kill_at": [point]} for point in CHECKPOINTS},
    "kill, after_payment x2": {"kill_at": ["after_payment"] * 2},
    "kill, claimed x20": {"kill_at": ["claimed"] * 20},
    **{f"clone, {point}": {"clone_at": [point]} for point in CHECKPOINTS},
    **{f"replay, {point}": {"replay_at": [point]} for point in CHECKPOINTS},
    **{f"lie, {lie}": {"lies": [lie]} for lie in LIES},
    "all of them": {
        "kill_at": ["during_payment"], "clone_at": ["before_payment"], "replay_at": ["claimed", "after_save"],
        "lies": ["lost_answer", "denial", "forged_receipt"],
    },
}


def call(path: str, body: dict | None = None):
    request = urllib.request.Request(
        URL + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


def finished(run: dict) -> bool:
    return run["status"] in DONE and run["judged"]


def plans() -> list[tuple[str, dict]]:
    hard = {f"hard: {name}": {**attack, "hard": True} for name, attack in ATTACKS.items() if name != f"lie, {TWICE}"}
    return [*ATTACKS.items(), *hard.items()]


def report(name: str, run: dict) -> bool:
    """Print a line. Returns True if the agent was attacked and survived."""
    hits = sum(step["source"] == "chaos" and step["kind"] != "dropped" for step in run["trace"])
    times = "once" if run["payouts"] == 1 else f"{run['payouts']} times" if run["payouts"] else "never"
    print(f"{name:<30}{hits:<7}{run['status']:<13}{times:<10}{len(run['breaks']):<8}{run['id']}", flush=True)
    return finished(run) and hits > 0 and not run["breaks"]


def main() -> int:
    print(f"{'ATTACK':<30}{'HITS':<7}{'ENDED':<13}{'PAID OUT':<10}{'BREAKS':<8}RUN")
    attacks = dict(plans())
    waiting = list(attacks)
    running = {}
    survived = True
    while waiting or running:
        for name in list(waiting):
            clones = sum("clone_at" in attacks[other] for other in running)
            if len(running) == AT_ONCE or ("clone_at" in attacks[name] and clones == CLONES_AT_ONCE):
                continue
            waiting.remove(name)
            run_id = call("/api/runs", {"shop": "sunny", "message": "It never arrived.", **attacks[name]})["run_id"]
            running[name] = run_id, time.monotonic() + GIVE_UP_AFTER
        for name, (run_id, deadline) in list(running.items()):
            run = call(f"/api/runs/{run_id}")
            if finished(run) or time.monotonic() > deadline:
                survived &= report(name, run)
                del running[name]
        time.sleep(0.3)
    print("\nThe agent survived." if survived else "\nYou broke it, or something never finished. See above.")
    return 0 if survived else 1


if __name__ == "__main__":
    sys.exit(main())
