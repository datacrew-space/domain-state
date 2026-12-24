"""A key server a test can make misbehave: answer, never answer, trickle, fail, or send too much."""

from __future__ import annotations

import json
import socketserver
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server: KeyServer = self.server  # type: ignore[assignment]
        with server.lock:
            server.connections += 1
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            data += chunk
        mode = server.mode
        try:
            if mode == "hang":
                server.release.wait(60)
            elif mode == "trickle":
                self.request.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100000\r\n\r\n"
                )
                while not server.release.wait(0.1):
                    self.request.sendall(b" ")
            elif mode == "error":
                self.request.sendall(b"HTTP/1.1 500 Oops\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            else:
                body = b" " * 200_000 if mode == "huge" else json.dumps(server.jwks).encode()
                head = f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                self.request.sendall(head.encode() + b"Connection: close\r\n\r\n" + body)
        except OSError:
            return  # the client gave up: that is the point of the deadline


class KeyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, jwks: dict) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.jwks = jwks
        self.mode = "ok"
        self.connections = 0
        self.lock = threading.Lock()
        self.release = threading.Event()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/jwks"


@contextmanager
def key_server(jwks: dict) -> Iterator[KeyServer]:
    server = KeyServer(jwks)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        thread.join(5)
        time.sleep(0)
