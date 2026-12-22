"""One HTTP call that is over when its time is up, whatever the other side does."""

import json
import socket
import time
from collections.abc import Callable
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from threading import Timer
from urllib.parse import urlsplit

MAX_ANSWER = 1_000_000


class NoAnswer(Exception):
    """The call failed. The text names the kind of failure and never quotes the request."""


def _hang_up(sock: socket.socket) -> None:
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass  # already closed


def call(
    method: str, url: str, timeout: float, *,
    body: bytes | None = None, headers: dict | None = None, on_sent: Callable[[], None] = lambda: None,
) -> tuple[int, object]:
    """Return the status and the parsed JSON, or None in its place if it isn't JSON.

    Redirects aren't followed, since the headers may hold a key. `on_sent` runs once the
    request is on the wire, before any answer is read.
    """
    deadline = time.monotonic() + timeout
    connection = timer = None
    try:
        parts = urlsplit(url)
        connection_type = HTTPSConnection if parts.scheme == "https" else HTTPConnection
        connection = connection_type(parts.hostname, parts.port, timeout=timeout)
        connection.connect()
        # The socket's own timeout restarts with every byte, so a slow drip never hits it.
        timer = Timer(max(0, deadline - time.monotonic()), _hang_up, [connection.sock])
        timer.daemon = True
        timer.start()
        target = parts.path + (f"?{parts.query}" if parts.query else "")
        connection.request(method, target, body, headers or {})
        on_sent()
        response = connection.getresponse()
        text = response.read(MAX_ANSWER)
    except (OSError, HTTPException, ValueError) as error:
        raise NoAnswer(type(error).__name__) from error
    finally:
        if timer:
            timer.cancel()
        if connection:
            connection.close()
    try:
        return response.status, json.loads(text)
    except (ValueError, RecursionError):
        return response.status, None
