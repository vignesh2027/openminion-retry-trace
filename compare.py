#!/usr/bin/env python3
"""Run two openminion builds and print the before/after table.

  python compare.py                                   published 0.1.23 vs 0.1.24
  python compare.py --before before --after after     source tree vs my own fix
  python compare.py --turn-timeout 0                  extra flags go to run.py

Same mock provider and same task for both; the only variable is the openminion build."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = sys.executable


def run(variant: str, extra: list[str]) -> dict:
    subprocess.run([PY, str(ROOT / "run.py"), "--variant", variant, *extra],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return json.loads((ROOT / "out" / f"result-{variant}.json").read_text())


def main() -> None:
    args = sys.argv[1:]
    before, after = "pypi-0.1.23", "pypi-0.1.24"
    while args and args[0] in ("--before", "--after"):
        flag, val, args = args[0], args[1], args[2:]
        before, after = (val, after) if flag == "--before" else (before, val)
    extra = args
    b, a = run(before, extra), run(after, extra)
    rows = [
        ("agent run finished", "yes" if b["run_ok"] else "NO", "yes" if a["run_ok"] else "NO"),
        ("provider calls", b["provider_calls"], a["provider_calls"]),
        ("calls answered 429", b["rate_limited_429"], a["rate_limited_429"]),
        ("retries sent before Retry-After elapsed", b["retries_before_retry_after_elapsed"],
         a["retries_before_retry_after_elapsed"]),
        ("retry gaps (s) vs header", " , ".join(f"{g['waited_s']} (hdr {g['hint_s']})" for g in b["retry_gaps"]) or "-",
         " , ".join(f"{g['waited_s']} (hdr {g['hint_s']})" for g in a["retry_gaps"]) or "-"),
        ("tokens wasted on a dead run", b["tokens_wasted"], a["tokens_wasted"]),
        ("tool runs wasted", b["tool_runs_wasted"], a["tool_runs_wasted"]),
        ("wall time (s)", b["wall_s"], a["wall_s"]),
        ("spans (invoke_agent/chat/tool/attempt)",
         "/".join(str(b["spans"][k]) for k in ("gen_ai.invoke_agent", "gen_ai.chat", "gen_ai.execute_tool", "llm.attempt")),
         "/".join(str(a["spans"][k]) for k in ("gen_ai.invoke_agent", "gen_ai.chat", "gen_ai.execute_tool", "llm.attempt"))),
    ]
    w = max(len(r[0]) for r in rows)
    print(f"{'':{w}}   {'BEFORE ' + b['openminion']:<36}{'AFTER ' + a['openminion']:<36}")
    for name, x, y in rows:
        print(f"{name:{w}}   {str(x):<36}{str(y):<36}")
    gaps = ", ".join(f"{g['waited_s']}s" for g in b["retry_gaps"])
    print(f"\nHEADLINE: the provider said wait {b['retry_gaps'][0]['hint_s']}s. "
          f"Before: {b['retries_before_retry_after_elapsed']} retries came back after {gaps}, "
          f"the run died with {b['tokens_wasted']} tokens and {b['tool_runs_wasted']} tool run thrown away. "
          f"After: waited {a['retry_gaps'][0]['waited_s']}s, {a['provider_calls']} calls, run finished.")


if __name__ == "__main__":
    main()
