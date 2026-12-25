# openminion-retry-trace

Harness and saved outputs for my entry in the DEV Sentry Agent Tracing Challenge: tracing an open source agent against a real Groq rate limit, before and after the fix for [openminion#717](https://github.com/openminion/openminion/issues/717) (Retry-After ignored on 429).

**The result, against a real provider:** Groq answers the agent's second model call with 429 and `Retry-After: 20`. openminion 0.1.23 waits 0.31 s and 0.61 s, gets two more 429s and loses the turn (284 tokens and a tool run thrown away). openminion 0.1.24, which carries the upstream fix (PR #795 by AliceMessi, not mine), waits 27.01 s for a 27 s header and answers. Model `openai/gpt-oss-20b` on Groq. Across 8 runs per version, 0.1.23 lost 6 of 6 turns that hit a 429 and 0.1.24 finished all 8 (`out/real-runs-tally.md`).

**The same thing, deterministic:** a local mock provider with a 2 s window. 0.1.23 retries after 0.31 s and 0.61 s and loses the run; 0.1.24 waits 2.01 s and finishes.

```text
                                          BEFORE 0.1.23                       AFTER 0.1.24
agent run finished                        NO                                  yes
provider calls                            4                                   3
calls answered 429                        3                                   1
retries sent before Retry-After elapsed   2                                   0
retry gaps (s) vs header                  0.31 (hdr 2) , 0.61 (hdr 2)         2.01 (hdr 2)
tokens wasted on a dead run               138                                 0
tool runs wasted                          1                                   0
```

## Run it

```bash
./scripts/setup.sh            # venv, deps, and published openminion 0.1.23 and 0.1.24 under .work/
.venv/bin/python compare.py   # the mock table above, no keys needed
.venv/bin/python -m pytest tests -q
```

No Sentry account is needed. Without `SENTRY_DSN` the run uses the local span counter for the result, and writes the exact envelopes the SDK would have sent to `out/envelopes-<variant>.jsonl`. Nothing leaves the machine. Set `SENTRY_DSN` to send the traces to your own project.

Real provider runs (Groq free tier):

```bash
GROQ_API_KEY=... .venv/bin/python run_real.py --variant pypi-0.1.23 --leave 100
GROQ_API_KEY=... .venv/bin/python run_real.py --variant pypi-0.1.24 --leave 100   # wait 60 s between runs
SENTRY_DSN=... GROQ_API_KEY=... ./scripts/send_to_sentry.sh   # two mock runs and two Groq runs; the post shows the Groq pair
```

How the limit is reached: the weather tool returns a 72 hour forecast (about 4.4k tokens), and right after it runs a "digest job" on the same API key sends one request sized to leave almost nothing of the minute's 8000 token budget (`--leave` tokens). The digest job is traced as its own span. The tool result carries a `generated_at` timestamp, because an identical result seemed to be served from Groq's prompt cache, which does not count toward the limit. Groq's limiter is not strict: in 4 of 16 runs no 429 came (one before the timestamp existed, three with the same budget state as runs that did get one). The runs in the post used `--leave 100`; the offline repeats in `out/real-repeats` used the default 40.

Other mock runs:

```bash
.venv/bin/python run.py --variant pypi-0.1.23                   # one run, full report
.venv/bin/python run.py --variant pypi-0.1.24 --turn-timeout 0  # no turn deadline, see below
.venv/bin/python run.py --variant pypi-0.1.24 --window 5        # a 5 s rate limit window
.venv/bin/python compare.py --before before --after after       # source tree cf210575 vs my unmerged patch
```

`before` and `after` need a local openminion checkout (`OPENMINION_REPO`). `scripts/prepare_variants.sh` skips them when it is missing.

## What is real and what is scripted

Real: openminion's LLM runtime (provider registry, OpenAI adapter, HTTP transport, the retry loop in `modules/llm/runtime/flow.py`), the Groq API and its 429s and headers in `run_real.py`, real sleeps, the Sentry SDK and its span payloads.

Scripted: the digest job is a deliberate setup that fills the token budget, and `harness/mock_provider.py` is a local OpenAI-compatible server for the keyless runs. The mock's first call returns a `get_weather` tool call, the next one opens a rate limit window (default 2 s) in which every call gets `429` plus `Retry-After: <seconds left>`, then it answers. The mock has no real LLM, so its token counts are scripted and no prices are attached.

## What gets traced

`invoke_agent` > `chat` > `llm.attempt` (one per HTTP attempt, my addition) and `execute_tool`, with the attributes from the Sentry manual instrumentation docs: `gen_ai.operation.name`, `gen_ai.agent.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `output_tokens`, `total_tokens`, `gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.tool.name`, `gen_ai.tool.call.arguments`, `gen_ai.tool.call.result`, and `gen_ai.conversation.id` via `sentry_sdk.ai.set_conversation_id()`. The retry facts are custom attributes on `llm.attempt`: `retry.attempt`, `retry.waited_s`, `retry.header_s`, `retry.early`. The failed run sets `agent.tokens_wasted` and `agent.tool_runs_wasted` and calls `capture_exception`.

A Sentry query that finds the bug in any project using this harness: `span.op:llm.attempt retry.early:true`. Put a metric monitor on its count, above 0.

## Smaller gotchas

- **Tools are off by default in openminion.** The first runs died with `EMPTY_PAYLOAD`: the model asked for a tool and openminion dropped the call, because `tool_policy.enable_tools` is false unless you turn it on.
- **SDK 3.x changed the span API.** `sentry_sdk.start_span(op=...)` raises a `TypeError` in 3.x. Spans come from `sentry_sdk.traces.start_span(name, attributes=...)`, and the op goes in the `sentry.op` attribute.
- **The published fix only waits inside a turn with a deadline** (maintainers' choice in the issue). `--turn-timeout 0` shows it: 2 calls, no early retry, run still fails. The harness runs the agent under openminion's `await_with_cancel`, as a real turn does.
- **Groq's first 429 can be slow.** It held one rejected request for 10.5 s. On the chat span alone that reads as a slow model; the attempt spans show it was a refusal.
- **A "429 for the first N calls" mock hides the bug,** because 0.1.23's third attempt succeeds. A time window models a real per-minute limit.

## Layout

| Path | What |
| :-- | :-- |
| `run_real.py` | one run against Groq, with the digest job, writes `out/result-real-<variant>.json` |
| `run.py` | one run against the mock provider, writes `out/result-<variant>.json` |
| `compare.py` | runs two builds against the mock and prints the table |
| `harness/agent.py` | the agent loop and the per-attempt span wrapper |
| `harness/mock_provider.py` | rate limited OpenAI-compatible server |
| `harness/tracing.py` | local span recorder plus Sentry init (real DSN or offline capture) |
| `tests/test_harness.py` | 8 tests, including the before/after assertions |
| `patches/0001-honor-retry-after.patch` | my earlier patch for #717 against openminion (Apache-2.0), never opened as a PR, superseded by upstream #795, kept only as a cross-check |
| `screenshots/` | the Sentry screenshots used in the post |
| `out/` | saved outputs: run logs, result JSON, the 16-run tally, and offline envelopes |

## Notes

- Upstream fixed #717 with PR #795 (AliceMessi, merged 19 Nov 2026, in 0.1.24). I measured that fix. My own patch is a different implementation and gives the same result on this task (`out/compare-source-trees.txt`).
- The `out/envelopes-*` files are scrubbed of the home directory and hostname, and the Groq organization id is redacted.
- openminion is Apache-2.0 and is installed from PyPI, not vendored here.

## License

MIT, for the code in this repository. See `LICENSE`.
