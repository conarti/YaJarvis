#!/bin/sh
# Read-only smoke check of a YaJarvis speaker. See smoke.py --help.
# Usage: scripts/verify/smoke.sh <host[:port]> [--out DIR] [--label NAME] [--expect-version V]
set -eu
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$DIR/smoke.py" "$@"
