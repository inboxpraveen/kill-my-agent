"""Creates the tables, or brings older ones up to date."""

from importlib.resources import files

import psycopg


def install(conn: psycopg.Connection) -> None:
    """Safe to call on every start, and by several programs at once. Needs the right to create a schema."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('actonce'))")
        conn.execute("CREATE SCHEMA IF NOT EXISTS actonce")
        conn.execute("CREATE TABLE IF NOT EXISTS actonce.versions (file text PRIMARY KEY)")
        with conn.cursor(row_factory=psycopg.rows.tuple_row) as cursor:
            done = {name for name, in cursor.execute("SELECT file FROM actonce.versions")}
        for file in sorted(files("actonce").iterdir(), key=lambda file: file.name):
            if file.name.endswith(".sql") and file.name not in done:
                conn.execute(file.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO actonce.versions (file) VALUES (%s)", (file.name,))
