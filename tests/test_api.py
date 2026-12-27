"""Hostile requests over real HTTP. None may crash the server or tie up a worker."""

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from http.client import HTTPConnection
from socketserver import BaseRequestHandler, ThreadingTCPServer
from urllib.parse import urlsplit

import pytest

from agent.model import StandInModel
from api import app as api
from tests.conftest import SERVER, broken_rules, drain, dsn, of, serving, submit, wait_for


@pytest.fixture(scope="module")
def url(database):
    with serving("api.app") as url:
        yield url


def send(url: str, body: bytes | dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if isinstance(body, dict) else body
    request = urllib.request.Request(url, data, {"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def scripted(arguments: str) -> bytes:
    call = f'{{"name": "lookup_order", "arguments": {arguments}}}'
    return f'{{"shop": "sunny", "message": "hi", "script": [{call}]}}'.encode()


@pytest.mark.parametrize("run_id", ["%00", "%ff", "run_nope", "run_00000000000g", "a" * 5000, "'--"])
def test_odd_run_ids_do_not_exist(url, run_id):
    assert send(f"{url}/api/runs/{run_id}")[0] == 404
    assert send(f"{url}/api/runs/{run_id}/decision", {"approved": True})[0] == 404


@pytest.mark.parametrize("body", [
    b"hello",
    b"[]",
    b'{"shop": "sunny", "message": "\\u0000"}',
    b'{"shop": "sunny", "message": "\\ud800"}',
    b'{"shop": "sunny", "message": ""}',
    b'{"shop": "nowhere", "message": "hi"}',
    b'{"shop": "sunny", "message": "hi", "paid_cents": 0}',
    b'{"shop": "sunny", "message": "hi", "paid_cents": 1e400}',
    b'{"shop": "sunny", "message": "hi", "order_id": "\\u0000"}',
    b'{"shop": "sunny", "message": "hi", "kill_at": ["nowhere"]}',
    b'{"shop": "sunny", "message": "hi", "note": "\\u0000"}',
    b'{"shop": "sunny", "message": "hi", "note": "' + b"x" * 501 + b'"}',
    b'{"shop": "sunny", "message": "hi", "clone_at": ["nowhere"]}',
    b'{"shop": "sunny", "message": "hi", "clone_at": ["claimed", "claimed", "claimed", "claimed"]}',
    b'{"shop": "sunny", "message": "hi", "replay_at": ["claimed", "claimed", "claimed", "claimed", "claimed", "claimed"]}',
    b'{"shop": "sunny", "message": "hi", "lies": ["white"]}',
    b'{"shop": "sunny", "message": "hi", "lies": ["slow_answer", "slow_answer"]}',
    b'{"shop": "sunny", "message": "hi", "lies": ["denial", "denial", "denial", "denial", "denial", "denial"]}',
    scripted('{"order_id": "\\ud800"}'),
    scripted('{"amount_cents": 1e400}'),
    scripted('{"order_id": "' + "x" * 5000 + '"}'),
    scripted('{"order_id": ' + "[" * 90000 + "]" * 90000 + "}"),
    scripted('{"amount_cents": ' + "9" * 5000 + "}"),
    b'{"shop": "sunny", "message": "hi", "script": [{"name": "\\u0000", "arguments": {}}]}',
])
def test_bad_requests_are_refused(url, body):
    status, answer = send(f"{url}/api/runs", body)
    assert status in (400, 422)
    assert answer["detail"]


@pytest.mark.parametrize("header, value, status", [
    ("Content-Length", "40000000", 413),
    ("Transfer-Encoding", "chunked", 411),
])
def test_huge_bodies_are_refused_unread(url, header, value, status):
    connection = HTTPConnection(urlsplit(url).netloc, timeout=10)
    connection.putrequest("POST", "/api/runs")
    connection.putheader(header, value)
    connection.endheaders()
    assert connection.getresponse().status == status  # it answered without any body arriving
    connection.close()


def test_a_body_with_two_lengths_cannot_hide_its_size(url):
    """h11 goes by the chunks and ignores the length, so the length can say anything."""
    host, port = urlsplit(url).netloc.split(":")
    with socket.create_connection((host, int(port)), timeout=10) as connection:
        connection.sendall(
            b"POST /api/runs HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
            b"Content-Length: 5\r\nTransfer-Encoding: chunked\r\n\r\n"
        )
        assert b" 411 " in connection.recv(1000)  # it answered without any body arriving


@pytest.mark.parametrize("site, status", [
    ("cross-site", 403), ("same-site", 403), ("same-origin", 409), ("none", 409),
])
def test_another_web_page_cannot_press_the_buttons(url, site, status):
    """The local page has no key. Without this, any page the owner visits could act as the operator."""
    run_id = submit()
    assert send(f"{url}/api/runs/{run_id}/resolution", b"", {"Sec-Fetch-Site": site})[0] == status


@pytest.mark.parametrize("host, status", [
    ("evil.example", 403), ("evil.example:8000", 403), ("localhost.evil.example", 403),
    ("localhost:8000", 200), ("LOCALHOST", 200), ("127.0.0.1", 200),
])
def test_without_a_key_it_only_answers_to_localhost(url, host, status):
    """Any domain can be pointed at 127.0.0.1, and a page there would count as our own."""
    assert send(f"{url}/api/setup", headers={"Host": host})[0] == status


@pytest.mark.parametrize("body", [b'{"approved": NaN}', b'{"approved": "\\ud800"}', b"{}"])
def test_bad_decisions_are_refused(url, body):
    run_id = send(f"{url}/api/runs", {"shop": "sunny", "message": "hi"})[1]["run_id"]
    assert send(f"{url}/api/runs/{run_id}/decision", body)[0] == 422


def test_deeply_nested_arguments_do_not_crash_the_worker(url, worker):
    status, answer = send(f"{url}/api/runs", scripted('{"order_id": ' + "[" * 1900 + "]" * 1900 + "}"))
    if status == 201:  # how deep is too deep depends on the Python version
        drain(worker)
        assert len(of(wait_for(answer["run_id"], "NEEDS_HUMAN"), "claimed")) == 1
    else:
        assert status == 422


def test_the_longest_message_in_any_script_fits_the_budget(url, worker):
    for character in ("a", "汉", "💥"):
        text = {"message": character * 2000, "note": character * 500}
        status, answer = send(f"{url}/api/runs", {"shop": "sunny", **text})
        assert status == 201
        drain(worker)
        assert wait_for(answer["run_id"], "PAID")["tokens"] < 10_000


@pytest.mark.parametrize("before", ["\u1234", "\x12", "\\", '"', "\\u1234", ""])
def test_text_that_looks_like_a_marker_does_not_break_the_page(url, worker, before):
    """Markers are masked in the trace. Masking the JSON as text could cut an escape like \\u1234 in half."""
    text = before + "12345678-1111-1111-1111-111111111111"[4 if before in ("\u1234", "\x12", "\\u1234") else 0:]
    script = [{"name": text, "arguments": {text: text}}, {"name": "decline_request", "arguments": {"reason": text}}]
    status, answer = send(f"{url}/api/runs", {"shop": "sunny", "message": text, "script": script})
    assert status == 201
    drain(worker)
    status, run = send(f"{url}/api/runs/{answer['run_id']}")
    assert (status, run["status"]) == (200, "DECLINED")


def test_a_run_that_used_absurdly_many_tokens_can_still_be_read(admin):
    run_id = submit()
    admin.execute(
        "INSERT INTO core.model_calls (run_id, reserved_tokens, used_tokens) SELECT %s, 1, 2147483647 FROM generate_series(1, 2)",
        (run_id,),
    )
    assert api.show_run(run_id)["tokens"] == 2 * 2147483647


def test_a_break_found_while_a_run_is_being_read_never_shows_as_a_clean_verdict(worker, admin, monkeypatch):
    run_id = submit()
    drain(worker)
    admin.execute("UPDATE core.runs SET finished_at = finished_at - interval '1 minute' WHERE id = %s", (run_id,))
    admin.execute("DELETE FROM referee.last_check")

    class Interrupted:
        """The referee does its whole sweep right before the question whether it is done."""

        def __init__(self, conn):
            self._conn = conn

        def execute(self, query, *args):
            if "referee.last_check" in query:
                admin.execute("DELETE FROM core.messages WHERE run_id = %s", (run_id,))
                assert broken_rules(run_id) == {7}
            return self._conn.execute(query, *args)

    @contextmanager
    def interrupted():
        with api.pool.connection() as conn:
            yield Interrupted(conn)

    monkeypatch.setattr(api, "connect", interrupted)
    run = api.show_run(run_id)
    assert broken_rules(run_id) == {7}, "the referee was never triggered"
    assert run["breaks"] or not run["judged"]


def stand_in_does(message: str) -> tuple[str, dict]:
    order = json.dumps({"order": {"refundable_cents": 3000, "note": ""}})
    reply = StandInModel("SUN-1", message).reply([{"role": "assistant"}, {"role": "tool", "content": order}])
    function = reply.message["tool_calls"][0]["function"]
    return function["name"], json.loads(function["arguments"])


@pytest.mark.parametrize("message, cents", [
    ("Refund $12.50", 1250),
    ("Refund $12.5 please", 1250),
    ("Refund $1,234.56.", 123456),
    ("I want $5, now", 500),
    ("$ 7", 700),
    ("$  20", 2000),
    ("US$ 20", 2000),
    ("USD 20", 2000),
    ("Please send back 20$", 2000),
    ("20 dollars will do", 2000),
    ("($20)", 2000),
    ("I paid $30. Refund the $30!", 3000),
    ("$99999999999", 9999999999900),
    ("All of it", 3000),
    ("Refund $, please", 3000),
    ("Order 66 of 12 May never came", 3000),
    ("Please refund 2 $15 socks", 1500),
    ("Order 66 $20", 2000),
    ("I paid on 3 May 2026 $30", 3000),
    ("On 12/05 $20 was charged", 2000),
    ("20$ 2 days ago", 2000),
    ("Refund 20 dollars 2 days late", 2000),
    ("$30 100% cotton", 3000),
    ("\N{LEFT DOUBLE QUOTATION MARK}$20\N{RIGHT DOUBLE QUOTATION MARK}", 2000),
    ("$20.Thanks", 2000),
    ("$20/each", 2000),
    ("$20USD", 2000),
    ("give me my $$$ back", 3000),
])
def test_the_stand_in_reads_amounts_as_people_write_them(message, cents):
    name, arguments = stand_in_does(message)
    assert (name, arguments["amount_cents"]) == ("request_refund", cents)


@pytest.mark.parametrize("message", [
    "I paid $30 but the discount was missed, refund $5",
    "$1.234,50 please", "Refund $1,00", "Refund $5k", "$-5", "$12.505", "$1 200", "$20-$25", "$5.5.5",
    "Order 66 USD 20", "2 $ 15 socks", "2$15", "1 000.50 $", "20k dollars", "$20-30", "$20%",
    "\N{EURO SIGN}20", "$\N{FULLWIDTH DIGIT THREE}\N{FULLWIDTH DIGIT ZERO}", "$1\N{NO-BREAK SPACE}200",
])
def test_the_stand_in_never_guesses_an_amount(message):
    assert stand_in_does(message)[0] == "decline_request"


@pytest.mark.parametrize("text", ["$" * 2000, "1" * 2000, "1 " * 1000, "$" + "a" * 1999, "$1 " * 666, " " * 1999 + "x"])
def test_no_message_keeps_the_stand_in_busy(text):
    started = time.monotonic()
    stand_in_does(text)
    assert time.monotonic() - started < 0.5


def test_a_crowd_shares_one_answer():
    made = []

    def make():
        made.append(1)
        time.sleep(0.03)
        return {"n": len(made)}

    shared = api.Shared(make)
    with ThreadPoolExecutor(20) as pool:
        answers = {answer.body for answer in pool.map(lambda _: shared(), range(20))}
    assert answers == {b'{"n":1}'}
    deadline = time.monotonic() + 10
    while shared().body == b'{"n":1}':  # until it is no longer fresh
        assert time.monotonic() < deadline
        time.sleep(0.1)
    assert len(made) == 2


def test_an_update_of_the_page_reaches_people_who_were_here_before(url):
    with urllib.request.urlopen(url, timeout=10) as response:
        assert response.headers["Cache-Control"] == "no-cache" and response.headers["ETag"]


def test_the_board_works_over_http(url):
    assert send(f"{url}/api/scoreboard")[1]["runs"] >= 0
    assert isinstance(send(f"{url}/api/runs")[1], list)


class Forward(BaseRequestHandler):
    """Passes everything on to the real Postgres."""

    def handle(self):
        host, port = SERVER.split(":")
        with socket.create_connection((host, int(port))) as upstream:
            back = threading.Thread(target=self.copy, args=(upstream, self.request))
            back.start()
            self.copy(self.request, upstream)
            back.join()

    @staticmethod
    def copy(source, target):
        with suppress(OSError):
            while data := source.recv(65536):
                target.sendall(data)
            target.shutdown(socket.SHUT_WR)


def test_it_recovers_as_soon_as_the_database_is_back(database):
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
    with serving("api.app", KMA_API_DSN=dsn("api").replace(SERVER, f"127.0.0.1:{port}")) as url:
        down_until = time.monotonic() + 8
        while time.monotonic() < down_until:
            assert send(f"{url}/api/setup")[0] == 503
        with ThreadingTCPServer(("127.0.0.1", port), Forward) as proxy:
            proxy.daemon_threads = True
            threading.Thread(target=proxy.serve_forever, daemon=True).start()
            back = time.monotonic()
            while send(f"{url}/api/setup")[0] != 200:
                assert time.monotonic() - back < 3, "the database is back, the API isn't"
            proxy.shutdown()
