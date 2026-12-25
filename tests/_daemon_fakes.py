"""A stand-in listener on a palace daemon's recorded port, for client tests."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from mempalace import server_registry


class DaemonListener:
    """Answers whatever a daemon client sends, and records what it was handed.

    ``caught`` holds ``(client_address, Authorization)`` per request. With
    ``proof_key`` it answers the proof challenge with that key, under
    ``context``. ``post_status`` is the status every POST gets; with
    ``drop_post`` a POST is read and the connection closed without a reply.
    ``get_payload`` is the JSON every GET answers with. ``posted`` holds the
    JSON body of each POST.
    """

    def __init__(
        self,
        *,
        proof_key=None,
        context=None,
        post_status=200,
        drop_post=False,
        get_payload=None,
    ):
        caught = self.caught = []
        posted = self.posted = []
        if get_payload is None:
            get_payload = {"ok": True, "job": {"id": "x", "state": "succeeded"}}

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _reply(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                if proof_key is not None and "nonce=" in self.path:
                    nonce = self.path.split("nonce=", 1)[1]
                    proof = server_registry.listener_proof(
                        proof_key,
                        nonce,
                        self.connection.getsockname(),
                        context=context or server_registry.DAEMON_PROOF_CONTEXT,
                    )
                    self.send_header(server_registry.LISTENER_PROOF_HEADER, proof)
                self.end_headers()
                self.wfile.write(body)

            def _record(self):
                caught.append((self.client_address, self.headers.get("Authorization")))
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length else b""

            def do_GET(self):
                self._record()
                # A proof reply must stay small: clients refuse a long one.
                self._reply(200, {"ok": True} if "nonce=" in self.path else get_payload)

            def do_POST(self):
                raw = self._record()
                try:
                    posted.append(json.loads(raw) if raw else None)
                except ValueError:
                    posted.append(raw)
                if drop_post:
                    self.close_connection = True
                    return
                if post_status >= 300:
                    self._reply(post_status, {"error": "rejected by the fake daemon"})
                else:
                    self._reply(post_status, {"job": {"id": "x", "state": "queued"}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def tokens(self):
        return [auth for _address, auth in self.caught]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
