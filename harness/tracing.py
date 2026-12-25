"""Agent tracing helper: every span goes to a local recorder, and to Sentry
as well when the SDK is initialised.

The local recorder is the point. It lets the before/after result print
without a Sentry account, so the evidence travels with the code.

Span names, ops and attributes follow the Sentry agent tracing manual
instrumentation docs (gen_ai.invoke_agent, gen_ai.chat, gen_ai.execute_tool).
SDK 3.x streams spans, so the op goes in the `sentry.op` attribute.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any

import sentry_sdk
import sentry_sdk.ai
import sentry_sdk.traces


@dataclass
class Rec:
    op: str
    name: str
    parent: int | None
    t0: float
    t1: float = 0.0
    attrs: dict[str, Any] = field(default_factory=dict)
    status: str = "ok"


class Tracer:
    def __init__(self, sentry_on: bool) -> None:
        self.sentry_on = sentry_on
        self.records: list[Rec] = []
        self._stack: list[tuple[int, Any]] = []  # (record index, sentry span)
        self._lock = threading.Lock()

    def span(self, op: str, name: str, **attrs: Any) -> "_Span":
        return _Span(self, op, name, attrs)

    # local tallies -----------------------------------------------------
    def count(self, op: str) -> int:
        return sum(1 for r in self.records if r.op == op)


class _Span:
    def __init__(self, tr: Tracer, op: str, name: str, attrs: dict[str, Any]) -> None:
        self.tr, self.op, self.name, self.attrs = tr, op, name, attrs
        self.idx = -1
        self.sp: Any = None

    def set(self, key: str, value: Any) -> None:
        if isinstance(value, (dict, list)):
            value = json.dumps(value, default=str)
        self.tr.records[self.idx].attrs[key] = value
        if self.sp is not None:
            self.sp.set_attribute(key, value)

    def error(self, exc: BaseException | str) -> None:
        self.tr.records[self.idx].status = "error"
        self.set("error.type", type(exc).__name__ if isinstance(exc, BaseException) else "Error")
        self.set("sentry.status.message", str(exc)[:200])
        if self.sp is not None:
            self.sp.status = "error"

    def __enter__(self) -> "_Span":
        tr = self.tr
        with tr._lock:
            parent_idx, parent_sp = tr._stack[-1] if tr._stack else (None, None)
            tr.records.append(Rec(self.op, self.name, parent_idx, time.monotonic()))
            self.idx = len(tr.records) - 1
            if tr.sentry_on:
                kw: dict[str, Any] = {}
                if parent_sp is not None:
                    kw["parent_span"] = parent_sp
                self.sp = sentry_sdk.traces.start_span(
                    self.name, attributes={"sentry.op": self.op}, **kw)
            tr._stack.append((self.idx, self.sp))
        for k, v in self.attrs.items():
            self.set(k, v)
        return self

    def __exit__(self, et, ev, tb) -> bool:
        tr = self.tr
        if ev is not None and tr.records[self.idx].status != "error":
            self.error(ev)
        tr.records[self.idx].t1 = time.monotonic()
        with tr._lock:
            tr._stack.pop()
        if self.sp is not None:
            self.sp.end()
        return False


def init_sentry(dsn: str | None, capture_path: str | None, release: str) -> bool:
    """Initialise the SDK. Returns True if Sentry spans will be produced.

    With a real DSN, spans go to Sentry. Without one, a capturing transport
    writes the exact envelopes the SDK would send to a local file, so the
    payload shape can still be inspected. Nothing leaves the machine.
    """
    from sentry_sdk.transport import Transport

    opts: dict[str, Any] = dict(
        traces_sample_rate=1.0,
        release=release,
        environment="dec-sentry-demo",
        server_name="demo-host",
        data_collection={"gen_ai": {"inputs": True, "outputs": True}},
    )
    if dsn:
        sentry_sdk.init(dsn=dsn, **opts)
        return True
    if capture_path:
        class CaptureTransport(Transport):
            def capture_envelope(self, envelope):  # type: ignore[override]
                with open(capture_path, "a") as fh:
                    for item in envelope.items:
                        payload = item.payload.json
                        line = json.dumps({"type": item.type, "payload": payload},
                                          default=str)
                        # keep the home directory out of committed output
                        fh.write(line.replace(str(Path.home()), "~") + "\n")

        open(capture_path, "w").close()
        sentry_sdk.init(dsn="https://offline@o0.ingest.sentry.io/0",
                        transport=CaptureTransport(), **opts)
        return True
    return False


def set_conversation(conv_id: str) -> None:
    sentry_sdk.ai.set_conversation_id(conv_id)
