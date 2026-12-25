#!/usr/bin/env python3
"""The same agent task against a real provider (Groq), real model, real 429.

  GROQ_API_KEY=... python run_real.py --variant pypi-0.1.23
  GROQ_API_KEY=... python run_real.py --variant pypi-0.1.24

No mock here. The model decides to call the tool. The 429 and its
Retry-After come from Groq's per-minute token limit (8000 TPM on the free
tier for openai/gpt-oss-20b).

How the limit gets hit: right after the tool runs, a second agent on the
same API key (a "digest" job) sends one large request that uses most of what
is left of the minute's token budget. That is the situation from issue #717:
two jobs share one key, and the agent's next call lands on a closed window.
The digest request is real, is traced as its own span, and its tokens are
reported separately from the agent's.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE_URL = "https://api.groq.com/openai/v1"
PHRASE = "telemetry span trace agent "   # about 4.05 tokens each on this model
TOKENS_PER_PHRASE = 4.05


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--variant", required=True)
    ap.add_argument("--model", default="openai/gpt-oss-20b")
    ap.add_argument("--turn-timeout", type=float, default=60.0)
    ap.add_argument("--leave", type=int, default=40,
                    help="tokens the digest job leaves in the minute's budget")
    ap.add_argument("--forecast-hours", type=int, default=72,
                    help="hours of hourly forecast the weather tool returns. Tool "
                         "results are new tokens on the next call, so prompt caching "
                         "does not hide them from the rate limit")
    ap.add_argument("--context-lines", type=int, default=0,
                    help="station notes in the system prompt, so the agent carries "
                         "a context about the size real agents do (~1.5k tokens)")
    ap.add_argument("--conversation", default="real-groq")
    ap.add_argument("--out", default=str(ROOT / "out"))
    args = ap.parse_args()

    key = os.environ.get("GROQ_API_KEY")
    if not key:
        sys.exit("set GROQ_API_KEY")
    base = ROOT / ".work" / args.variant
    src = base / "src" if (base / "src").exists() else base
    if not (src / "openminion").exists():
        sys.exit("run scripts/prepare_variants.sh first")
    sys.path.insert(0, str(src))
    sys.path.insert(0, str(ROOT / "harness"))

    from agent import AttemptTracer, run_agent
    from tracing import Tracer, init_sentry
    from openminion.modules.llm import LLMCTL

    ver = next(iter(src.glob("openminion-*.dist-info")), None)
    version = ver.name[len("openminion-"):-len(".dist-info")] if ver else "source tree"
    out_dir = Path(args.out)
    out_dir.mkdir(exist_ok=True)
    dsn = os.environ.get("SENTRY_DSN") or None
    capture = None if dsn else str(out_dir / f"envelopes-real-{args.variant}.jsonl")
    sentry_on = init_sentry(dsn, capture, release=f"openminion-{args.variant}-groq")

    llm = LLMCTL.from_config({
        "version": 1,
        "llmctl": {"default_provider": "openai", "default_model": args.model,
                   "timeouts": {"request_timeout_sec": 60}},
        "providers": {"openai": {"base_url": BASE_URL, "api_key": key}},
        "agents": {"default": {"tool_policy": {"enable_tools": True}}},
    }).client(agent_name="default")

    tr = Tracer(sentry_on)
    attempts = AttemptTracer(tr)
    digest: dict = {}

    def digest_job() -> None:
        """Another job on the same key spends the rest of this minute's tokens."""
        remaining = int(attempts.last_headers.get("x-ratelimit-remaining-tokens", "0") or 0)
        reps = max(0, int((remaining - args.leave - 80) / TOKENS_PER_PHRASE))
        body = json.dumps({"model": args.model, "max_tokens": 1, "messages": [
            {"role": "user", "content": "Reply ok. " + PHRASE * reps}]}).encode()
        req = urllib.request.Request(f"{BASE_URL}/chat/completions", data=body, headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json",
            "User-Agent": "dec-sentry-demo"})
        with tr.span("gen_ai.chat", f"chat {args.model} (digest job, same API key)") as s:
            s.set("gen_ai.operation.name", "chat")
            s.set("gen_ai.request.model", args.model)
            s.set("gen_ai.provider.name", "groq")
            s.set("gen_ai.agent.name", "digest-job")
            s.set("ratelimit.remaining_tokens_before", remaining)
            try:
                with attempts.real(req, timeout=60) as resp:
                    data = json.loads(resp.read())
                    left = resp.headers.get("x-ratelimit-remaining-tokens")
                u = data.get("usage", {})
                s.set("gen_ai.usage.input_tokens", u.get("prompt_tokens", 0))
                s.set("gen_ai.usage.output_tokens", u.get("completion_tokens", 0))
                s.set("ratelimit.remaining_tokens_after", left)
                digest.update(ok=True, tokens=u.get("total_tokens", 0),
                              remaining_before=remaining, remaining_after=left)
            except Exception as exc:  # noqa: BLE001
                s.error(exc)
                digest.update(ok=False, error=str(exc)[:200], remaining_before=remaining)

    attempts.install()
    t0 = time.monotonic()

    from agent import SYSTEM
    notes = "\n".join(f"Station CHN-{i:04d}: last calibrated 2026-11-{1 + i % 28:02d}, "
                      f"sensor ok, reports every {5 + i % 10} minutes." for i in range(args.context_lines))
    system = SYSTEM + ("\nWeather station notes for reference:\n" + notes if notes else "")

    def weather_tool(city: str) -> str:
        hours = [{"hour": f"2026-12-22T{h % 24:02d}:00+05:30", "temp_c": 26 + (h * 7) % 8,
                  "humidity_pct": 60 + (h * 13) % 35, "wind_kmh": 8 + (h * 5) % 14,
                  "rain_mm": round(((h * 3) % 7) * 0.4, 1), "uv_index": max(0, 9 - abs(12 - h % 24))}
                 for h in range(args.forecast_hours)]
        # a real weather API stamps every response. It also matters here: an
        # identical tool result is served from Groq's prompt cache on the next
        # run, and cached tokens do not count against the rate limit
        return json.dumps({"generated_at": time.time(), "city": city,
                           "now": {"temp_c": 31, "humidity": "high"},
                           "hourly": hours})

    def go() -> dict:
        return run_agent(system=system, llm=llm, tr=tr, attempts=attempts, conversation_id=args.conversation,
                         question="What is the weather in Chennai right now?",
                         model=args.model, provider="groq", after_tool=digest_job, tool_fn=weather_tool)

    try:
        if args.turn_timeout > 0:
            import asyncio
            from openminion.modules.runtime.sync import await_with_cancel

            async def turn() -> dict:
                return await await_with_cancel(asyncio.to_thread(go),
                                               timeout_s=args.turn_timeout)
            run = asyncio.run(turn())
        else:
            run = go()
    finally:
        attempts.uninstall()
    wall = time.monotonic() - t0
    if sentry_on:
        import sentry_sdk
        sentry_sdk.flush(timeout=10)

    log = attempts.log
    gaps = []
    for prev, nxt in zip(log, log[1:]):
        if prev["status"] == 429 and prev["retry_after"]:
            hint = float(prev["retry_after"])
            # waited = from the 429 response arriving to the next request leaving,
            # which is what Retry-After counts from
            waited = nxt["t"] - prev["end"]
            gaps.append({"hint_s": hint, "waited_s": round(waited, 2),
                         "start_to_start_s": round(nxt["t"] - prev["t"], 2),
                         "early": waited < hint})
    if log and log[-1]["status"] == 429:
        gaps.append({"hint_s": float(log[-1]["retry_after"] or 0), "waited_s": None,
                     "early": None, "note": "last attempt, client gave up"})
    result = {
        "variant": args.variant, "openminion": version, "provider": "groq",
        "model": args.model, "turn_timeout_s": args.turn_timeout,
        "run_ok": run["ok"], "answer": run["answer"][:300], "error": run["error"],
        "agent_http_attempts": len(log),
        "rate_limited_429": sum(1 for e in log if e["status"] == 429),
        "retries_before_retry_after_elapsed": sum(1 for g in gaps if g.get("early")),
        "retry_gaps": gaps,
        "agent_tokens_in_finished_chats": run["tokens"],
        "agent_tokens_wasted": 0 if run["ok"] else run["tokens"],
        "tool_runs": run["tool_runs"],
        "digest_job": digest,
        "wall_s": round(wall, 2),
        "sentry": "sent to your DSN" if dsn else ("captured offline" if sentry_on else "off"),
    }
    (out_dir / f"result-real-{args.variant}.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
