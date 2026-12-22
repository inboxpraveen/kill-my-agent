"""Runs one of the apps on whatever port the system hands out, and prints it.

python -m tests.serve provider.app
"""

import asyncio
import socket
import sys
from importlib import import_module

import uvicorn

if __name__ == "__main__":
    server = uvicorn.Server(uvicorn.Config(import_module(sys.argv[1]).app, log_level="warning"))
    listener = socket.create_server(("127.0.0.1", 0))
    print(listener.getsockname()[1], flush=True)
    # The default loop on Windows stops listening if a client is killed while connecting,
    # which these tests do all the time.
    asyncio.run(server.serve(sockets=[listener]), loop_factory=asyncio.SelectorEventLoop)
