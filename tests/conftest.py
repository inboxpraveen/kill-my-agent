"""Test setup. Needs the Postgres from compose.yaml: `docker compose up -d db`.

The tests make their own database next to the real one and drop it afterwards.
"""

import os
import subprocess
import sys
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

import psycopg
import pytest
from psycopg.rows import dict_row

ADMIN_DSN = os.environ.get(
    "KMA_TEST_ADMIN_DSN", "postgresql://postgres:postgres@127.0.0.1:5544/postgres"
)
SERVER = urlsplit(ADMIN_DSN).netloc.rpartition("@")[2]
DATABASE = f"kma_test_{os.getpid()}"


def dsn(login: str) -> str:
    return f"postgresql://kma_{login}:{login}@{SERVER}/{DATABASE}"


for login in ("worker", "api", "provider", "chaos", "referee"):
    os.environ[f"KMA_{login.upper()}_DSN"] = dsn(login)
os.environ.update(
    KMA_LEASE_SECONDS="1", KMA_PROVIDER_TIMEOUT="1", KMA_MODEL_URL="", KMA_PROVIDER_SECRET="test", KMA_LATE_SECONDS="2",
    KMA_HANDOVER_SECONDS="10",  # until a second worker has started, on a busy machine
)

from agent.config import Config
from agent.worker import Worker
from api import app as api
from db.migrate import migrate
from referee.main import check_all


@pytest.fixture(scope="session", autouse=True)
def database():
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {DATABASE}")
        try:
            # Logins belong to the whole server, so parallel test runs must take turns.
            admin.execute("SELECT pg_advisory_lock(1)")
            with psycopg.connect(ADMIN_DSN, dbname=DATABASE, autocommit=True) as conn:
                migrate(conn)
            admin.execute("SELECT pg_advisory_unlock(1)")
            yield
        finally:
            admin.execute(f"DROP DATABASE {DATABASE} WITH (FORCE)")


@pytest.fixture(autouse=True)
def empty_queue(database):
    """Retire whatever earlier tests left waiting, so no test works on another one's runs."""
    with psycopg.connect(ADMIN_DSN, dbname=DATABASE) as conn:
        conn.execute("UPDATE core.runs SET status = 'DECLINED' WHERE status IN ('QUEUED', 'RUNNING')")


@pytest.fixture
def admin():
    """A superuser connection that also skips triggers, so tests can fake any kind of damage."""
    with psycopg.connect(ADMIN_DSN, dbname=DATABASE, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("SET session_replication_role = replica")
        yield conn


@contextmanager
def background(*args: str, **env: str):
    process = subprocess.Popen(
        [sys.executable, "-m", *args], env={**os.environ, **env}, stdout=subprocess.PIPE, text=True
    )
    try:
        yield process
    finally:
        process.kill()
        process.wait()


@contextmanager
def running_supervisor(**env: str):
    """Real workers under a real supervisor. None of them outlive the block."""
    with background("chaos.supervisor", **env):
        yield
    with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE datname = %s AND usename = 'kma_worker'",
            (DATABASE,),
        )


@contextmanager
def serving(app: str, **env: str):
    with background("tests.serve", app, **env) as process:
        yield f"http://127.0.0.1:{int(process.stdout.readline())}"


@pytest.fixture(scope="session")
def provider(database):
    with serving("provider.app") as url:
        os.environ["KMA_PROVIDER_URL"] = url
        yield url


@pytest.fixture
def worker(provider):
    worker = Worker(Config.from_env(), "test")
    yield worker
    worker.conn.close()


def submit(message: str = "Please refund my order.", **options) -> str:
    return api.create_run(api.NewRun(shop=options.pop("shop", "sunny"), message=message, **options))["run_id"]


def drain(worker: Worker) -> None:
    """Work until nothing is left, and wait for the runs that this worker put back for a moment."""
    with psycopg.connect(ADMIN_DSN, dbname=DATABASE, autocommit=True) as conn:
        put_back = "SELECT 1 FROM core.runs WHERE status = 'RUNNING' AND lease_owner = %s"
        while worker.run_once() or conn.execute(put_back, (worker.name,)).fetchone():
            time.sleep(0.01)


def wait_for(run_id: str, *statuses: str, kills: int = 0, seconds: float = 30) -> dict:
    """Wait until the run has one of the statuses and at least `kills` kills."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        run = api.show_run(run_id)
        if run["status"] in statuses and len(of(run, "killed")) >= kills:
            return run
        time.sleep(0.1)
    claims = [claim["worker"] for claim in of(run, "claimed")]
    ending = [(step["source"], step["kind"], step["payload"]) for step in run["trace"][-6:]]
    raise AssertionError(f"{run_id} is stuck at {run['status']}, claimed by {claims}, ending {ending}")


def of(run: dict, kind: str) -> list[dict]:
    return [step["payload"] for step in run["trace"] if step["kind"] == kind]


def broken_rules(run_id: str) -> set[int]:
    """Have the referee sweep once, then return the rules this run broke.

    The sweep starts after the last run, so nothing is found just because its turn came. The
    referee has to notice by itself that the run changed.
    """
    with psycopg.connect(dsn("referee"), autocommit=True) as conn:
        check_all(conn, after="run_z")
        rows = conn.execute("SELECT rule FROM referee.breaks WHERE run_id = %s", (run_id,)).fetchall()
    return {rule for rule, in rows}
