#!/bin/sh
# Build the libmgba helpers used by the Emerald GBA adapter.
#   mgba_bridge      headless (no SDL dependency)
#   mgba_bridge_sdl  SDL2 window variant (built when sdl2-dev is available)
# Alpine: installs libmgba-dev + gcc automatically (needs root/apk).
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/bridge/adapters/mgba_bridge.c"
OUT="$ROOT/bridge/adapters/mgba_bridge"
OUT_SDL="$ROOT/bridge/adapters/mgba_bridge_sdl"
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

# Optional SDL2 window variant (used when "显示 mGBA 模拟器窗口" is enabled).
SDL_FLAGS=""
if command -v pkg-config >/dev/null 2>&1; then
  SDL_FLAGS="$(pkg-config --cflags --libs sdl2 2>/dev/null || true)"
fi
if [ -z "$SDL_FLAGS" ] && command -v apk >/dev/null 2>&1; then
  apk add --no-cache sdl2-dev >/dev/null 2>&1 || true
  if command -v pkg-config >/dev/null 2>&1; then
    SDL_FLAGS="$(pkg-config --cflags --libs sdl2 2>/dev/null || true)"
  fi
fi
if [ -n "$SDL_FLAGS" ]; then
  # shellcheck disable=SC2086
  gcc -O2 -Wall -Wextra -Wno-unused-parameter -Wno-unused-label -Wno-unused-variable \
    -DHAVE_SDL2 "$SRC" $SDL_FLAGS -lmgba -lpthread -o "$OUT_SDL"
  chmod +x "$OUT_SDL"
  echo "mGBA 窗口版 helper 已编译：$OUT_SDL"
else
  echo "未找到 SDL2 开发库，跳过窗口版（无头版仍可用；需要窗口模式请安装 sdl2-dev）"
fi
