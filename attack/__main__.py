"""Attack your own agent: python -m attack python my_agent.py

What your agent has to do for that is in docs/your-agent.md.
"""

import argparse
import signal
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

from attack.attacks import NO_ATTACK, choose
from attack.trial import NEEDS_HUMAN, PAID, RULES, Outcome, Trial

SURVIVED, BROKEN, NOT_JUDGED = 0, 1, 2


def options() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m attack", description=__doc__)
    parser.add_argument("--hard", action="store_true", help="hard mode: a payment provider without idempotency keys")
    parser.add_argument("--forgeries", action="store_true", help="also forge answers. Your agent must check signatures")
    parser.add_argument("--only", default="", metavar="TEXT", help="only the attacks with this in their name")
    parser.add_argument("--times", type=int, default=1, help="repeat every attack, because some need luck (default: 1)")
    parser.add_argument("--seconds", type=float, default=60, help="how long the agent has for a job (default: 60)")
    parser.add_argument("--at-once", type=int, default=4, help="how many attacks run side by side (default: 4)")
    parser.add_argument("--folder", type=Path, default=Path.cwd(), help="where to run the command (default: here)")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="what starts your agent")
    chosen = parser.parse_args()
    if not chosen.command:
        parser.error("what starts your agent? For example: python -m attack python examples/naive.py")
    return chosen


def row(outcome: Outcome, verdict: str) -> str:
    paid = {0: "never", 1: "once"}.get(len(outcome.payouts), f"{len(outcome.payouts)} times")
    return f"{outcome.attack.name:<32}{outcome.ended:<13}{paid:<10}{verdict}"


def worst(outcomes: list[Outcome]) -> tuple[Outcome, str]:
    """Of the same attack several times, the one to show, and what to say about all of them."""
    broken = [outcome for outcome in outcomes if outcome.broken]
    landed = [outcome for outcome in outcomes if outcome.broken or outcome.hits]
    shown = (broken or landed or outcomes)[0]
    often = f", {len(broken) if broken else len(landed)} of {len(outcomes)} times" if len(outcomes) > 1 else ""
    return shown, shown.verdict + often


def tell(outcome: Outcome) -> None:
    """What happened, step by step."""
    print(f"\n{outcome.attack.name}")
    for line in outcome.story:
        print(f"  {line}")
    for rule, what in outcome.broken.items():
        print(f"  Rule {rule}, {RULES[rule].lower()}: {what}")
    if outcome.output.strip():
        print("  The last it printed:")
        for line in outcome.output.strip().splitlines()[-5:]:
            print(f"    {line[:200]}")


def main() -> int:
    chosen = options()
    attacks = choose(hard=chosen.hard, forgeries=chosen.forgeries, only=chosen.only)
    if not attacks:
        print("No attack has that in its name.")
        return NOT_JUDGED
    attempt = partial(Trial, chosen.command, folder=chosen.folder, hard=chosen.hard, seconds=chosen.seconds)

    print(f"{'ATTACK':<32}{'ENDED':<13}{'PAID OUT':<10}VERDICT")
    try:
        quiet = attempt(NO_ATTACK, usual=0).run()
        if quiet.ended == PAID:  # the first start is often a slow one, and some kills go by the time it takes
            quiet = min(quiet, attempt(NO_ATTACK, usual=0).run(), key=lambda each: (not each.broken, each.seconds))
    except OSError as error:
        print(f"Can't start {chosen.command[0]}: {error}")
        return NOT_JUDGED
    works = not quiet.broken and quiet.ended == PAID
    print(row(quiet, "works" if works else "FAILED"), flush=True)
    if not works:
        tell(quiet)
        print(f"\nWithout an attack it has to pay once and say {PAID}. Until then there is nothing to judge.")
        return NOT_JUDGED

    outcomes = []
    with ThreadPoolExecutor(chosen.at_once) as pool:
        trials = [
            [pool.submit(attempt(attack, usual=quiet.seconds).run) for _ in range(chosen.times)] for attack in attacks
        ]
        try:
            for same in trials:
                while not all(trial.done() for trial in same):
                    time.sleep(0.05)  # on Windows, nothing interrupts result()
                done = [trial.result() for trial in same]
                outcomes += done
                print(row(*worst(done)), flush=True)
        except BaseException:  # Ctrl+C above all. Nothing that was started may live on
            Trial.stopping.set()
            pool.shutdown(cancel_futures=True)
            raise

    broken = [outcome for outcome in outcomes if outcome.broken]
    survived = [outcome for outcome in outcomes if outcome.hits and not outcome.broken]
    people = sum(outcome.ended == NEEDS_HUMAN for outcome in survived)
    missed = len(outcomes) - len(broken) - len(survived)
    if broken:
        tell(broken[0])
    print(f"\nBroke a rule in {len(broken)} of {len(broken) + len(survived)} attacks. Survived {len(survived)}"
          + (f", and stopped for a person in {people} of them." if people else "."))
    if missed:
        print(f"{missed} never got a chance, because the agent was done too early. They count for nothing.")
    if len(broken) > 1:
        print("To see how another one went, add --only and its name.")
    if not broken and not survived:
        return NOT_JUDGED
    return BROKEN if broken else SURVIVED


def run() -> int:
    """Whatever goes wrong in here is no verdict on the agent."""
    sys.stdout.reconfigure(errors="replace")  # agents print what they like, and not every console can show it
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(NOT_JUDGED))
    try:
        return main()
    except KeyboardInterrupt:
        print("\nStopped.")
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    return NOT_JUDGED


if __name__ == "__main__":
    sys.exit(run())
