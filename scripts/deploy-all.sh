#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CONF="${JARVIS_SPEAKERS_CONF:-$ROOT/scripts/speakers.conf}"
BIN="${1:-$ROOT/dist/jarvisd-latest-arm64}"
FILTER="${JARVIS_TARGETS:-}"

if [ ! -f "$BIN" ]; then
  echo "Бинарник не найден: $BIN" >&2
  exit 1
fi
if [ ! -f "$CONF" ]; then
  echo "Список колонок не найден: $CONF" >&2
  exit 1
fi

PASS="${JARVIS_PASS:-$(/usr/bin/security find-generic-password -s YaJarvis-Midi -a panel -w)}"
TMP_DIR="$(mktemp -d -t jarvis-deploy.XXXXXX)"
trap 'rm -rf "$TMP_DIR"' EXIT

CURL=(curl --noproxy '*')

resolve_panel() {
  local ip="$1" mdns="$2" host port
  for host in "$ip" "$mdns"; do
    [ -n "$host" ] || continue
    for port in 8080 8088 8081 8090; do
      if "${CURL[@]}" -fsS -m 2 "http://$host:$port/healthz" >/dev/null 2>&1; then
        printf 'http://%s:%s' "$host" "$port"
        return 0
      fi
    done
  done
  return 1
}

deploy_one() {
  local id="$1" label="$2" ip="$3" mdns="$4"
  local cookie="$TMP_DIR/cookie-$id"
  local base

  if ! base="$(resolve_panel "$ip" "$mdns")"; then
    echo "[$label] Не удалось достучаться до панели ($ip / $mdns)" >&2
    return 1
  fi

  "${CURL[@]}" -fsS -c "$cookie" -H "X-Jarvis: 1" -H "Content-Type: application/json" \
    -d "{\"password\":\"$PASS\"}" "$base/api/login" >/dev/null

  local uploaded=0
  for _ in $(seq 1 30); do
    local busy
    busy="$("${CURL[@]}" -fsS -b "$cookie" -H "X-Jarvis: 1" "$base/api/state" | python3 -c 'import sys,json; print("1" if json.load(sys.stdin)["speaker"]["talking"] else "0")')"
    if [ "$busy" = "0" ]; then
      local res
      res="$("${CURL[@]}" -sS -b "$cookie" -H "X-Jarvis: 1" -H "Content-Type: application/octet-stream" \
        --data-binary "@$BIN" -X PUT "$base/api/update/upload")"
      if printf '%s' "$res" | grep -q '"ok":true'; then
        uploaded=1
        break
      fi
      if printf '%s' "$res" | grep -q 'Остановите разговор и музыку'; then
        echo "[$label] Играет музыка или активен Bluetooth, перехожу на атомарную выкатку по SSH..."
        break
      fi
      echo "[$label] Ответ загрузки ($base): $res" >&2
    else
      echo "[$label] Колонка в диалоге, жду 2 с..."
    fi
    sleep 2
  done

  if [ "$uploaded" != "1" ]; then
    echo "[$label] Панель занята музыкой/Bluetooth, обновляю атомарно по SSH..."
    cat "$BIN" | ssh -p 2222 -o ConnectTimeout=6 "root@$ip" 'cat > /data/opt/jarvisd/.jarvisd.deploy && chmod 755 /data/opt/jarvisd/.jarvisd.deploy && mv -f /data/opt/jarvisd/.jarvisd.deploy /data/opt/jarvisd/jarvisd && sync'
    ssh -p 2222 -o ConnectTimeout=6 "root@$ip" 'nohup /data/opt/jarvisd/jarvisd.sh restart </dev/null >/dev/null 2>&1 &'
  fi

  sleep 5
  local host="${base#http://}"
  host="${host%%:*}"
  local new_base=""
  for _ in $(seq 1 25); do
    if new_base="$(resolve_panel "$host" "$mdns")"; then
      if "${CURL[@]}" -fsS -m 2 "$new_base/healthz" | python3 -c 'import sys,json; sys.exit(0 if json.load(sys.stdin).get("ready") else 1)' 2>/dev/null; then
        break
      fi
    fi
    sleep 1
  done

  if [ -z "$new_base" ]; then
    echo "[$label] Панель не поднялась после перезапуска" >&2
    return 1
  fi

  local ver
  ver="$("${CURL[@]}" -fsS -m 3 "$new_base/healthz" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("version"), "(mic=" + str(d.get("mic")) + ")")')"
  echo "[$label] Обновлена ($new_base) -> $ver"
}

PIDS=()
NAMES=()
while IFS='|' read -r id label ip mdns; do
  case "$id" in ''|\#*) continue ;; esac
  if [ -n "$FILTER" ]; then
    case ",$FILTER," in *,"$id",*) ;; *) continue ;; esac
  fi
  (
    deploy_one "$id" "$label" "$ip" "$mdns"
  ) >"$TMP_DIR/out-$id.log" 2>&1 &
  PIDS+=("$!")
  NAMES+=("$id:$label")
done < "$CONF"

if [ "${#PIDS[@]}" -eq 0 ]; then
  echo "Нет выбранных колонок для деплоя" >&2
  exit 1
fi

FAIL=0
for i in "${!PIDS[@]}"; do
  pid="${PIDS[$i]}"
  entry="${NAMES[$i]}"
  id="${entry%%:*}"
  if ! wait "$pid"; then
    FAIL=1
  fi
  cat "$TMP_DIR/out-$id.log"
done

exit "$FAIL"
