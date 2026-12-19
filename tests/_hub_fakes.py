"""Fake hubs that prove who they are the way ``mempalace serve`` does.

A local client sends nothing to a hub until it answers ``/healthz?nonce=`` with
the HMAC of the nonce under the listener key from the hub's serverinfo, on a
connection it keeps open for the request. These helpers give test doubles that
behaviour, so a test exercises the real client path end to end.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from mempalace import server_registry

LISTENER_KEY = "test-listener-key-0123456789abcdef"


def answer_healthz(handler: BaseHTTPRequestHandler, key: str | None = LISTENER_KEY) -> bool:
    """Serve ``/healthz`` with the listener proof. False for any other path.

    The handler must speak HTTP/1.1 (``protocol_version``) so the connection
    stays open for the request the client sends next.
    """
    parts = urlsplit(handler.path)
    if parts.path != "/healthz":
        return False
    nonce = (parse_qs(parts.query).get("nonce") or [""])[0]
    body = b"ok\n"
    handler.send_response(200)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    if key and nonce:
        handler.send_header(
            server_registry.LISTENER_PROOF_HEADER,
            server_registry.listener_proof(key, nonce, handler.connection.getsockname()),
        )
    handler.end_headers()
    handler.wfile.write(body)
    return True


def hub_info(port: int, *, key: str | None = LISTENER_KEY, host: str = "127.0.0.1", **extra):
    """A serverinfo record for a fake hub on ``host:port``."""
    info = {"host": host, "port": port, "scheme": "http", **extra}
    if key:
        info["listener_key"] = key
    return info


class ProvingHub:
    """A minimal hub: proves its identity on ``/healthz`` and answers ``POST /mcp``.

    ``answer(token, body)`` returns ``(status, bytes)``; it records every
    Authorization header in ``tokens`` and every body in ``bodies``.
    """

    def __init__(self, answer=None, *, key: str | None = LISTENER_KEY, host: str = "127.0.0.1"):
        self.key = key
        self.tokens: list = []
        self.bodies: list = []
        self.healthz_hits = 0
        outer = self
        answer = answer or (lambda token, body: (200, b'{"jsonrpc": "2.0", "id": 1, "result": {}}'))

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.healthz_hits += 1
                if not answer_healthz(self, outer.key):
                    self.send_error(404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                outer.tokens.append(self.headers.get("Authorization"))
                outer.bodies.append(body)
                status, reply = answer(self.headers.get("Authorization"), body)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(reply)
                self.close_connection = True

        self.httpd = ThreadingHTTPServer((host, 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def info(self, **extra):
        return hub_info(self.port, key=self.key, **extra)

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
