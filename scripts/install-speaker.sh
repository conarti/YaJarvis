#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TARGET_RAW="${1:-}"
if [ -z "$TARGET_RAW" ]; then
  echo "Использование: $0 <ip[:adb_port]>" >&2
  exit 1
fi

case "$TARGET_RAW" in
  *:*) ADB_TARGET="$TARGET_RAW"; HOST_IP="${TARGET_RAW%%:*}" ;;
  *)   ADB_TARGET="${TARGET_RAW}:5555"; HOST_IP="$TARGET_RAW" ;;
esac

ADB_BIN="${ADB_BIN:-$(command -v adb || echo /opt/homebrew/bin/adb)}"
BIN="${JARVIS_BIN:-$ROOT/dist/jarvisd-latest-arm64}"
SUP="${JARVIS_SUP:-$ROOT/dist/jarvis-supervisor-arm64}"
BLOBS="$ROOT/.buildkit/station-blobs"

if [ ! -f "$SUP" ] && [ -f "$BLOBS/jarvis-supervisor" ]; then
  SUP="$BLOBS/jarvis-supervisor"
fi

for f in \
  "$BIN" "$SUP" \
  "$BLOBS/vqe_tap-arm64.so" "$BLOBS/jarvis-vqe-arm64" "$BLOBS/jarvis-bio-arm64" "$BLOBS/spotcmd-arm64" \
  "$ROOT/models/wake.bin" "$ROOT/models/oww.bin" "$ROOT/models/wake_oww.bin" \
  "$ROOT/station/jarvisd.sh" "$ROOT/station/S98jarvisd"; do
  test -s "$f" || { echo "Не найден обязательный файл: $f" >&2; exit 1; }
done

PASS="${JARVIS_PASS:-$(/usr/bin/security find-generic-password -s YaJarvis-Midi -a panel -w)}"
PASS_HASH="$(/usr/sbin/htpasswd -nbB -C 10 "" "$PASS" | cut -d: -f2 | sed 's/^\$2y\$/\$2b\$/')"
TZ_NAME="${JARVIS_TZ:-Europe/Moscow}"

"$ADB_BIN" connect "$ADB_TARGET" >/dev/null
ARCH="$("$ADB_BIN" -s "$ADB_TARGET" shell 'id -u; uname -m; test -r /lib/ld-linux-aarch64.so.1 && echo arm64 || echo other' | tr -d '\r')"
UID_LINE="$(printf '%s\n' "$ARCH" | sed -n '1p')"
UNAME_LINE="$(printf '%s\n' "$ARCH" | sed -n '2p')"
USERLAND_LINE="$(printf '%s\n' "$ARCH" | sed -n '3p')"

if [ "$UID_LINE" != "0" ]; then
  echo "На колонке $ADB_TARGET нет root по ADB" >&2
  exit 1
fi
if [ "$UNAME_LINE" != "aarch64" ] || [ "$USERLAND_LINE" != "arm64" ]; then
  echo "Ожидалась колонка arm64, получено kernel=$UNAME_LINE userland=$USERLAND_LINE" >&2
  exit 1
fi

STAGE="/tmp/jarvis-setup-stage-$$"
TMP_LOCAL="$(mktemp -d -t jarvis-stage.XXXXXX)"
cleanup() {
  rm -rf "$TMP_LOCAL"
  "$ADB_BIN" -s "$ADB_TARGET" shell "rm -rf '$STAGE'" >/dev/null 2>&1 || true
}
trap cleanup EXIT

tr -d '\r' < "$ROOT/station/jarvisd.sh" > "$TMP_LOCAL/jarvisd.sh"
tr -d '\r' < "$ROOT/station/S98jarvisd" > "$TMP_LOCAL/S98jarvisd"
python3 - "$PASS_HASH" "$TZ_NAME" "$TMP_LOCAL/seed.json" <<'PY'
import json, sys
with open(sys.argv[3], "w", encoding="utf-8") as f:
    json.dump({"password_hash": sys.argv[1], "timezone": sys.argv[2]}, f)
PY

"$ADB_BIN" -s "$ADB_TARGET" shell "umask 077 && rm -rf '$STAGE' && mkdir -p '$STAGE'"

push_item() {
  "$ADB_BIN" -s "$ADB_TARGET" push "$1" "$STAGE/$2" >/dev/null
}

echo "Копирую прошивку и системные модули на $HOST_IP..."
push_item "$BIN" "jarvisd"
push_item "$SUP" "jarvis-supervisor"
push_item "$BLOBS/vqe_tap-arm64.so" "vqe_tap-arm64.so"
push_item "$BLOBS/jarvis-vqe-arm64" "jarvis-vqe-arm64"
push_item "$BLOBS/jarvis-bio-arm64" "jarvis-bio-arm64"
push_item "$BLOBS/spotcmd-arm64" "spotcmd"
push_item "$ROOT/models/wake.bin" "wake.bin"
push_item "$ROOT/models/oww.bin" "oww.bin"
push_item "$ROOT/models/wake_oww.bin" "wake_oww.bin"
push_item "$TMP_LOCAL/jarvisd.sh" "jarvisd.sh"
push_item "$TMP_LOCAL/S98jarvisd" "S98jarvisd"
push_item "$TMP_LOCAL/seed.json" "seed.json"

CORE_JSON="$("$ADB_BIN" -s "$ADB_TARGET" shell "chmod 700 '$STAGE/jarvisd' '$STAGE/jarvis-supervisor' && '$STAGE/jarvisd' core-info" | tr -d '\r')"
VERSION="$(printf '%s' "$CORE_JSON" | python3 -c 'import sys,json; print(json.load(sys.stdin)["version"])')"
DIGEST="$(shasum -a 256 "$BIN" | awk '{print $1}')"

cat > "$TMP_LOCAL/remote-install.sh" <<EOF
set -eu
d=/data/opt/jarvisd
s='$STAGE'
mkdir -p "\$d"
rm -f "\$d/update-rust.json" "\$d/jarvisd.prev-rust"
cp "\$s/jarvisd" "\$d/jarvisd.next-rust"
chmod 755 "\$d/jarvisd.next-rust"
cp "\$s/jarvis-supervisor" "\$d/jarvis-supervisor.new"
chmod 755 "\$d/jarvis-supervisor.new"
for name in wake.bin oww.bin wake_oww.bin; do
  test -e "\$d/\$name" || cp "\$s/\$name" "\$d/\$name"
done
new_tap="\$(sha256sum "\$s/vqe_tap-arm64.so" | awk '{print \$1}')"
old_tap=""
if [ -f "\$d/vqe_tap.so" ]; then
  old_tap="\$(sha256sum "\$d/vqe_tap.so" | awk '{print \$1}')"
fi
tap_changed=0
if [ "\$new_tap" != "\$old_tap" ]; then
  cp "\$s/vqe_tap-arm64.so" "\$d/vqe_tap.so.new"
fi
cp "\$s/spotcmd" "\$d/spotcmd"
chmod 755 "\$d/spotcmd"
cp "\$s/jarvis-vqe-arm64" "\$d/jarvis-vqe.new"
chmod 755 "\$d/jarvis-vqe.new"
cp "\$s/jarvis-bio-arm64" "\$d/jarvis-bio.new"
chmod 755 "\$d/jarvis-bio.new"

init=/etc/init.d/S98jarvisd
if [ -e /etc/init.d/S97quasar ]; then
  init=/etc/init.d/S96jarvisd
fi
if [ ! -f "\$init" ]; then
  mount -o remount,rw /
  cp "\$s/S98jarvisd" "\$init.tmp"
  chmod 755 "\$init.tmp"
  mv -f "\$init.tmp" "\$init"
  mount -o remount,ro /
fi

if [ -x "\$d/jarvisd.sh" ]; then
  "\$d/jarvisd.sh" stop || true
fi
rm -f /tmp/jarvisd/port /tmp/jarvisd/rust.ready
cp "\$s/jarvisd.sh" "\$d/jarvisd.sh"
chmod 755 "\$d/jarvisd.sh"
mv "\$d/jarvis-supervisor.new" "\$d/jarvis-supervisor"
mv -f "\$d/jarvis-vqe.new" "\$d/jarvis-vqe"
mv -f "\$d/jarvis-bio.new" "\$d/jarvis-bio"
if [ -f "\$d/vqe_tap.so.new" ]; then
  mv "\$d/vqe_tap.so.new" "\$d/vqe_tap.so"
  tap_changed=1
fi
cp "\$s/seed.json" "\$d/seed.json"
chmod 600 "\$d/seed.json"
rm -f "\$d/disabled" "\$d/update-rust.error"
printf '{"version":"%s","sha256":"%s"}' '$VERSION' '$DIGEST' > "\$d/update-rust.tmp"
mv "\$d/update-rust.tmp" "\$d/update-rust.json"
sync
"\$d/jarvisd.sh" boot
echo "tap_changed=\$tap_changed"
EOF

push_item "$TMP_LOCAL/remote-install.sh" "remote-install.sh"
OUT="$("$ADB_BIN" -s "$ADB_TARGET" shell "sh '$STAGE/remote-install.sh'" | tr -d '\r')"
echo "$OUT"

PANEL_IP="$("$ADB_BIN" -s "$ADB_TARGET" shell "ip -4 -o addr show wlan0 2>/dev/null | awk '{print \$4}' | cut -d/ -f1" | tr -d '\r')"
if [ -z "$PANEL_IP" ]; then
  PANEL_IP="$HOST_IP"
fi

echo "Жду запуска панели на $PANEL_IP ..."
for _ in $(seq 1 35); do
  PORT="$("$ADB_BIN" -s "$ADB_TARGET" shell "cat /tmp/jarvisd/port 2>/dev/null || true" | tr -d '\r[:space:]')"
  PORTS="${PORT:-8080 8088 8081 8090}"
  for P in $PORTS; do
    if RES="$(curl --noproxy '*' -fsS -m 2 "http://$PANEL_IP:$P/healthz" 2>/dev/null)"; then
      if printf '%s' "$RES" | python3 -c "import sys,json; d=json.load(sys.stdin); sys.exit(0 if d.get('ready') and d.get('version')=='$VERSION' else 1)"; then
        echo "Готово (http://$PANEL_IP:$P/): $RES"
        exit 0
      fi
    fi
  done
  sleep 1
done

echo "Панель не ответила за 35 секунд" >&2
exit 1
