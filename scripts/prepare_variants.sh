#!/usr/bin/env bash
# Prepares the openminion builds the harness compares, under .work/.
#   pypi-0.1.23  published release, before the upstream fix (#795)
#   pypi-0.1.24  published release, with the upstream fix
# Those two need only pip. The optional source trees need an openminion checkout
# (default ~/oss/openminion, override with OPENMINION_REPO):
#   before = commit cf210575, after = cf210575 plus my own fix commit 3ffb3b3c
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
REPO="${OPENMINION_REPO:-$HOME/oss/openminion}"
BEFORE_REF="${BEFORE_REF:-cf210575}"
AFTER_REF="${AFTER_REF:-3ffb3b3c}"
PY="${PYTHON:-$HERE/.venv/bin/python}"
for v in 0.1.23 0.1.24; do
  rm -rf "$HERE/.work/pypi-$v"
  uv pip install -q --python "$PY" --target "$HERE/.work/pypi-$v" --no-deps "openminion==$v"
done
[ -d "$REPO/.git" ] || { echo "no openminion checkout at $REPO, skipping source trees"; exit 0; }
rm -rf "$HERE/.work/before" "$HERE/.work/after"
mkdir -p "$HERE/.work/before" "$HERE/.work/after"
git -C "$REPO" archive "$BEFORE_REF" | tar -x -C "$HERE/.work/before"
git -C "$REPO" archive "$AFTER_REF" | tar -x -C "$HERE/.work/after"
echo "before: $BEFORE_REF  after: $AFTER_REF"
