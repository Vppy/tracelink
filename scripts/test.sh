#!/usr/bin/env bash
# Run the unit tests on Python 3.11 without needing the lab stack.
# Uses the host python3.11 if present, otherwise python:3.11-slim in Docker.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if command -v python3.11 >/dev/null 2>&1; then
  python3.11 -m pip install --quiet -r requirements-dev.txt
  python3.11 -m pytest -q "$@"
else
  echo "no host python3.11 -> running tests in python:3.11-slim" >&2
  docker run --rm -v "$ROOT:/work" -w /work \
    -e PIP_DISABLE_PIP_VERSION_CHECK=1 \
    python:3.11-slim sh -c "pip install --quiet -r requirements-dev.txt && pytest -q"
fi
