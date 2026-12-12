"""A fake push relay: a real HTTP server on 127.0.0.1 that records each request and answers from a script.

    relay = FakeRelay()                  # serves at relay.url (http://127.0.0.1:<port>)
    relay.answer(200, {"status": "sent"})  # the next answers, in order; then the default (200 sent)
    relay.wait_for(1)                    # blocks until a request arrived
    relay.requests[0].body               # the parsed JSON body
    relay.close()

Each scripted answer is `(status, body, delay_s, headers)`: `body` a dict (sent as JSON) or bytes; `delay_s`
holds the answer (for timeouts). With nothing scripted the three attest routes answer the contract's vector
challenge or pass (nothing is verified), everything else the default. Used by the unit tests and by tests/integration (loaded by path), so it imports
only the standard library.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

_CONTRACT = json.loads((Path(__file__).resolve().parents[1] / "contract" / "push.json").read_text(encoding="utf-8"))
_VECTORS = _CONTRACT["pass"]["vectors"]
#: The contract's vector challenge and pass: what the attest routes answer when nothing is scripted.
CHALLENGE, PASS = _VECTORS["challenge"], _VECTORS["pass"]
_RELAY = _CONTRACT["relay"]
CANNED = {_RELAY["attest_challenge"]["path"]: {"status": "ok", "challenge": CHALLENGE},
          _RELAY["attest"]["path"]: {"status": "ok", "pass": PASS},
          _RELAY["renew"]["path"]: {"status": "ok", "pass": PASS}}


@dataclass
class Received:
    method: str
    path: str
    headers: dict
    raw: bytes

    @property
    def body(self) -> Any:
        try:
            return json.loads(self.raw.decode("utf-8"))
        except ValueError:
            return None


class FakeRelay:
    def __init__(self):
        self.requests: list = []
        self.script: list = []
        self.default = (200, {"status": "sent"}, 0.0, {})
        self._changed = threading.Condition()
        relay = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # quiet
                pass

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                with relay._changed:
                    relay.requests.append(Received(self.command, self.path, dict(self.headers.items()), raw))
                    if relay.script:
                        status, body, delay, headers = relay.script.pop(0)
                    elif self.path in CANNED:  # the attest routes: canned values, nothing verified
                        status, body, delay, headers = 200, CANNED[self.path], 0.0, {}
                    else:
                        status, body, delay, headers = relay.default
                    relay._changed.notify_all()
                if delay:
                    time.sleep(delay)
                data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
                try:
                    self.send_response(status)
                    for name, value in headers.items():
                        self.send_header(name, value)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_POST = _handle
            do_GET = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), name="fake-relay",
                                       daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def answer(self, status: int, body: Any = None, delay_s: float = 0.0, headers: Optional[dict] = None) -> None:
        """Queues the next answer."""
        self.script.append((status, {} if body is None else body, delay_s, dict(headers or {})))

    def wait_for(self, count: int, timeout: float = 10.0) -> list:
        """Blocks until at least `count` requests arrived; returns them."""
        deadline = time.monotonic() + timeout
        with self._changed:
            while len(self.requests) < count:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"the relay got {len(self.requests)} of {count} requests")
                self._changed.wait(left)
            return list(self.requests)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
