"""A small tool-using agent on top of openminion's real LLM client.

openminion's own LLMCTL runtime (provider registry, openai adapter, HTTP
transport, retry loop in modules/llm/runtime/flow.py) does the model calls.
The loop around it is a few lines: ask the model, run the tool it asks for,
ask again. That is the shape of every agent run, and it is where the spans go.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any

import sentry_sdk

from tracing import Tracer, set_conversation

TOOLS = [{
    "name": "get_weather",
    "description": "Current weather for a city",
    "input_schema": {"type": "object",
                     "properties": {"city": {"type": "string"}},
                     "required": ["city"]},
}]
SYSTEM = "You are a concise assistant. Use tools when they help."
MODEL = "mock-1"


class ProviderRateLimited(RuntimeError):
    pass


def get_weather(city: str) -> str:
    return json.dumps({"city": city, "temp_c": 31, "humidity": "high"})


class AttemptTracer:
    """Wraps urllib's urlopen so every HTTP attempt inside one chat call
    becomes its own span. openminion retries inside a single call_sync, so
    without this the retries are invisible in the trace."""

    def __init__(self, tr: Tracer) -> None:
        self.tr = tr
        self.real = urllib.request.urlopen
        self.n = 0
        self.prev_end: float | None = None
        self.prev_hint: float | None = None
        self.last_headers: dict[str, str] = {}
        self.log: list[dict[str, Any]] = []

    def reset(self) -> None:
        self.n, self.prev_end, self.prev_hint = 0, None, None

    def install(self) -> None:
        urllib.request.urlopen = self  # type: ignore[assignment]

    def uninstall(self) -> None:
        urllib.request.urlopen = self.real  # type: ignore[assignment]

    def __call__(self, req: Any, *a: Any, **k: Any) -> Any:
        self.n += 1
        started = time.monotonic()
        with self.tr.span("llm.attempt", "provider attempt") as s:
            s.set("retry.attempt", self.n)
            if self.prev_end is not None:
                waited = started - self.prev_end
                s.set("retry.waited_s", round(waited, 3))
                if self.prev_hint is not None:
                    s.set("retry.header_s", self.prev_hint)
                    s.set("retry.early", waited < self.prev_hint)
            try:
                resp = self.real(req, *a, **k)
            except urllib.error.HTTPError as exc:
                hint = exc.headers.get("Retry-After") if exc.headers else None
                s.set("http.response.status_code", exc.code)
                if hint is not None:
                    s.set("http.response.header.retry-after", hint)
                s.error(f"HTTP {exc.code}")
                self.prev_end = time.monotonic()
                self.prev_hint = float(hint) if hint and hint.isdigit() else None
                self.log.append({"t": started, "end": self.prev_end, "status": exc.code, "retry_after": hint})
                raise
            s.set("http.response.status_code", getattr(resp, "status", 200))
            self.last_headers = dict(resp.headers.items()) if getattr(resp, "headers", None) else {}
            self.prev_end, self.prev_hint = time.monotonic(), None
            self.log.append({"t": started, "end": self.prev_end, "status": getattr(resp, "status", 200), "retry_after": None})
            return resp


def _parts(messages: list[dict[str, Any]], limit: int = 1500) -> list[dict[str, Any]]:
    """openminion messages in the gen_ai.input.messages shape Sentry renders.
    Long contents (the weather station notes, the hourly forecast) are cut."""
    out: list[dict[str, Any]] = []
    for m in messages:
        role = m["role"]
        if role == "assistant" and m.get("tool_calls"):
            parts = [{"type": "tool_call", "id": c["id"], "name": c["name"],
                      "arguments": c["arguments"]} for c in m["tool_calls"]]
        elif role == "tool":
            parts = [{"type": "tool_call_response", "id": m.get("tool_call_id"),
                      "result": str(m.get("content", ""))[:limit]}]
        else:
            parts = [{"type": "text", "content": str(m.get("content", ""))[:limit]}]
        out.append({"role": role, "parts": parts})
    return out


def run_agent(llm: Any, tr: Tracer, attempts: AttemptTracer, *,
              conversation_id: str, question: str, model: str = MODEL,
              provider: str = "openai", after_tool: Any = None,
              system: str = SYSTEM, tool_fn: Any = None) -> dict[str, Any]:
    """One agent run. Returns what happened, never raises."""
    set_conversation(conversation_id)
    out: dict[str, Any] = {"ok": False, "answer": "", "tokens": 0,
                           "tool_runs": 0, "error": ""}
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": question},
    ]
    with tr.span("gen_ai.invoke_agent", "invoke_agent weather-agent") as agent:
        agent.set("gen_ai.operation.name", "invoke_agent")
        agent.set("gen_ai.agent.name", "weather-agent")
        agent.set("gen_ai.input.messages", [{"role": "user", "parts": [{"type": "text", "content": question}]}])
        agent.set("gen_ai.system_instructions", system[:2000])
        try:
            for step in range(1, 4):
                attempts.reset()
                with tr.span("gen_ai.chat", f"chat {model}") as chat:
                    chat.set("gen_ai.operation.name", "chat")
                    chat.set("gen_ai.request.model", model)
                    chat.set("gen_ai.provider.name", provider)
                    chat.set("gen_ai.agent.name", "weather-agent")
                    chat.set("agent.step", step)
                    chat.set("gen_ai.input.messages", _parts(messages))
                    resp = llm.call_sync({"messages": messages, "tools": TOOLS})
                    chat.set("llm.http_attempts", attempts.n)
                    if not resp.ok:
                        code = resp.error.code if resp.error else "UNKNOWN"
                        chat.set("llm.error_code", code)
                        msg = (resp.error.message if resp.error else "").split(" in organization")[0]
                        raise ProviderRateLimited(
                            f"chat step {step} failed after {attempts.n} http attempts: {code} {msg[:120]}")
                    u = resp.usage
                    chat.set("gen_ai.response.model", resp.model)
                    chat.set("gen_ai.usage.input_tokens", u.input_tokens)
                    chat.set("gen_ai.usage.output_tokens", u.output_tokens)
                    chat.set("gen_ai.usage.total_tokens", u.total_tokens)
                    chat.set("gen_ai.response.finish_reasons", [resp.finish_reason or "stop"])
                    if resp.tool_calls:
                        chat.set("gen_ai.output.messages", [{"role": "assistant", "parts": [
                            {"type": "tool_call", "id": c.id, "name": c.name, "arguments": c.arguments}
                            for c in resp.tool_calls]}])
                    else:
                        chat.set("gen_ai.output.messages", [{"role": "assistant", "parts": [
                            {"type": "text", "content": resp.output_text}]}])
                    out["tokens"] += u.total_tokens or 0
                if not resp.tool_calls:
                    out.update(ok=True, answer=resp.output_text)
                    agent.set("gen_ai.output.messages", [{"role": "assistant", "parts": [{"type": "text", "content": resp.output_text}]}])
                    break
                call = resp.tool_calls[0]
                messages.append({"role": "assistant", "content": "",
                                 "tool_calls": [{"id": call.id, "name": call.name,
                                                 "arguments": call.arguments}]})
                with tr.span("gen_ai.execute_tool", f"execute_tool {call.name}") as tool:
                    tool.set("gen_ai.operation.name", "execute_tool")
                    tool.set("gen_ai.agent.name", "weather-agent")
                    tool.set("gen_ai.tool.name", call.name)
                    tool.set("gen_ai.tool.call.arguments", json.dumps(call.arguments))
                    result = (tool_fn or get_weather)(**call.arguments)
                    tool.set("gen_ai.tool.call.result", result)
                    out["tool_runs"] += 1
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "name": call.name, "content": result,
                                 "tool_status": "success"})
                if after_tool is not None:
                    after_tool()
            agent.set("gen_ai.usage.total_tokens", out["tokens"])
        except ProviderRateLimited as exc:
            out["error"] = str(exc)
            # tokens already paid for, tool already run, nothing returned
            agent.set("agent.tokens_wasted", out["tokens"])
            agent.set("agent.tool_runs_wasted", out["tool_runs"])
            agent.error(exc)
            if tr.sentry_on:
                sentry_sdk.capture_exception(exc)
    return out
