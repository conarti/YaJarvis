#!/usr/bin/env bash
set -eo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$ROOT/dist"
ZIP="$ROOT/dist/web-browser.zip"
rm -f "$ZIP"
(cd "$ROOT/integrations/web-browser/plugin" && zip -qr "$ZIP" plugin.json main.lua)
echo "Собран архив плагина: $ZIP"

if [ "${1:-}" = "deploy" ]; then
  HOST="${JARVIS_HOST:-http://192.168.0.129:8080}"
  PASS="${JARVIS_PASS:-$(/usr/bin/security find-generic-password -s YaJarvis-Midi -a panel -w)}"
  COOKIE="$(mktemp -t jarvis-cookie.XXXXXX)"
  trap 'rm -f "$COOKIE"' EXIT
  curl -fsS -c "$COOKIE" -H "X-Jarvis: 1" -H "Content-Type: application/json" \
    -d "{\"password\":\"$PASS\"}" "$HOST/api/login" >/dev/null
  curl -fsS -b "$COOKIE" -H "X-Jarvis: 1" -H "Content-Type: application/zip" \
    --data-binary "@$ZIP" -X POST "$HOST/api/plugins/upload"
  echo ""
fi
