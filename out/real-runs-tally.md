# Every real Groq run (21 to 22 Dec 2026)

Setup: `openai/gpt-oss-20b` on Groq's free tier (8000 tokens per minute), the
weather tool returns a 72 hour forecast (~4.4k tokens), and a digest job on the same API key
spends the rest of the minute's budget right after the tool runs. Turn deadline 60 s.
Rows 1 to 5 ran before the tool result carried a `generated_at` timestamp (see note a);
rows 6 to 16 use the final setup.
"Header" is Groq's `Retry-After`. "Waited" is the time between the 429 arriving and the
next request leaving (Sentry `retry.waited_s`), or start to start where marked `s2s`.

| # | Where | openminion | 429s | Header (s) | Waited (s) | Turn |
| :-- | :-- | :-- | :-- | :-- | :-- | :-- |
| 1 | Sentry project 1 | 0.1.23 | 3 | 31, 29, 31 | 0.44, 0.76 (s2s) | lost |
| 2 | Sentry project 1 | 0.1.24 | 1 | 31 | 31.15 (s2s) | finished |
| 3 | offline repeat | 0.1.23 | 3 | 31, 30, 30 | 0.42, 0.77 (s2s) | lost |
| 4 | offline repeat | 0.1.24 | 1 | 31 | 31.13 (s2s) | finished |
| 5 | offline repeat | 0.1.23 | 0 | none | none | finished (no 429, see note a) |
| 6 | offline repeat | 0.1.24 | 1 | 31 | 31.17 (s2s) | finished |
| 7 | Sentry project 2 | 0.1.23 | 3 | 30, 30, 28 | 0.308, 0.609 | lost |
| 8 | Sentry project 2 | 0.1.24 | 1 | 32 | 32.007 | finished |
| 9 | offline repeat | 0.1.23 | 3 | 31, 31, 30 | 0.71, 0.79 (s2s) | lost |
| 10 | offline repeat | 0.1.24 | 1 | 30 | 30.01 | finished |
| 11 | offline repeat | 0.1.23 | 0 | none | none | finished (no 429, note b) |
| 12 | offline repeat | 0.1.24 | 0 | none | none | finished (no 429, note b) |
| 13 | offline repeat | 0.1.23 | 3 | 31, 30, 30 | 0.31, 0.61 | lost |
| 14 | offline repeat | 0.1.24 | 0 | none | none | finished (no 429, note b) |
| 15 | Sentry project 3 (the post) | 0.1.23 | 3 | 20, 20, 19 | 0.309, 0.609 | lost |
| 16 | Sentry project 3 (the post) | 0.1.24 | 1 | 27 | 27.014 | finished |

Totals: 8 runs per version. A 429 landed in 6 of 8 runs for each.
- 0.1.23: 6 of 6 turns that hit a 429 were lost. 12 of 12 retries went out before the header.
- 0.1.24: 6 of 6 turns that hit a 429 waited about as long as the header asked and finished
  (rows 2, 4 and 6 are start to start, so they only show the wait was close to the header). 8 of 8 turns finished.

Notes
- a. Run 5 came right after run 4, which had sent the identical tool result successfully.
  I believe Groq served it from its prompt cache; Groq documents that cached tokens do not
  count toward rate limits.
  After this the tool result carries a `generated_at` timestamp, as a real API response would.
- b. Runs 11, 12 and 14: same budget state as the runs that got a 429 (the digest job left
  roughly 300 tokens), yet Groq let a ~4.4k token request through. Groq's limiter is not a
  strict counter. I report these as they happened.
- Runs 1 to 6 were not saved as files (the folder was reset when the waited_s measurement
  changed). Their numbers come from the terminal output at the time and cannot be checked
  from this repo. Counting only the saved or Sentry rows (7 to 16): 0.1.23 lost 4 of 4 turns
  that hit a 429, and 0.1.24 finished 5 of 5. Runs 9 to 14 are in
  `out/real-repeats/run1..3`. Runs 7, 8, 15 and 16 are in Sentry.
- Runs 15 and 16 used `--leave 100`; the offline repeats used the default 40.
