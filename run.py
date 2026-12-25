#!/usr/bin/env python3
"""Run the same openminion agent task against a rate limited mock provider.

  python run.py --variant pypi-0.1.23   published openminion 0.1.23 (ignores Retry-After)
  python run.py --variant pypi-0.1.24   published openminion 0.1.24 (has upstream fix #795)
  python run.py --variant before        source tree at cf210575 (also ignores it)
  python run.py --variant after         the same tree plus my own fix commit 3ffb3b3c

Set SENTRY_DSN to send the spans to Sentry. Without it the run still prints
the full result from the local span counter, and writes the envelopes the
SDK would have sent to out/envelopes-<variant>.jsonl.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--variant", required=True,
                    help="a folder under .work: pypi-0.1.23, pypi-0.1.24, before, after")
    ap.add_argument("--turn-timeout", type=float, default=60.0,
                    help="seconds for the whole turn, set the way openminion's runtime "
                         "sets it (await_with_cancel). 0 means no turn deadline")
    ap.add_argument("--window", type=float, default=2.0,
                    help="seconds the provider stays rate limited (the Retry-After value)")
    ap.add_argument("--limit-after", type=int, default=1,
                    help="successful calls before the rate limit window opens")
    ap.add_argument("--conversation", default="demo-conversation-1")
    ap.add_argument("--out", default=str(ROOT / "out"))
    args = ap.parse_args()

    base = ROOT / ".work" / args.variant
    src = base / "src" if (base / "src").exists() else base
    if not (src / "openminion").exists():
        sys.exit("run scripts/prepare_variants.sh first")
    sys.path.insert(0, str(src))
    sys.path.insert(0, str(ROOT / "harness"))

    from agent import AttemptTracer, run_agent
    from mock_provider import MockProvider
    from tracing import Tracer, init_sentry

    from openminion.modules.llm import LLMCTL

    ver = next(iter((src).glob("openminion-*.dist-info")), None)
    version = ver.name[len("openminion-"):-len(".dist-info")] if ver else "source tree"
    out_dir = Path(args.out)
    out_dir.mkdir(exist_ok=True)
    dsn = os.environ.get("SENTRY_DSN") or None
    capture = None if dsn else str(out_dir / f"envelopes-{args.variant}.jsonl")
    sentry_on = init_sentry(dsn, capture, release=f"openminion-{args.variant}")

    mock = MockProvider(limit_after=args.limit_after, window_s=args.window).start()
    # openminion defaults on purpose: max_retries=2, backoff_ms=300
    llm = LLMCTL.from_config({
        "version": 1,
        "llmctl": {"default_provider": "openai", "default_model": "mock-1",
                   "timeouts": {"request_timeout_sec": 60}},
        "providers": {"openai": {"base_url": mock.base_url, "api_key": "demo"}},
        "agents": {"default": {"tool_policy": {"enable_tools": True}}},
    }).client(agent_name="default")

    tr = Tracer(sentry_on)
    attempts = AttemptTracer(tr)
    attempts.install()
    t0 = time.monotonic()

    def go() -> dict:
        return run_agent(llm, tr, attempts, conversation_id=args.conversation,
                         question="What is the weather in Chennai right now?")

    try:
        if args.turn_timeout > 0:
            # a real openminion turn runs under await_with_cancel, which is what
            # gives the retry loop a finite inherited deadline to plan against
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
    mock.stop()

    # ground truth from the mock server, independent of the tracing code
    log = mock.log
    limited = [e for e in log if e["status"] == 429]
    gaps = []
    for prev, nxt in zip(log, log[1:]):
        if prev["status"] == 429:
            gaps.append({"hint_s": int(prev["retry_after"]),
                         "waited_s": round(nxt["t"] - prev["t"], 2),
                         "early": (nxt["t"] - prev["t"]) < int(prev["retry_after"])})
    early_retries = sum(1 for g in gaps if g["early"])
    http_spans = [r for r in tr.records if r.op == "llm.attempt"]
    result = {
        "variant": args.variant,
        "openminion": version,
        "turn_timeout_s": args.turn_timeout,
        "run_ok": run["ok"],
        "error": run["error"],
        "provider_calls": len(log),
        "rate_limited_429": len(limited),
        "retries_before_retry_after_elapsed": early_retries,
        "retry_gaps": gaps,
        "tokens_in_finished_chats": run["tokens"],
        "tokens_wasted": 0 if run["ok"] else run["tokens"],
        "tool_runs": run["tool_runs"],
        "tool_runs_wasted": 0 if run["ok"] else run["tool_runs"],
        "wall_s": round(wall, 2),
        "spans": {
            "total": len(tr.records),
            "gen_ai.invoke_agent": tr.count("gen_ai.invoke_agent"),
            "gen_ai.chat": tr.count("gen_ai.chat"),
            "gen_ai.execute_tool": tr.count("gen_ai.execute_tool"),
            "llm.attempt": len(http_spans),
            "llm.attempt with status 429": sum(
                1 for r in http_spans if r.attrs.get("http.response.status_code") == 429),
            "spans marked error": sum(1 for r in tr.records if r.status == "error"),
        },
        "sentry": "sent to your DSN" if dsn else ("captured offline" if sentry_on else "off"),
    }
    (out_dir / f"result-{args.variant}.json").write_text(json.dumps(result, indent=2))
    print_report(result, args)
    return 0


def print_report(r: dict, args: argparse.Namespace) -> None:
    line = "-" * 62
    print(line)
    print(f"variant: {r['variant']}   (openminion {r['openminion']}, turn deadline {r['turn_timeout_s']:g}s)")
    print(f"provider: rate limit opens after {args.limit_after} good call, closed for {args.window:g}s")
    print(line)
    print(f"agent run finished        : {'yes' if r['run_ok'] else 'NO  ' + r['error']}")
    print(f"provider calls            : {r['provider_calls']}  ({r['rate_limited_429']} were 429)")
    for g in r["retry_gaps"]:
        tag = "EARLY" if g["early"] else "ok"
        print(f"  retry gap               : header said {g['hint_s']}s, client waited {g['waited_s']}s  [{tag}]")
    print(f"retries before the header : {r['retries_before_retry_after_elapsed']}")
    print(f"tokens in finished chats  : {r['tokens_in_finished_chats']}  (wasted: {r['tokens_wasted']})")
    print(f"tool runs                 : {r['tool_runs']}  (wasted: {r['tool_runs_wasted']})")
    print(f"wall time                 : {r['wall_s']}s")
    print("spans counted locally     : " + ", ".join(f"{k}={v}" for k, v in r["spans"].items()))
    print(f"sentry                    : {r['sentry']}")
    print(line)


if __name__ == "__main__":
    sys.exit(main())
