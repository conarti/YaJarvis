#!/usr/bin/env bash
set -eo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

default_version() {
  local base
  base="$(git tag -l 'v[0-9]*.[0-9]*.[0-9]*' --sort=-v:refname 2>/dev/null | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1 | sed 's/^v//')"
  if [ -n "$base" ]; then
    echo "${base}-r1"
  else
    git describe --tags --always --dirty 2>/dev/null | sed 's/^v//'
  fi
}

VERSION="${1:-$(default_version)}"
[[ "$VERSION" =~ ^[0-9][0-9A-Za-z._+-]{0,63}$ ]] || { echo "Укажите версию выпуска"; exit 1; }
KIT="$ROOT/.buildkit"
BLOBS="$KIT/station-blobs"

if [ ! -x "$KIT/ziglang/zig" ] || [ ! -d "$BLOBS" ]; then
  echo "Не найден локальный тулчейн в $KIT" >&2
  exit 1
fi

export PATH="$KIT/bin:$PATH"
export ZIG="$KIT/ziglang/zig"
export ZIG_GLOBAL_CACHE_DIR="$KIT/zig-cache"
export ZIG_LOCAL_CACHE_DIR="$KIT/zig-local"
export JARVIS_ZIG_TARGET="aarch64-linux-musl"
export JARVIS_ZIG_CPU=""
export JARVIS_CMAKE_CPU="aarch64"
export CMAKE_POLICY_VERSION_MINIMUM="3.5"
export CC_aarch64_unknown_linux_musl="$BLOBS/cc"
export AR_aarch64_unknown_linux_musl="$BLOBS/ar"
export JARVIS_CMAKE_CC="$BLOBS/cc"
export JARVIS_CMAKE_AR="$BLOBS/ar"
export CMAKE_TOOLCHAIN_FILE_aarch64_unknown_linux_musl="$ROOT/scripts/aarch64-musl.cmake"
export CMAKE_GENERATOR_aarch64_unknown_linux_musl="Ninja"

export JARVIS_TAP_ARMHF_PATH="$BLOBS/vqe_tap-armhf.so"
export JARVIS_TAP_ARM64_PATH="$BLOBS/vqe_tap-arm64.so"
export JARVIS_VQE_ARMHF_PATH="$BLOBS/jarvis-vqe-armhf"
export JARVIS_VQE_ARM64_PATH="$BLOBS/jarvis-vqe-arm64"
export JARVIS_BIO_ARMHF_PATH="$BLOBS/jarvis-bio-armhf"
export JARVIS_BIO_ARM64_PATH="$BLOBS/jarvis-bio-arm64"
export JARVIS_RNNT_PATH="$BLOBS/rnnt-midi"
export JARVIS_SPOTCMD_ARM64_PATH="$BLOBS/spotcmd-arm64"
export JARVIS_SPOTCMD_ARMHF_PATH="$BLOBS/spotcmd"
export JARVIS_MINI1_PCM_PATH="$BLOBS/mini1-pcm"

for f in \
  "$JARVIS_TAP_ARMHF_PATH" "$JARVIS_TAP_ARM64_PATH" \
  "$JARVIS_VQE_ARMHF_PATH" "$JARVIS_VQE_ARM64_PATH" \
  "$JARVIS_BIO_ARMHF_PATH" "$JARVIS_BIO_ARM64_PATH" \
  "$JARVIS_RNNT_PATH" "$JARVIS_SPOTCMD_ARM64_PATH" \
  "$JARVIS_SPOTCMD_ARMHF_PATH" "$JARVIS_MINI1_PCM_PATH"; do
  test -s "$f" || { echo "Отсутствует файл сборки: $f" >&2; exit 1; }
done

if [ "${SKIP_UI:-0}" != "1" ]; then
  npm run build:panel
fi

export JARVIS_UI="$ROOT/build/ui/panel"
export JARVIS_VERSION="$VERSION"
export JARVIS_REPO="conarti/YaJarvis"

if [ "${CHECK_ONLY:-0}" = "1" ]; then
  (cd jarvis && cargo check --locked --target aarch64-unknown-linux-musl -p jarvis -p jarvis-station)
  exit 0
fi

(cd jarvis && cargo build --locked --release --target aarch64-unknown-linux-musl -p jarvis -p jarvis-station)

mkdir -p "$ROOT/dist"
OUT="$ROOT/dist/jarvisd-${VERSION}-arm64"
SUPERVISOR="$ROOT/dist/jarvis-supervisor-${VERSION}-arm64"
for artifact in "$OUT" "$OUT.json" "$SUPERVISOR"; do
  if [[ -e "$artifact" || -L "$artifact" ]]; then
    echo "Файл уже существует. Выберите новый номер сборки." >&2
    exit 1
  fi
done
release="$ROOT/jarvis/target/aarch64-unknown-linux-musl/release"
cp -n "$release/jarvis" "$OUT"
cp -n "$release/jarvis-supervisor" "$SUPERVISOR"
python3 scripts/neon_release.py describe "$OUT" "$VERSION"
file "$OUT" "$SUPERVISOR"
shasum -a 256 "$OUT" "$SUPERVISOR" > "$OUT.sha256"
cat "$OUT.sha256"
