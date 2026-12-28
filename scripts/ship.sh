#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
"$ROOT/scripts/build-midi.sh" "$@"
"$ROOT/scripts/deploy-all.sh" "$ROOT/dist/jarvisd-latest-arm64"
