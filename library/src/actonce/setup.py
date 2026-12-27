"""Creates the tables, or brings older ones up to date."""

from importlib.resources import files

import psycopg
from psycopg.rows import tuple_row

from actonce.jobs import together


def install(conn: psycopg.Connection) -> None:
    """Safe to call on every start, and by several programs at once.

    The first time, and after an update that changes the tables, it needs the right to create a schema.
    """
    # Under a stricter level, whoever waited for the lock wouldn't see what the others have done.
    with together(conn, "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"):
        if not _missing(conn):
            return
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('actonce'))")
        conn.execute("CREATE SCHEMA IF NOT EXISTS actonce")
        conn.execute("CREATE TABLE IF NOT EXISTS actonce.versions (file text PRIMARY KEY)")
        for file in _missing(conn):
            conn.execute(file.read_text(encoding="utf-8"), prepare=False)  # several statements can't be prepared
            conn.execute("INSERT INTO actonce.versions (file) VALUES (%s)", (file.name,))


def _missing(conn: psycopg.Connection) -> list:
    done = set()
    with conn.cursor(row_factory=tuple_row) as cursor:
        if cursor.execute("SELECT to_regclass('actonce.versions')").fetchone() != (None,):
            done = {name for name, in cursor.execute("SELECT file FROM actonce.versions")}
    ours = [file for file in files("actonce").iterdir() if file.name.endswith(".sql") and file.name not in done]
    return sorted(ours, key=lambda file: file.name)
