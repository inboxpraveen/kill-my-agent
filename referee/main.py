"""The referee. It decides whether a rule was broken, using only the SQL in checks/.

It shares no code with the agent and logs in as a role that can read everything and
change nothing except its own findings.
"""

import logging
import os
import threading
import time
from pathlib import Path

import psycopg

log = logging.getLogger("referee")

CHECKS = {int(path.name[0]): path.read_text(encoding="utf-8")
          for path in sorted(Path(__file__).with_name("checks").glob("*.sql"))}


# Every run that may have changed since a moment, or whose approved refund is still on the clock.
CHANGED = """
    SELECT run_id FROM core.events WHERE at >= $1
    UNION SELECT run_id FROM core.messages WHERE sent_at >= $1
    UNION SELECT run_id FROM core.model_calls WHERE created_at >= $1
    UNION SELECT reference FROM provider.payouts WHERE created_at >= $1
    UNION SELECT run_id FROM core.refunds WHERE status IN ('APPROVED', 'SENDING')
"""
# Runs, and payouts that may belong to no run at all.
IN_TURN = """
    (SELECT id FROM core.runs WHERE id > $1 ORDER BY id LIMIT $2)
    UNION (SELECT reference FROM provider.payouts WHERE reference > $1 ORDER BY reference LIMIT $2)
    ORDER BY 1 LIMIT $2
"""
SLICE = 200
# A void only excuses what the operator saw. Until there is one, a rule is broken once per run.
RECORD = """
    INSERT INTO referee.breaks (rule, run_id, detail) SELECT $1, $2, $3
    WHERE NOT EXISTS (
      SELECT FROM referee.breaks b LEFT JOIN referee.voids v USING (rule, run_id, detail)
      WHERE b.rule = $1 AND b.run_id = $2 AND (v.rule IS NULL OR b.detail = $3))
    ON CONFLICT DO NOTHING RETURNING 1
"""
MAX_DETAIL = 300  # characters. Postgres can't index much more, and a customer can be told anything.
# A sweep takes far less. One that doesn't end is waiting for an answer that got lost.
SWEEP_SECONDS = float(os.environ.get("KMA_SWEEP_SECONDS", "600"))


def check_all(conn: psycopg.Connection, after: str = "") -> str:
    """Check the runs that changed since the last sweep, plus the next few of all runs, and
    record any new break. Returns the run to continue after.

    The second part comes round to everything again and again, so nothing depends on the agent
    leaving a trace of what it did. Each check is one statement, so it sees a single moment in
    time and can't mistake a half-finished step for a break.
    """
    db = psycopg.RawCursor(conn)  # the checks use $1, because % means something else in them
    started_at = db.execute("SELECT clock_timestamp()").fetchone()[0]
    # The extra minute covers whatever was being written during the last sweep.
    since = db.execute(
        "SELECT coalesce(max(started_at) - interval '1 minute', '-infinity')::text FROM referee.last_check"
    ).fetchone()[0]
    in_turn = [run_id for run_id, in db.execute(IN_TURN, (after, SLICE))]
    runs = list({run_id for run_id, in db.execute(CHANGED, (since,))}.union(in_turn))
    for rule, query in CHECKS.items():
        for run_id, detail in db.execute(query, (runs,)).fetchall():
            if db.execute(RECORD, (rule, run_id, detail[:MAX_DETAIL])).fetchone():
                log.warning("Rule %s broken by %s: %s", rule, run_id, detail)
    db.execute(
        """
        INSERT INTO referee.last_check (started_at) VALUES ($1)
        ON CONFLICT (only_row) DO UPDATE SET started_at = excluded.started_at
        """,
        (started_at,),
    )
    return in_turn[-1] if len(in_turn) == SLICE else ""


def give_up() -> None:
    """Nothing else can interrupt a query whose answer got lost. Docker starts a new referee."""
    log.error("The database has stopped answering")
    os._exit(1)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    after = ""
    with psycopg.connect(os.environ["KMA_REFEREE_DSN"], autocommit=True) as conn:
        while True:
            timer = threading.Timer(SWEEP_SECONDS, give_up)
            timer.daemon = True
            timer.start()
            after = check_all(conn, after)
            timer.cancel()
            time.sleep(1)


if __name__ == "__main__":
    main()
