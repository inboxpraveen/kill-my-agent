"""postmortems/005-silent-database.md"""

import socket
import threading
from contextlib import contextmanager
from socketserver import BaseRequestHandler, ThreadingTCPServer

import pytest

from tests.conftest import SERVER, background, dsn, submit


@contextmanager
def going_silent(word: bytes):
    """Passes everything on to Postgres, until a query holds this word. That one never gets an answer."""

    class Handler(BaseRequestHandler):
        def handle(self):
            host, port = SERVER.split(":")
            with socket.create_connection((host, int(port))) as upstream:
                threading.Thread(target=self.answers, args=(upstream,), daemon=True).start()
                try:
                    while data := self.request.recv(65536):
                        if word in data:
                            threading.Event().wait()
                        upstream.sendall(data)
                except OSError:
                    pass

        def answers(self, upstream):
            try:
                while data := upstream.recv(65536):
                    self.request.sendall(data)
            except OSError:
                pass

    server = ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.block_on_close = False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.mark.parametrize("program, login, word, patience", [
    ("chaos.supervisor", "chaos", b"chaos.plans", "KMA_QUIET_SECONDS"),
    ("referee.main", "referee", b"referee.last_check", "KMA_SWEEP_SECONDS"),
])
def test_a_program_that_hangs_on_the_database_gives_up(provider, program, login, word, patience):
    """Docker then starts it again, with a connection that works."""
    submit()
    with going_silent(word) as address:
        settings = {f"KMA_{login.upper()}_DSN": dsn(login).replace(SERVER, address), patience: "2"}
        with background(program, **settings) as process:
            assert process.wait(timeout=20) == 1
