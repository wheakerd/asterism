#!/usr/bin/env bash
# Put the default position table in the target project's root and create the .asterism/ state directory.
# Usage: scripts/init-project.sh [project root]      (default: current directory; existing files are kept)
set -euo pipefail
here="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec "$here/bin/asterism" init --root "${1:-$PWD}"
