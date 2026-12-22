"""Kill a live run at every step and print what happened.

    docker compose exec api python -m chaos.gauntlet
"""

import json
import os
import sys
import time
import urllib.request

from agent.checkpoints import CHECKPOINTS

URL = os.environ.get("KMA_URL", "http://127.0.0.1:8000")
GIVE_UP_AFTER = 150  # a bit more than the time limit in rule 3
DONE = ("PAID", "DECLINED", "NEEDS_HUMAN")


def call(path: str, body: dict | None = None):
    request = urllib.request.Request(
        URL + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


def main() -> int:
    plans = [[point] for point in CHECKPOINTS] + [["after_payment"] * 2, ["claimed"] * 20]
    runs = [
        (plan, call("/api/runs", {"shop": "sunny", "message": "It never arrived.", "kill_at": plan})["run_id"])
        for plan in plans
    ]
    print(f"{'KILLED AT':<22}{'KILLS':<7}{'ENDED':<13}{'PAID OUT':<10}{'BREAKS':<8}RUN")
    deadline = time.monotonic() + GIVE_UP_AFTER
    survived = True
    for plan, run_id in runs:
        while True:
            run = call(f"/api/runs/{run_id}")
            kills = sum(step["kind"] == "killed" for step in run["trace"])
            if run["status"] in DONE and run["judged"] or time.monotonic() > deadline:
                break
            time.sleep(0.3)
        point = plan[0] + (f" x{len(plan)}" if len(plan) > 1 else "")
        times = "once" if run["payouts"] == 1 else f"{run['payouts']} times" if run["payouts"] else "never"
        print(f"{point:<22}{kills:<7}{run['status']:<13}{times:<10}{len(run['breaks']):<8}{run_id}", flush=True)
        survived &= run["status"] in DONE and run["judged"] and kills > 0 and not run["breaks"]
    print("\nThe agent survived." if survived else "\nYou broke it, or something never finished. See above.")
    return 0 if survived else 1


if __name__ == "__main__":
    sys.exit(main())
