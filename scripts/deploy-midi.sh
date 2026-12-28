#!/usr/bin/env bash
set -eo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -z "${JARVIS_HOST:-}" ]; then
  exec "$ROOT/scripts/deploy-all.sh" "$@"
fi
HOST="$JARVIS_HOST"
BIN="${1:-$ROOT/dist/jarvisd-latest-arm64}"

if [ ! -f "$BIN" ]; then
  echo "Бинарник не найден: $BIN" >&2
  exit 1
fi

PASS="${JARVIS_PASS:-$(/usr/bin/security find-generic-password -s YaJarvis-Midi -a panel -w)}"
COOKIE="$(mktemp -t jarvis-cookie.XXXXXX)"
trap 'rm -f "$COOKIE"' EXIT

curl -fsS -c "$COOKIE" -H "X-Jarvis: 1" -H "Content-Type: application/json" \
  -d "{\"password\":\"$PASS\"}" "$HOST/api/login" >/dev/null

for _ in $(seq 1 30); do
  BUSY=$(curl -fsS -b "$COOKIE" -H "X-Jarvis: 1" "$HOST/api/state" | python3 -c 'import sys,json; print("1" if json.load(sys.stdin)["speaker"]["talking"] else "0")')
  if [ "$BUSY" = "0" ]; then
    RES=$(curl -sS -b "$COOKIE" -H "X-Jarvis: 1" -H "Content-Type: application/octet-stream" \
      --data-binary "@$BIN" -X PUT "$HOST/api/update/upload")
    echo "Ответ загрузки: $RES"
    if echo "$RES" | grep -q '"ok":true'; then
      break
    fi
  fi
  echo "Колонка занята разговором, жду 2 с..."
  sleep 2
done

sleep 6
curl -fsS -c "$COOKIE" -H "X-Jarvis: 1" -H "Content-Type: application/json" \
  -d "{\"password\":\"$PASS\"}" "$HOST/api/login" >/dev/null
curl -fsS -b "$COOKIE" -H "X-Jarvis: 1" "$HOST/api/state" | python3 -c '
import sys, json
d = json.load(sys.stdin)
print("Активная версия на колонке:", d.get("version"))
'
