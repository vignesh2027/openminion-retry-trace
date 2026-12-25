#!/usr/bin/env bash
# Send the four runs the post shows to Sentry: mock before/after, then
# Groq before/after. Needs SENTRY_DSN and GROQ_API_KEY in the environment.
# The 65 s pauses let Groq's per-minute token budget refill between runs.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${SENTRY_DSN:?set SENTRY_DSN}"
: "${GROQ_API_KEY:?set GROQ_API_KEY}"
PY=.venv/bin/python

$PY run.py --variant pypi-0.1.23 --conversation mock-before | tee out/run-mock-pypi-0.1.23.txt
$PY run.py --variant pypi-0.1.24 --conversation mock-after  | tee out/run-mock-pypi-0.1.24.txt
sleep 65
$PY run_real.py --variant pypi-0.1.23 --leave 100 --conversation groq-before | tee out/run-real-pypi-0.1.23.txt
sleep 65
$PY run_real.py --variant pypi-0.1.24 --leave 100 --conversation groq-after  | tee out/run-real-pypi-0.1.24.txt
