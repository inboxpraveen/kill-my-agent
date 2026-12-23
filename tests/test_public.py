"""The settings that make the arena safe to put on the internet."""

import os
import subprocess
import sys
from dataclasses import replace

import psycopg
import pytest

from agent.config import Config
from agent.worker import Worker
from api import app as api
from api import visitors
from api.visitors import RateLimit, address
from db.migrate import FILES, migrate, set_password
from tests.conftest import ADMIN_DSN, drain, dsn, serving, submit
from tests.test_api import send
from tests.test_bad_neighbours import completion, fake_server

KEY = "a-test-key-that-is-long-enough"
RUN = {"shop": "sunny", "message": "hi"}
MOST = visitors.WRITES[0][1]  # new runs a minute


def visit(url, path="/api/runs", body=RUN, came_from="203.0.113.1", **headers):
    return send(url + path, body, {"X-Forwarded-For": came_from, **headers})[0]


@pytest.fixture
def public(database):
    with serving("api.app", KMA_PUBLIC="1", KMA_OPERATOR_KEY=KEY) as url:
        yield url


@pytest.mark.parametrize("key", ["", "short"])
def test_it_refuses_to_go_public_without_a_real_key(key):
    done = subprocess.run(
        [sys.executable, "-c", "import api.app"], check=False, capture_output=True, text=True,
        env={**os.environ, "KMA_PUBLIC": "1", "KMA_OPERATOR_KEY": key},
    )
    assert done.returncode != 0 and "KMA_OPERATOR_KEY" in done.stderr


def test_one_visitor_cannot_flood_it_or_hide_behind_made_up_addresses(public):
    answers = [visit(public, came_from=f"198.51.100.{i}, 203.0.113.1") for i in range(MOST + 5)]
    if answers.count(429) == 0:  # a new minute began halfway through
        answers = [visit(public, came_from=f"198.51.100.{i}, 203.0.113.1") for i in range(MOST + 5)]
    assert answers.count(429) >= 1 and answers[0] == 201
    assert visit(public, came_from="203.0.113.2") == 201  # others aren't affected
    assert visit(public, body=None) == 200  # and neither is reading
    assert visit(public, Authorization=f"Bearer {KEY}") == 201


def test_a_full_queue_turns_new_runs_away(public, admin):
    for _ in range(api.MAX_WAITING):
        submit()
    assert visit(public) == 503
    admin.execute("UPDATE core.runs SET status = 'DECLINED' WHERE status = 'QUEUED'")
    assert visit(public) == 201


def test_a_patient_visitor_runs_into_the_daily_limit(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(visitors.time, "monotonic", lambda: clock[0])
    limit = RateLimit()

    def visitor(address, method="POST"):
        return type("Request", (), {"method": method, "headers": {"x-forwarded-for": address}})

    def runs_in_a_day(address):
        accepted = 0
        for _ in range(24 * 60 - 1):
            accepted += sum(limit.allows(visitor(address)) for _ in range(12))
            clock[0] += 60
        return accepted

    assert runs_in_a_day("203.0.113.1") == visitors.WRITES[1][1]
    assert not limit.allows(visitor("203.0.113.1"))
    assert limit.allows(visitor("203.0.113.2")) and limit.allows(visitor("203.0.113.1", "GET"))
    clock[0] += 60  # the next day
    assert limit.allows(visitor("203.0.113.1"))


def test_a_full_disk_is_never_reached(database):
    with serving("api.app", KMA_PUBLIC="1", KMA_OPERATOR_KEY=KEY, KMA_MAX_DATABASE_GB="0.001") as url:
        assert visit(url) == 503
        assert visit(url, body=None) == 200  # what is there can still be read


@pytest.mark.parametrize("header, expected", [
    ("203.0.113.9", "203.0.113.9"),
    ("1.1.1.1, 203.0.113.9", "203.0.113.9"),
    ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"),
    ("::ffff:203.0.113.9", "203.0.113.9"),
    ("nonsense", "unknown"),
    ("", "unknown"),
])
def test_visitor_addresses(header, expected):
    assert address(type("Request", (), {"headers": {"x-forwarded-for": header}})) == expected


def test_all_runs_together_stay_within_the_daily_tokens(provider, admin):
    admin.execute("DELETE FROM core.model_calls")
    asked = []

    def answer(*_):
        asked.append(1)
        return completion(("decline_request", {"reason": "No."}))

    with fake_server(answer) as url:
        worker = Worker(replace(Config.from_env(), model_url=url, daily_tokens=9000), "thrifty")
        # Neither the stand-in nor a visitor who is the model costs anything.
        free = Worker(Config.from_env(), "free")
        played = [submit() for _ in range(20)] + [submit(script=[])]
        drain(free)
        free.conn.close()
        runs = [submit() for _ in range(40)]
        drain(worker)
        worker.conn.close()
    ends = [api.show_run(run_id) for run_id in runs]
    assert ends[0]["status"] == "DECLINED" and ends[-1]["status"] == "NEEDS_HUMAN"
    assert "tokens for today" in str(ends[-1]["trace"])
    used = admin.execute(
        "SELECT sum(coalesce(used_tokens, reserved_tokens)) AS n FROM core.model_calls WHERE run_id <> ALL(%s)", (played,)
    ).fetchone()["n"]
    assert used <= 9000
    assert len(asked) < len(runs)


def test_a_database_from_v0_1_is_upgraded_in_place():
    name = f"kma_upgrade_{os.getpid()}"
    with psycopg.connect(ADMIN_DSN, autocommit=True) as server:
        server.execute(f"CREATE DATABASE {name}")
        try:
            with psycopg.connect(ADMIN_DSN, dbname=name, autocommit=True) as conn:
                for path in FILES[:5]:
                    conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO core.orders (id, shop_id, item, paid_cents) VALUES ('OLD', 'sunny', 'x', 1)")
                assert migrate(conn) == [path.name for path in FILES[5:]]
                assert migrate(conn) == []
                assert conn.execute("SELECT count(*) FROM core.orders").fetchone()[0] == 1
        finally:
            server.execute(f"DROP DATABASE {name} WITH (FORCE)")


def test_a_password_can_be_changed():
    role = f"kma_password_{os.getpid()}"
    with psycopg.connect(ADMIN_DSN, autocommit=True) as server:
        server.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'old'")
        try:
            set_password(server, role.removeprefix("kma_"), "new'\\ one")
            with psycopg.connect(ADMIN_DSN, user=role, password="new'\\ one") as conn:
                assert conn.execute("SELECT current_user").fetchone()[0] == role
            with pytest.raises(psycopg.OperationalError):
                psycopg.connect(dsn("api"), user=role, password="old")
        finally:
            server.execute(f"DROP ROLE {role}")
