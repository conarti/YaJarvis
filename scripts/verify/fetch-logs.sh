#!/bin/sh
# Read-only fetch of live logs and the diagnostic report. See fetch-logs.py --help.
# Usage: scripts/verify/fetch-logs.sh <host[:port]> [--out DIR] [--lines N] [--src jarvis|alice|media|all]
set -eu
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$DIR/fetch-logs.py" "$@"
