"""Hostile requests over real HTTP. None may crash the server or tie up a worker."""

import json
import urllib.error
import urllib.request
from http.client import HTTPConnection
from urllib.parse import urlsplit

import pytest

from tests.conftest import drain, of, serving, wait_for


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
    scripted('{"order_id": "\\ud800"}'),
    scripted('{"amount_cents": 1e400}'),
    scripted('{"order_id": "' + "x" * 5000 + '"}'),
    scripted('{"order_id": ' + "[" * 90000 + "]" * 90000 + "}"),
    scripted('{"amount_cents": ' + "9" * 5000 + "}"),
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
        status, answer = send(f"{url}/api/runs", {"shop": "sunny", "message": character * 2000})
        assert status == 201
        drain(worker)
        assert wait_for(answer["run_id"], "PAID")["tokens"] < 10_000
