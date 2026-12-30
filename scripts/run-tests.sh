#!/usr/bin/env bash
# Run all automated tests. Sessions, claude, orca and tmux are replaced by the stubs in tests/stubs/,
# so no real session is ever started.
# Usage: scripts/run-tests.sh [extra unittest arguments]
#        PYTHON=python3.13 scripts/run-tests.sh [extra unittest arguments]      run with another interpreter
# With PYTHON set, the script puts a python3 that points at it into a temporary directory and puts that
# directory first on PATH, so the test process, bin/asterism and the stubs all use the same interpreter.
# The temporary directory is removed when the script ends. Nothing is installed.
set -euo pipefail
here="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$here"
if [ -n "${PYTHON:-}" ]; then
  py="$(command -v "$PYTHON")" || { echo "interpreter not found: $PYTHON" >&2; exit 2; }
  shim="$(mktemp -d "${TMPDIR:-/tmp}/asterism-python-XXXXXX")"
  trap 'rm -rf "$shim"' EXIT
  ln -s "$py" "$shim/python3"
  export PATH="$shim:$PATH"
fi
echo "interpreter: $(command -v python3) ($(python3 --version 2>&1))" >&2
PYTHONPATH="$here/lib" python3 -m unittest discover -s tests -t . "$@"
