"""Harness tests. Nothing here needs Sentry or a network.

The end to end tests run both openminion trees against the mock provider
and assert the before/after result, so the headline in the README is checked
on every run rather than quoted from memory.
"""
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "harness"))

from mock_provider import MockProvider  # noqa: E402
from tracing import Tracer  # noqa: E402


def post(url: str):
    req = urllib.request.Request(url + "/chat/completions", data=b'{"messages":[]}',
                                 headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req)


def test_mock_opens_window_after_limit_and_reports_remaining_seconds():
    m = MockProvider(limit_after=1, window_s=1.2).start()
    try:
        assert post(m.base_url).status == 200
        with pytest.raises(urllib.error.HTTPError) as e:
            post(m.base_url)
        assert e.value.code == 429
        assert e.value.headers["Retry-After"] == "2"  # ceil(1.2), never 0
        time.sleep(1.3)
        assert post(m.base_url).status == 200
    finally:
        m.stop()


def test_local_counter_counts_spans_without_sentry():
    tr = Tracer(sentry_on=False)
    with tr.span("gen_ai.invoke_agent", "invoke_agent x") as a:
        a.set("gen_ai.agent.name", "x")
        with tr.span("gen_ai.chat", "chat m"):
            pass
        with pytest.raises(ValueError):
            with tr.span("gen_ai.execute_tool", "execute_tool t"):
                raise ValueError("boom")
    assert tr.count("gen_ai.invoke_agent") == 1
    assert tr.count("gen_ai.chat") == 1
    assert tr.count("gen_ai.execute_tool") == 1
    tool = [r for r in tr.records if r.op == "gen_ai.execute_tool"][0]
    assert tool.status == "error" and tool.attrs["error.type"] == "ValueError"
    assert [r.parent for r in tr.records] == [None, 0, 0]


@pytest.fixture(scope="module")
def results():
    if not (ROOT / ".work" / "pypi-0.1.23").exists():
        pytest.skip("run scripts/prepare_variants.sh first")
    import os
    out = {}
    for key, v, extra in (("before", "pypi-0.1.23", []), ("after", "pypi-0.1.24", []),
                          ("nodeadline", "pypi-0.1.24", ["--turn-timeout", "0"]),
                          ("mine", "after", [])):
        if v == "after" and not (ROOT / ".work" / "after").exists():
            continue
        subprocess.run([sys.executable, str(ROOT / "run.py"), "--variant", v, *extra,
                        "--out", str(ROOT / "out" / key)],
                       check=True, capture_output=True,
                       env={**os.environ, "SENTRY_DSN": ""})
        out[key] = json.loads((ROOT / "out" / key / f"result-{v}.json").read_text())
    return out


def test_before_retries_inside_the_window_and_loses_the_run(results):
    b = results["before"]
    assert b["openminion"] == "0.1.23"
    assert b["run_ok"] is False
    assert b["rate_limited_429"] == 3
    assert b["retries_before_retry_after_elapsed"] == 2
    assert all(g["waited_s"] < g["hint_s"] for g in b["retry_gaps"])
    assert b["tokens_wasted"] == 138 and b["tool_runs_wasted"] == 1


def test_after_waits_for_the_header_and_finishes(results):
    a = results["after"]
    assert a["openminion"] == "0.1.24"
    assert a["run_ok"] is True
    assert a["rate_limited_429"] == 1
    assert a["retries_before_retry_after_elapsed"] == 0
    assert all(g["waited_s"] >= g["hint_s"] for g in a["retry_gaps"])
    assert a["tokens_wasted"] == 0


def test_published_fix_does_not_wait_outside_a_turn_deadline(results):
    # openminion's design choice (#717 option 2): with no inherited deadline the
    # hint is never waited for. No early retry, but also no recovery.
    n = results["nodeadline"]
    assert n["run_ok"] is False
    assert n["retries_before_retry_after_elapsed"] == 0
    assert n["provider_calls"] == 2


def test_my_own_unmerged_fix_behaves_the_same_on_this_task(results):
    if "mine" not in results:
        pytest.skip("source trees not prepared")
    m = results["mine"]
    assert m["run_ok"] is True and m["retries_before_retry_after_elapsed"] == 0


def test_provider_side_log_and_span_counter_agree(results):
    for r in results.values():
        assert r["spans"]["llm.attempt"] == r["provider_calls"]
        assert r["spans"]["llm.attempt with status 429"] == r["rate_limited_429"]


def test_offline_envelopes_carry_the_agent_span_shape(results):
    spans = []
    for line in (ROOT / "out" / "after" / "envelopes-pypi-0.1.24.jsonl").read_text().splitlines():
        d = json.loads(line)
        if d["type"] == "span":
            spans += d["payload"]["items"]
    ops = {s["attributes"]["sentry.op"]["value"] for s in spans}
    assert {"gen_ai.invoke_agent", "gen_ai.chat", "gen_ai.execute_tool"} <= ops
    for s in spans:
        if s["attributes"]["sentry.op"]["value"].startswith("gen_ai."):
            assert s["attributes"]["gen_ai.conversation.id"]["value"] == "demo-conversation-1"
