"""Needs a Postgres that lets us create databases: ACTONCE_TEST_DSN, or the one from this repo's compose.yaml.

Everything runs as a login that owns its database and is nothing special otherwise.
"""

import os
import time

import psycopg
import pytest
from helpers import Killed

import actonce

ADMIN_DSN = os.environ.get("ACTONCE_TEST_DSN", "postgresql://postgres:postgres@127.0.0.1:5544/postgres")
NAME = f"actonce_test_{os.getpid()}"


@pytest.fixture(scope="session")
def dsn():
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {NAME} LOGIN PASSWORD 'test'")
        admin.execute(f"CREATE DATABASE {NAME} OWNER {NAME}")
        try:
            info = psycopg.conninfo.make_conninfo(ADMIN_DSN, dbname=NAME, user=NAME, password="test")
            with psycopg.connect(info, autocommit=True) as conn:
                actonce.install(conn)
            yield info
        finally:
            admin.execute(f"DROP DATABASE {NAME} WITH (FORCE)")
            admin.execute(f"DROP ROLE {NAME}")


@pytest.fixture
def empty_dsn(dsn):
    """A database of its own, without the tables."""
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {NAME}_empty OWNER {NAME}")
        try:
            yield psycopg.conninfo.make_conninfo(dsn, dbname=f"{NAME}_empty")
        finally:
            admin.execute(f"DROP DATABASE {NAME}_empty WITH (FORCE)")


@pytest.fixture
def conn(dsn):
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM actonce.jobs")
        yield conn


@pytest.fixture
def start(dsn):
    """Start workers with short leases, and close them at the end."""
    workers = []

    def start(handler, **options) -> actonce.Worker:
        workers.append(actonce.Worker(dsn, handler, **{"lease_seconds": 0.3, "tries": 3, **options}))
        return workers[-1]

    yield start
    for worker in workers:
        worker.conn.close()


@pytest.fixture
def finish(conn, start):
    """Work on a job until it is over. A worker that was killed is replaced by a new one."""

    def finish(job_id, handler, *, seconds=20, **options) -> dict:
        worker = start(handler, **options)
        deadline = time.monotonic() + seconds
        while (job := actonce.show(conn, job_id))["status"] in ("QUEUED", "RUNNING"):
            assert time.monotonic() < deadline, actonce.history(conn, job_id)
            try:
                worker.run_once()
            except Killed:
                worker.conn.close()
                worker = start(handler, **options)
            time.sleep(0.01)
        return job

    return finish
