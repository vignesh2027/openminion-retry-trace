"""Local OpenAI-compatible provider that behaves like a rate limited API.

A real per-minute limit works like this: once you are over it, every call
gets a 429 until the window reopens, and the Retry-After header says how
many seconds are left. The mock does the same, scaled down to seconds.

  limit_after=1   the first call succeeds, the next call opens a window
  window_s=2      the window stays closed for 2 seconds, then reopens

Every request is logged with a monotonic timestamp so the harness can
compare the wait the header asked for with the wait the client performed.
"""
from __future__ import annotations

import json
import math
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class MockProvider:
    def __init__(self, limit_after: int = 1, window_s: float = 2.0) -> None:
        self.limit_after = limit_after
        self.window_s = window_s
        self.log: list[dict] = []
        self._ok_calls = 0
        self._window_end: float | None = None
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self.port = 0

    def _decide(self, body: dict) -> tuple[int, dict, dict]:
        now = time.monotonic()
        with self._lock:
            if self._window_end is None and self._ok_calls >= self.limit_after:
                self._window_end = now + self.window_s
            if self._window_end is not None and now < self._window_end:
                left = max(1, math.ceil(self._window_end - now))
                return 429, {"Retry-After": str(left)}, {
                    "error": {"message": "Rate limit reached. Slow down.",
                              "type": "rate_limit_error",
                              "code": "rate_limit_exceeded"}}
            self._ok_calls += 1
            n = self._ok_calls
        last = (body.get("messages") or [{}])[-1]
        if last.get("role") == "tool":
            msg = {"role": "assistant",
                   "content": "It is 31C and humid in Chennai right now."}
            finish = "stop"
            usage = {"prompt_tokens": 205, "completion_tokens": 14, "total_tokens": 219}
        else:
            msg = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "get_weather",
                             "arguments": json.dumps({"city": "Chennai"})}}]}
            finish = "tool_calls"
            usage = {"prompt_tokens": 120, "completion_tokens": 18, "total_tokens": 138}
        return 200, {}, {"id": f"chatcmpl-{n}", "object": "chat.completion",
                         "model": body.get("model", "mock-1"),
                         "choices": [{"index": 0, "message": msg,
                                      "finish_reason": finish}],
                         "usage": usage}

    def start(self) -> "MockProvider":
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                status, headers, payload = outer._decide(body)
                with outer._lock:
                    outer.log.append({"t": time.monotonic(), "status": status,
                                      "retry_after": headers.get("Retry-After")})
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
