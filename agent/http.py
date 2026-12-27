"""One HTTP call that is over when its time is up, whatever the other side does."""

import json
import socket
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from threading import Timer
from urllib.parse import urlsplit

MAX_ANSWER = 1_000_000


class NoAnswer(Exception):
    """The call failed. The text names the kind of failure and never quotes the request."""

    sent = False  # True if the other side may have received something


def _hang_up(sock: socket.socket) -> None:
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass  # already closed


def call(method: str, url: str, timeout: float, **options) -> tuple[int, object]:
    """Like exchange(), but return the status and the parsed JSON, or None in its place if it isn't JSON."""
    status, _, body = exchange(method, url, timeout, **options)
    return status, parse(body)


def parse(body: bytes) -> object:
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        return None


def exchange(
    method: str, url: str, timeout: float, *,
    body: bytes | None = None, headers: dict | None = None, on_sent: Callable[[], None] = lambda: None,
) -> tuple[int, Message, bytes]:
    """Return the status, the headers and the body.

    Redirects aren't followed, since the headers may hold a key. `on_sent` runs once the
    request is on the wire, before any answer is read.
    """
    deadline = time.monotonic() + timeout
    connection = timer = None
    sent = False
    connecting = ThreadPoolExecutor(1)
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("not a web address")
        connection_type = HTTPSConnection if parts.scheme == "https" else HTTPConnection
        connection = connection_type(parts.hostname, parts.port, timeout=timeout)
        # In a thread, because nothing interrupts a slow DNS lookup or a host with many dead addresses.
        # Nothing has been sent at that point, so it does no harm if the thread carries on for a while.
        connecting.submit(connection.connect).result(timeout)
        # The socket's own timeout restarts with every byte, so a slow drip never hits it.
        timer = Timer(max(0, deadline - time.monotonic()), _hang_up, [connection.sock])
        timer.daemon = True
        timer.start()
        target = parts.path + (f"?{parts.query}" if parts.query else "")
        sent = True
        connection.request(method, target, body, headers or {})
        on_sent()
        response = connection.getresponse()
        text = bytearray()
        # In parts, because read(MAX_ANSWER) reads for as long as data comes if a chunk claims a size of -1.
        while len(text) < MAX_ANSWER and (part := response.read1(65536)):
            text += part
    except (OSError, HTTPException, ValueError) as error:
        failure = NoAnswer(type(error).__name__)
        failure.sent = sent
        raise failure from error
    finally:
        connecting.shutdown(wait=False)
        if timer:
            timer.cancel()
        if connection:
            connection.close()
    return response.status, response.headers, bytes(text)
