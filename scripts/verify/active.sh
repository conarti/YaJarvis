#!/bin/sh
# Active checks on the Mini only. See active.py.
set -eu
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$DIR/active.py" "$@"
