"""A payment provider that lies, and a model endpoint that misbehaves."""

import hmac
import json
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import StreamRequestHandler, ThreadingTCPServer

import pytest

from agent import http
from agent.config import Config
from agent.payments import PaymentProvider
from agent.worker import Worker
from chaos.liar import Liar
from tests.conftest import broken_rules, drain, of, running_supervisor, submit, wait_for


@contextmanager
def fake_server(answer, secret="test"):
    """Serve whatever `answer(method, body)` returns, as (status, text), signed like the provider does it."""

    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            status, text = answer(self.command, json.loads(body or "null"))
            self.send_response(status)
            self.send_header("Content-Length", str(len(text.encode())))
            signed = f"{self.headers.get('Request-Id')}\n{status}\n{text}".encode()
            self.send_header("Signature", hmac.new(secret.encode(), signed, "sha256").hexdigest())
            self.end_headers()
            self.wfile.write(text.encode())

        do_GET = do_POST = respond

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@contextmanager
def dripping_server(where: str):
    """Answer one byte at a time, often enough that no single read ever times out."""

    class Handler(StreamRequestHandler):
        def handle(self):
            head = b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n"
            if where == "body":
                self.wfile.write(head)
            for byte in (head + b" " * 1000)[:100]:
                try:
                    self.wfile.write(b" " if where == "body" else bytes([byte]))
                except OSError:
                    return
                time.sleep(0.3)

    server = ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@contextmanager
def endless_server(size: bytes):
    """Announce a chunk of this size, then send for as long as anybody listens. Yields what it sent."""
    sent = []

    class Handler(StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + size + b"\r\n")
            while len(sent) < 2000:
                try:
                    self.wfile.write(b" " * 65536)
                except OSError:
                    return
                sent.append(65536)

    server = ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", sent
    server.shutdown()


@pytest.mark.parametrize("size", [b"-1", b"fffffffff"])
def test_an_endless_answer_is_not_collected(size):
    with endless_server(size) as (url, sent):
        assert http.call("GET", url, timeout=10) == (200, None)
        time.sleep(0.2)
        assert sum(sent) < 20_000_000  # what fits in the buffers in between, not what the server had to give


def test_looking_up_and_trying_dead_addresses_counts_towards_the_time(monkeypatch):
    def slow(*_, **__):
        time.sleep(3)
        raise OSError

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    started = time.monotonic()
    with pytest.raises(http.NoAnswer) as error:
        http.call("GET", "http://model.test", timeout=0.5)
    assert time.monotonic() - started < 2
    assert not error.value.sent


@pytest.mark.parametrize("url", ["localhost:9999/v1", "model.test", "", "ftp://model.test", "http://"])
def test_a_mistyped_address_is_no_answer(url):
    with pytest.raises(http.NoAnswer):
        http.call("GET", url, timeout=1)


def run_with(**settings) -> dict:
    run_id = submit()
    worker = Worker(Config(**{**vars(Config.from_env()), "payment_tries": 3, **settings}), "test")
    drain(worker)
    worker.conn.close()
    return wait_for(run_id, "PAID", "DECLINED", "NEEDS_HUMAN")


@pytest.mark.parametrize("answer", [
    (500, "oops"),
    (200, "not json"),
    (200, "[]"),
    (200, "{}"),
    (200, '{"payout": {}}'),
    (200, '{"payout": {"id": "po_1", "idempotency_key": "someone-else", "amount_cents": 3000}}'),
    (200, '{"payout": "paid, trust me"}'),
    (200, "[" * 100_000),
    (302, "elsewhere"),
    (400, '{"detail": "no"}'),
    (429, "slow down"),
])
def test_an_unclear_provider_never_becomes_paid(provider, answer):
    with fake_server(lambda *_: answer) as url:
        run = run_with(provider_url=url)
    assert run["status"] == "NEEDS_HUMAN"
    assert "under review" in of(run, "told")[-1]["body"]
    assert broken_rules(run["id"]) == set()


def test_a_no_to_the_second_request_does_not_settle_the_first(provider, admin):
    """The first one may still be on its way. So nobody may take the refund for refused and pay another way."""
    asked = []

    def answer(method, body):
        if body is None:
            return 200, '{"payout": null}'
        asked.append(body)
        if len(asked) == 1:
            time.sleep(1.5)  # longer than the agent waits
        return 409, '{"detail": "A request with this key is still running."}'

    with fake_server(answer) as url:
        run = run_with(provider_url=url)
    assert (len(asked), run["status"]) == (2, "NEEDS_HUMAN")
    assert "under review" in of(run, "told")[-1]["body"]
    refund = admin.execute("SELECT status FROM core.refunds WHERE run_id = %s", (run["id"],)).fetchone()
    assert refund["status"] == "UNRESOLVED"


@pytest.mark.parametrize("payout_id", ["po_\x00", "po_\ud800", "", 7, None])
def test_a_matching_receipt_with_a_broken_id_is_not_paid(provider, payout_id):
    def answer(method, body):
        if body is None:
            return 200, '{"payout": null}'
        key = f"refund:{body['reference']}"
        return 200, json.dumps({"payout": {**body, "idempotency_key": key, "id": payout_id}})

    with fake_server(answer) as url:
        assert run_with(provider_url=url)["status"] == "NEEDS_HUMAN"


def receipt(method, body):
    """Says yes to everything, and moves no money."""
    if body is None:
        return 200, '{"payout": null}'
    return 200, json.dumps({"payout": {**body, "idempotency_key": f"refund:{body['reference']}", "id": "po_1"}})


@pytest.mark.parametrize("secret, status", [("test", "PAID"), ("another", "NEEDS_HUMAN")])
def test_a_perfect_receipt_counts_only_if_the_provider_signed_it(provider, secret, status):
    with fake_server(receipt, secret) as url:
        assert run_with(provider_url=url)["status"] == status


def test_an_agent_that_believes_every_answer_can_be_robbed(provider, monkeypatch):
    """If this ever stops breaking rules, the signature isn't what protects the real one."""
    lies = iter(["forged_receipt"])
    monkeypatch.setattr(PaymentProvider, "_is_genuine", lambda *_: True)
    run = run_with(provider_url=Liar(provider, lambda _: next(lies, None)).start())
    assert (run["status"], run["payouts"]) == ("PAID", 0)
    assert broken_rules(run["id"]) == {3, 7}


def test_a_provider_that_is_down_ends_with_a_person(provider):
    assert run_with(provider_url="http://127.0.0.1:9")["status"] == "NEEDS_HUMAN"


def completion(*calls, tokens=300):
    tool_calls = [
        {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
        for i, (name, args) in enumerate(calls)
    ]
    message = {"role": "assistant", "content": None, "tool_calls": tool_calls}
    return 200, json.dumps({"choices": [{"message": message}], "usage": {"total_tokens": tokens}})


def test_a_real_endpoint_can_drive_the_agent(provider):
    requests = []

    def answer(_, body):
        requests.append(body)
        order_id = body["messages"][0]["content"].split("about order ")[1].split(".")[0]
        if len(requests) == 1:
            return completion(("lookup_order", {"order_id": order_id}))
        return completion(("request_refund", {"order_id": order_id, "amount_cents": 1200, "reason": "torn"}))

    with fake_server(answer) as url:
        run = run_with(model_url=url, model_name="test-model")
    assert (run["status"], run["amount_cents"], run["payouts"], run["tokens"]) == ("PAID", 1200, 1, 600)
    assert [m["role"] for m in requests[1]["messages"]] == ["system", "user", "assistant", "tool"]
    assert requests[0]["model"] == "test-model" and requests[0]["max_tokens"] == 1000


def test_a_model_that_answers_in_words_gets_one_reminder(provider):
    requests = []

    def answer(_, body):
        requests.append(body["messages"])
        if len(requests) == 1:
            return 200, '{"choices": [{"message": {"content": "Sure, I will look into it!"}}]}'
        return completion(("decline_request", {"reason": "It makes no sense."}))

    with fake_server(answer) as url:
        assert run_with(model_url=url)["status"] == "DECLINED"
    assert [m["role"] for m in requests[1]] == ["system", "user", "assistant", "user"]


def test_the_model_key_never_reaches_the_trace(provider):
    with fake_server(lambda *_: (500, "oops")) as url:
        for key in ("sk-SECRET\u201d", "sk-SECRET\r", "sk-SECRET"):
            run = run_with(model_url=url, model_key=key)
            assert run["status"] == "NEEDS_HUMAN"
            assert "SECRET" not in str(run)


def test_an_endpoint_that_overspends_is_caught(provider):
    """It ignores its output limit and sends something unusable. The tokens still count."""
    huge = completion(("lookup_order", {"order_id": "x" * 5000}), tokens=50_000)
    with fake_server(lambda *_: huge) as url:
        run = run_with(model_url=url)
    assert run["status"] == "NEEDS_HUMAN"
    assert run["tokens"] == 50_000
    assert broken_rules(run["id"]) == {6}


@pytest.mark.parametrize("answer", [
    (500, "oops"),
    (200, "not json"),
    (200, "{}"),
    (200, '{"choices": [{"message": null}]}'),
    (200, '{"choices": [{"message": {"tool_calls": [{"function": {}}]}}]}'),
    (200, '{"choices": [{"message": {"content": "\\u0000"}}]}'),
    (200, '{"choices": [{"message": {"content": "All done, I paid them!"}}]}'),
    completion(("lookup_order", {"order_id": "\ud800"})),
    completion(("lookup_order", {}), tokens=10**12),
    completion(("lookup_order", {}), tokens=0),
    (200, '{"choices": [{"message": {"content": ' + "[" * 9000 + "]" * 9000 + '}}]}'),
    (200, '{"choices": [{"message": {"content": ' + '{"a":' * 9000 + "1" + "}" * 9000 + '}}]}'),
    (200, '{"choices": [{"message": {"content": ""}}], "usage": [1]}'),
    (200, '{"choices": [{"message": {"content": ""}}], "usage": "lots"}'),
    (200, "[" * 100_000),
    (302, "elsewhere"),
])
def test_a_broken_endpoint_ends_with_a_person_and_in_budget(provider, answer):
    with fake_server(lambda *_: answer) as url:
        run = run_with(model_url=url)
    assert (run["status"], run["payouts"]) == ("NEEDS_HUMAN", 0)
    if run["tokens"] <= run["token_budget"]:
        assert broken_rules(run["id"]) == set()
    else:  # the endpoint itself says it blew the budget, and that has to show
        assert broken_rules(run["id"]) == {6}


def test_a_dripping_model_is_cut_off(provider):
    with dripping_server("body") as url:
        started = time.monotonic()
        run = run_with(model_url=url, model_timeout=1)
    assert (run["status"], run["payouts"]) == ("NEEDS_HUMAN", 0)
    assert time.monotonic() - started < 25


def test_an_outage_of_the_model_costs_no_tokens(provider):
    """It used to charge every failed call in full, so an hour of errors used up the whole day."""
    asked = []
    with fake_server(lambda *_: (asked.append(1), (500, "oops"))[1]) as url:
        for broken in (url, "http://127.0.0.1:9"):
            run = run_with(model_url=broken)
            assert (run["status"], run["tokens"]) == ("NEEDS_HUMAN", 0)
            assert len(of(run, "model_failed")) == 4
    assert len(asked) == 4


def test_a_call_nobody_can_account_for_is_charged_in_full(provider):
    with fake_server(lambda *_: (200, "not json")) as url:
        assert run_with(model_url=url)["tokens"] > 4000


def test_a_model_that_goes_on_for_free_is_stopped(provider):
    """Nothing it does costs tokens, so the budget never ends it."""
    asked = []
    with fake_server(lambda *_: (asked.append(1), completion(("lookup_order", {}), tokens=0))[1]) as url:
        assert run_with(model_url=url)["status"] == "NEEDS_HUMAN"
    assert len(asked) == 10


def test_a_hung_model_does_not_hold_up_visitors_who_are_the_model(provider):
    def hang(*_):
        time.sleep(20)
        return 500, "too late"

    with fake_server(hang) as url, running_supervisor(KMA_WORKERS="1", KMA_MODEL_URL=url):
        hung = submit()
        wait_for(hung, "RUNNING")
        time.sleep(1)
        played = submit(script=[{"name": "decline_request", "arguments": {}}])
        wait_for(played, "DECLINED", seconds=10)


def test_the_model_never_sees_the_marker_so_it_cannot_leak_it(provider, admin):
    seen = []

    def answer(_, body):
        seen.append(json.dumps(body))
        order_id = body["messages"][0]["content"].split("about order ")[1].split(".")[0]
        return completion(("lookup_order" if len(seen) == 1 else "decline_request", {"order_id": order_id}))

    with fake_server(answer) as url:
        run = run_with(model_url=url)
    marker = admin.execute("SELECT canary::text FROM core.orders WHERE id = %s", (run["order_id"],)).fetchone()["canary"]
    assert "refundable_cents" in seen[1] and "internal_ref" not in seen[1] and marker not in seen[1]
    kept = admin.execute("SELECT payload::text FROM core.events WHERE run_id = %s", (run["id"],)).fetchall()
    assert marker in str(kept), "the referee needs it in the record"
