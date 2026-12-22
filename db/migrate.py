"""Brings a database up to date. It runs before anything else starts, and is safe to repeat.

Every db/*.sql file runs once, in order. A file that has been released never changes, so a
change to the tables is a new file.
"""

import os
from pathlib import Path

import psycopg
from psycopg import sql

FILES = sorted(Path(__file__).parent.glob("*.sql"))
LOGINS = ("worker", "api", "provider", "chaos", "referee")


def migrate(conn: psycopg.Connection) -> list[str]:
    """Run the files this database hasn't seen, and return their names."""
    with conn.transaction():
        if not conn.execute("SELECT to_regclass('public.migrations')").fetchone()[0]:
            conn.execute("CREATE TABLE public.migrations (file text PRIMARY KEY, at timestamptz DEFAULT now())")
            if conn.execute("SELECT to_regclass('core.runs')").fetchone()[0]:
                # Made by v0.1, which ran its five files without writing that down.
                for path in FILES[:5]:
                    conn.execute("INSERT INTO public.migrations (file) VALUES (%s)", (path.name,))
    done = {name for name, in conn.execute("SELECT file FROM public.migrations")}
    new = [path for path in FILES if path.name not in done]
    for path in new:
        with conn.transaction():
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO public.migrations (file) VALUES (%s)", (path.name,))
    return [path.name for path in new]


def set_password(conn: psycopg.Connection, login: str, password: str) -> None:
    """Send only the hash, so the password can't end up in a server log."""
    role = f"kma_{login}"
    hashed = conn.pgconn.encrypt_password(password.encode(), role.encode(), b"scram-sha-256").decode()
    conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(role), sql.Literal(hashed)))


if __name__ == "__main__":
    with psycopg.connect(os.environ["KMA_ADMIN_DSN"], autocommit=True) as connection:
        print("Ran", ", ".join(migrate(connection)) or "nothing new")
        for name in LOGINS:
            if secret := os.environ.get(f"KMA_{name.upper()}_PASSWORD"):
                set_password(connection, name, secret)
