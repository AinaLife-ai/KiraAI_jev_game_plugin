#!/bin/sh
# Build the headless libmgba helper used by the Emerald GBA adapter.
# Alpine: installs libmgba-dev + gcc automatically (needs root/apk).
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/bridge/adapters/mgba_bridge.c"
OUT="$ROOT/bridge/adapters/mgba_bridge"
if [ ! -f /usr/include/mgba/core/core.h ]; then
  if command -v apk >/dev/null 2>&1; then
    apk add --no-cache libmgba libmgba-dev gcc
  else
    echo "缺少 libmgba 开发头文件（Debian/Ubuntu: apt-get install libmgba-dev gcc）" >&2
    exit 1
  fi
fi
command -v gcc >/dev/null 2>&1 || { echo "缺少 gcc" >&2; exit 1; }
gcc -O2 -Wall -Wextra -Wno-unused-parameter -Wno-unused-label -Wno-unused-variable \
  "$SRC" -lmgba -lpthread -o "$OUT"
chmod +x "$OUT"
echo "mGBA helper 已编译：$OUT"
