#!/usr/bin/env bash
# One time setup: venv, dependencies, the openminion builds under .work/
set -euo pipefail
cd "$(dirname "$0")/.."
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
./scripts/prepare_variants.sh
