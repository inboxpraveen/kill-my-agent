import socket
import threading
from collections import Counter
from contextlib import contextmanager

import actonce


class Killed(BaseException):
    """What a kill looks like from inside: nothing after it runs."""


class Provider:
    """Moves money, and remembers how often. With keys, the same key pays once."""

    def __init__(self, has_keys: bool):
        self.has_keys = has_keys
        self.paid = []  # one key for every payment
        self.sends = Counter()
        self.trouble = []  # what happens to the next calls, in order

    def pay(self, action: actonce.Action) -> dict:
        self.sends[action.key] += 1
        self._trouble("before")
        if not (self.has_keys and action.key in self.paid):
            self.paid.append(action.key)
        self._trouble("after")
        return {"receipt": action.key, "request": action.request}

    def find(self, action: actonce.Action) -> dict | None:
        self._trouble("before")
        return {"receipt": action.key, "request": action.request} if action.key in self.paid else None

    def _trouble(self, moment: str) -> None:
        if self.trouble and self.trouble[0][0] == moment:
            raise self.trouble.pop(0)[1]


@contextmanager
def firewall(host: str, port: int):
    """Passes connections on to there. After `forget`, the ones it knows stay open, and nothing gets through."""
    server = socket.create_server(("127.0.0.1", 0))
    forgotten, pairs = set(), []

    def forward(source, target, number):
        try:
            while data := source.recv(65536):
                if number not in forgotten:
                    target.sendall(data)
        except OSError:
            pass
        if number not in forgotten:
            target.close()

    def accept():
        try:
            while True:
                pair = server.accept()[0], socket.create_connection((host, port))
                pairs.append(pair)
                for ends in (pair, pair[::-1]):
                    threading.Thread(target=forward, args=(*ends, len(pairs)), daemon=True).start()
        except OSError:
            pass

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield server.getsockname()[1], lambda: forgotten.update(range(1, len(pairs) + 1))
    finally:
        server.close()
        for pair in pairs:
            for end in pair:
                end.close()
