"""Runs the payment provider on whatever port the system hands out, and prints it."""

import socket

import uvicorn

from provider.app import app

if __name__ == "__main__":
    listener = socket.create_server(("127.0.0.1", 0))
    print(listener.getsockname()[1], flush=True)
    uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[listener])
