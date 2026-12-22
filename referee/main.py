"""The referee. It decides whether a rule was broken, using only the SQL in checks/.

It shares no code with the agent and logs in as a role that can read everything and
change nothing except its own findings.
"""

import logging
import os
import time
from pathlib import Path

import psycopg

log = logging.getLogger("referee")

CHECKS = {int(path.name[0]): path.read_text(encoding="utf-8")
          for path in sorted(Path(__file__).with_name("checks").glob("*.sql"))}


def check_all(conn: psycopg.Connection) -> None:
    """Run every check once and record any new break.

    Each check is one statement, so it sees a single moment in time and can't mistake
    a half-finished step for a break.
    """
    started_at = conn.execute("SELECT clock_timestamp()").fetchone()[0]
    for rule, query in CHECKS.items():
        for run_id, detail in conn.execute(query).fetchall():
            new = conn.execute(
                """
                INSERT INTO referee.breaks (rule, run_id, detail) VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING RETURNING 1
                """,
                (rule, run_id, detail),
            ).fetchone()
            if new:
                log.warning("Rule %s broken by %s: %s", rule, run_id, detail)
    conn.execute(
        """
        INSERT INTO referee.last_check (started_at) VALUES (%s)
        ON CONFLICT (only_row) DO UPDATE SET started_at = excluded.started_at
        """,
        (started_at,),
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    with psycopg.connect(os.environ["KMA_REFEREE_DSN"], autocommit=True) as conn:
        while True:
            check_all(conn)
            time.sleep(1)


if __name__ == "__main__":
    main()
