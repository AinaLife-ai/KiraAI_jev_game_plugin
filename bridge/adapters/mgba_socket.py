"""mGBA adapter — headless libmgba helper (Pokémon Emerald / Gen 3).

The helper (`mgba_bridge.c`) is compiled against libmgba and runs a real GBA
emulator in-process: it owns the ROM/save, renders frames and exposes a small
local line protocol for memory reads, key presses, savestates and screenshots.
No external mGBA Lua socket server is needed.

Config defaults target Pokémon Emerald (BPEE, vanilla addresses verified against
the pret/pokeemerald symbol map).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

from .gen3_data import ITEM_NAMES, MAP_NAMES, MOVE_NAMES, SPECIES_NAMES

log = logging.getLogger("kira_game_agent.adapter.mgba")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9999
CONNECT_TIMEOUT = 1.0
READ_TIMEOUT = 20.0

# Vanilla Emerald (BPEE) RAM symbols from pret/pokeemerald's linker map.
EMERALD = {
    "saveblock1_ptr": 0x03005D8C,
    "main_in_battle": 0x030026F9,
    "saveblock2_ptr": 0x03005D90,
    "player_party_count": 0x020244E9,
    "player_party": 0x020244EC,
    "battle_type_flags": 0x02022FEC,
    "battler_party_indexes": 0x0202406E,
    "battle_mons": 0x02024084,
    "battle_struct": 0x0202449C,
    "displayed_battle": 0x02022E2C,
    "battle_comm": 0x02024332,
    "move_cursor": 0x020244B0,
    "string_var4": 0x02021FC4,
    "map_header": 0x02037318,
    "object_events": 0x02037350,
    "backup_map_layout": 0x03005DC0,
    "player_avatar": 0x02037590,
}

# SaveBlock1 offsets (include/global.h)
SB1_POS = 0x00
SB1_LOCATION = 0x04
SB1_MAP_LAYOUT = 0x32
SB1_PARTY_COUNT = 0x234
SB1_PARTY = 0x238
SB1_MONEY = 0x490
SB1_PC_ITEMS = 0x498
SB1_BAG_ITEMS = 0x560
SB1_BAG_KEY = 0x5D8
SB1_BAG_BALLS = 0x650
SB1_BAG_TMHM = 0x690
SB1_BAG_BERRIES = 0x790
SB1_FLAGS = 0x1270

# Gen 3 substruct order table (personality % 24) -> which type is in slot 0..3.
SUBSTRUCT_ORDER = [
    (0, 1, 2, 3), (0, 1, 3, 2), (0, 2, 1, 3), (0, 3, 1, 2),
    (0, 2, 3, 1), (0, 3, 2, 1), (1, 0, 2, 3), (1, 0, 3, 2),
    (2, 0, 1, 3), (3, 0, 1, 2), (2, 0, 3, 1), (3, 0, 2, 1),
    (1, 2, 0, 3), (1, 3, 0, 2), (2, 1, 0, 3), (3, 1, 0, 2),
    (2, 3, 0, 1), (3, 2, 0, 1), (1, 2, 3, 0), (1, 3, 2, 0),
    (2, 1, 3, 0), (3, 1, 2, 0), (2, 3, 1, 0), (3, 2, 1, 0),
]

DIR_NAMES = {1: "south", 2: "north", 3: "west", 4: "east"}

KEY_MAP = {
    "confirm": "A", "cancel": "B", "menu": "Start",
    "move_up": "Up", "move_down": "Down", "move_left": "Left", "move_right": "Right",
    "a": "A", "b": "B", "start": "Start", "select": "Select",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "l": "L", "r": "R", "wait": "wait",
}

# Serializes helper compilation across adapters/engines (two sessions starting
# mGBA at the same time must not race on the same output binary).
_BUILD_LOCK = threading.Lock()

# Basic English Gen 3 charmap (enough for battle text names on English ROMs).
_CHARMAP = {0x00: " "}
for _i, _ch in enumerate("0123456789"):
    _CHARMAP[0xA1 + _i] = _ch
_CHARMAP.update({
    0xAB: "!", 0xAC: "?", 0xAD: ".", 0xAE: "-", 0xAF: "·", 0xB0: "…",
    0xB1: "“", 0xB2: "”", 0xB3: "‘", 0xB4: "'", 0xB5: "♂", 0xB6: "♀",
    0xB7: "¥", 0xB8: ",", 0xB9: "×", 0xBA: "/", 0xF0: ":", 0xFF: "$",
})
for _i in range(26):
    _CHARMAP[0xBB + _i] = chr(ord("A") + _i)
    _CHARMAP[0xD5 + _i] = chr(ord("a") + _i)


def decode_gen3_text(data: bytes) -> str:
    """Decode plain Gen 3 text; stops at 0xFF/EOS; unknown codes skipped."""
    out = []
    i = 0
    n = len(data)
    while i < n:
        b = data[i]
        if b in (0xFF, 0x00):
            break
        if b in (0xFA, 0xFB, 0xFC, 0xFD, 0xFE):
            i += 1
            if b == 0xFC and i < n:
                i += 1
            continue
        ch = _CHARMAP.get(b)
        if ch:
            out.append(ch)
        i += 1
    return "".join(out).strip()


def _u16(buf: bytes, off: int) -> int:
    if off + 2 > len(buf):
        return 0
    return struct.unpack_from("<H", buf, off)[0]


def _s16(buf: bytes, off: int) -> int:
    if off + 2 > len(buf):
        return 0
    return struct.unpack_from("<h", buf, off)[0]


def _u32(buf: bytes, off: int) -> int:
    if off + 4 > len(buf):
        return 0
    return struct.unpack_from("<I", buf, off)[0]


def _parse_party_mon(raw: bytes) -> Optional[dict]:
    if len(raw) < 100:
        return None
    personality = _u32(raw, 0)
    ot_id = _u32(raw, 4)
    key = personality ^ ot_id
    secure = bytearray(raw[32:80])
    for off in range(0, 48, 4):
        word = struct.unpack_from("<I", secure, off)[0] ^ key
        struct.pack_into("<I", secure, off, word)
    slot_for_type = SUBSTRUCT_ORDER[personality % 24]
    slots = [bytes(secure[i * 12:(i + 1) * 12]) for i in range(4)]
    # The table maps substruct type -> slot index (not slot -> type).
    by_type = {t: slots[slot_for_type[t]] for t in range(4)}
    growth = by_type.get(0, b"\0" * 12)
    attacks = by_type.get(1, b"\0" * 12)
    species_id = _u16(growth, 0)
    if species_id == 0:
        return None
    pp_bonus = growth[8] if len(growth) > 8 else 0
    moves = []
    for i in range(4):
        mid = _u16(attacks, i * 2)
        if not mid:
            continue
        pp = attacks[8 + i] if len(attacks) > 8 + i else 0
        bonus = (pp_bonus >> (2 * i)) & 3
        moves.append({
            "id": mid,
            "name": MOVE_NAMES.get(mid, f"Move{mid}"),
            "pp": int(pp) + int(bonus),
            "max_pp": int(pp) + int(bonus),
        })
    return {
        "species": SPECIES_NAMES.get(species_id, f"Species{species_id}"),
        "species_id": species_id,
        "level": raw[84],
        "hp": _u16(raw, 86),
        "max_hp": _u16(raw, 88),
        "status": _u32(raw, 80),
        "moves": moves,
    }


def _parse_battle_mon(raw: bytes) -> Optional[dict]:
    if len(raw) < 0x58:
        return None
    species_id = _u16(raw, 0)
    if species_id == 0:
        return None
    moves = []
    for i in range(4):
        mid = _u16(raw, 0x0C + i * 2)
        pp = raw[0x24 + i]
        if mid or pp:
            moves.append({
                "id": mid,
                "name": MOVE_NAMES.get(mid, f"Move{mid}") if mid else "-",
                "pp": pp,
            })
    return {
        "species": SPECIES_NAMES.get(species_id, f"Species{species_id}"),
        "species_id": species_id,
        "level": raw[0x2A],
        "hp": _u16(raw, 0x28),
        "max_hp": _u16(raw, 0x2C),
        "status": _u32(raw, 0x4C),
        "moves": moves,
    }



def _load_cn_charmap() -> dict[bytes, str]:
    """Load the Chinese Emerald variable-length charmap (1-2 byte codes)."""
    path = Path(__file__).with_name("emerald_cn_charmap.txt")
    table: dict[bytes, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if not key or len(key) % 2:
                continue
            try:
                table[bytes.fromhex(key)] = val
            except ValueError:
                continue
    except Exception:  # noqa: BLE001
        pass
    return table


_CN_CHARMAP = _load_cn_charmap()
_CN_CTRL = {
    "{切页}": "\n", "{换行}": "\n", "{滚行}": "\n", "{结束}": "",
    "{PKMN}": "PKMN", "{POKEBLOCK}": "POKéBLOCK", "{PK}": "PK", "{MN}": "MN",
    "{PO}": "PO", "{KE}": "KE", "{BL}": "BL", "{OC}": "OC", "{K}": "K",
    "{Lv}": "Lv", "{er}": "er",
}


def decode_emerald_text(data: bytes, max_bytes: int = 1600) -> str:
    """Decode Emerald message bytes using the Chinese/Gen3 mixed charmap.

    Chinese characters are 2-byte big-endian codes (0x01xx..0x1Exx) while
    ASCII/punctuation/control codes are single bytes; some tokens such as
    PKMN are multi-byte. 2-byte matches take priority (high byte < 0x20).
    """
    if not data:
        return ""
    out = []
    i = 0
    n = min(len(data), max_bytes)
    while i < n:
        b = data[i]
        if b == 0xFF:
            break
        if i + 2 <= n and data[i:i + 2] in _CN_CHARMAP:
            out.append(_CN_CHARMAP[data[i:i + 2]])
            i += 2
            continue
        one = _CN_CHARMAP.get(data[i:i + 1])
        if one is not None:
            out.append(one)
        else:
            # fall back to standard Gen3 single-byte map if available
            ch = _CHARMAP.get(b)
            if ch is not None:
                out.append(ch)
            elif b >= 0x20 and b < 0x7F:
                out.append(chr(b))
        i += 1
    text = "".join(out)
    for k, v in _CN_CTRL.items():
        text = text.replace(k, v)
    return text.strip()


class MgbaSocketAdapter:
    """mGBA adapter for Pokémon Emerald (Gen 3 GBA).

    Runs headless by default; `window=True` launches the helper with an SDL2
    window so the player can watch the bot play on the desktop. The WebUI
    always gets a live frame stream via the helper's FRAME command.
    """

    name = "mgba_http"  # registry key kept for config compatibility

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                 game_version: str = "emerald", rom: str = "",
                 data_dir: Optional[Any] = None,
                 window: bool = False, window_scale: int = 2) -> None:
        self.host = host
        self.port = int(port)
        self.game_version = game_version or "emerald"
        self.rom = (rom or os.environ.get("KIRA_MGBA_ROM", "") or "").strip()
        self.window = bool(window)
        self.window_scale = max(1, min(8, int(window_scale or 2)))
        base = Path(data_dir) if data_dir else (Path.home() / ".kira_game_agent" / "mgba")
        self.data_dir = base
        self._sock: Optional[socket.socket] = None
        self._buf = b""
        self._connected = False
        self._proc: Optional[subprocess.Popen] = None
        self._io_lock = threading.RLock()
        self.last_error = ""
        self.last_snapshot: dict[str, Any] = {}
        self.cached_snapshot: dict[str, Any] = {}
        self._state_dir = self.data_dir / "states" / (Path(self.rom).stem if self.rom else "emerald")
        self._info_cache: dict[str, Any] = {}
        self._info_cache_at = 0.0

    # ---- helper binary / launch -------------------------------------

    @staticmethod
    def _sdl2_flags() -> list[str]:
        """pkg-config flags for SDL2, or [] when SDL2 dev files are absent."""
        cached = getattr(MgbaSocketAdapter, "_sdl_flags_cache", None)
        if cached is not None:
            return list(cached)
        flags: list[str] = []
        if shutil.which("pkg-config"):
            try:
                r = subprocess.run(["pkg-config", "--cflags", "--libs", "sdl2"],
                                   capture_output=True, text=True, timeout=10)
                if r.returncode == 0 and r.stdout.strip():
                    flags = r.stdout.split()
            except Exception:  # noqa: BLE001
                pass
        if flags:
            MgbaSocketAdapter._sdl_flags_cache = flags
        return list(flags)

    def _binary_path(self) -> Path:
        # Two build variants: headless (no SDL dependency) and SDL2 window.
        if self.window and self._sdl2_flags():
            return Path(__file__).with_name("mgba_bridge_sdl")
        return Path(__file__).with_name("mgba_bridge")

    def _ensure_binary(self) -> Path:
        binary = self._binary_path()
        src = Path(__file__).with_name("mgba_bridge.c")
        # Rebuild when the helper source is newer than the binary (protocol or
        # window-mode updates ship in the C file, not in a prebuilt blob).
        if binary.exists() and os.access(binary, os.X_OK):
            try:
                if not src.exists() or binary.stat().st_mtime >= src.stat().st_mtime:
                    return binary
            except OSError:
                return binary
        if not src.exists():
            raise RuntimeError(f"mGBA helper 源码缺失：{src}")
        need_pkgs = []
        if not Path("/usr/include/mgba/core/core.h").exists():
            need_pkgs += ["libmgba", "libmgba-dev"]
        if not (shutil.which("gcc") or shutil.which("cc")):
            need_pkgs.append("gcc")
        if self.window and not self._sdl2_flags() and shutil.which("apk"):
            need_pkgs.append("sdl2-dev")
        if need_pkgs and shutil.which("apk"):
            subprocess.run(["apk", "add", "--no-cache", *need_pkgs],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=240)
            if "sdl2-dev" in need_pkgs:
                MgbaSocketAdapter._sdl_flags_cache = None
        gcc = shutil.which("gcc") or shutil.which("cc")
        if not gcc:
            raise RuntimeError("缺少 gcc，无法编译 mGBA helper（apk add gcc libmgba-dev）")
        with _BUILD_LOCK:
            binary = self._binary_path()
            try:
                if binary.exists() and os.access(binary, os.X_OK):
                    if not src.exists() or binary.stat().st_mtime >= src.stat().st_mtime:
                        return binary
            except OSError:
                pass
            sdl = self._sdl2_flags() if binary.name.endswith("_sdl") else []
            tmp = binary.with_name(binary.name + f".build{os.getpid()}")
            cmd = [gcc, "-O2", str(src)]
            if sdl:
                cmd += ["-DHAVE_SDL2", *sdl]
            cmd += ["-lmgba", "-lpthread", "-o", str(tmp)]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if r.returncode != 0 or not tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise RuntimeError("mGBA helper 编译失败：" + (r.stderr or r.stdout)[-300:])
            tmp.chmod(0o755)
            os.replace(tmp, binary)
            return binary

    def _launch_helper(self) -> bool:
        if not self.rom or not os.path.exists(self.rom):
            self.last_error = f"找不到 GBA ROM：{self.rom!r}（配置页填宝可梦绿宝石 .gba 路径）"
            return False
        try:
            binary = self._ensure_binary()
            self.data_dir.mkdir(parents=True, exist_ok=True)
            (self.data_dir / "saves").mkdir(parents=True, exist_ok=True)
            (self.data_dir / "logs").mkdir(parents=True, exist_ok=True)
            self._state_dir.mkdir(parents=True, exist_ok=True)
            save = self.data_dir / "saves" / (Path(self.rom).stem + ".sav")
            cmd = [str(binary), "--rom", self.rom, "--port", str(self.port),
                   "--save", str(save), "--state-dir", str(self._state_dir)]
            if self.window:
                cmd += ["--window", "--scale", str(self.window_scale)]
            with open(self.data_dir / "logs" / "mgba_bridge.log", "ab") as logf:
                self._proc = subprocess.Popen(
                    cmd, stdout=logf, stderr=subprocess.STDOUT, start_new_session=True,
                )
        except Exception as e:  # noqa: BLE001
            self.last_error = f"启动 mGBA helper 失败：{e}"
            return False
        for _ in range(50):
            time.sleep(0.1)
            if self._connect():
                return True
            if self._proc.poll() is not None:
                break
        # Never leave a spawned-but-unresponsive helper behind (it would hold
        # the port and block the next launch attempt).
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        tail = ""
        try:
            tail = (self.data_dir / "logs" / "mgba_bridge.log").read_text(
                encoding="utf-8", errors="replace")[-300:]
        except Exception:  # noqa: BLE001
            pass
        self.last_error = "mGBA helper 启动失败：" + (tail or "未知原因")
        return False

    # ---- socket -----------------------------------------------------

    def start(self) -> bool:
        if self._connect():
            return True
        self.last_error = ""
        if self.host in ("127.0.0.1", "localhost", "::1") and self.rom:
            if self._launch_helper():
                return True
        return False

    def stop(self) -> None:
        with self._io_lock:
            owned = self._proc is not None
            try:
                if self._sock and owned:
                    self._cmd("FLUSH_SAVE")
                    self._cmd("QUIT")
            except Exception:  # noqa: BLE001
                pass
            self._close()
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass

    def health(self) -> bool:
        if not self._connected and not self._connect():
            return False
        return self._cmd("PING") is not None

    def _connect(self) -> bool:
        try:
            self._close()
            s = socket.create_connection((self.host, self.port), timeout=CONNECT_TIMEOUT)
            s.settimeout(READ_TIMEOUT)
            self._sock = s
            self._buf = b""
            self._connected = True
            if self._cmd("PING") is None:
                self._close()
                return False
            return True
        except Exception as e:  # noqa: BLE001
            log.debug("mGBA helper connect failed %s:%s %s", self.host, self.port, e)
            self._connected = False
            return False

    def _close(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            except Exception:  # noqa: BLE001
                pass
        self._sock = None
        self._buf = b""
        self._connected = False

    def _cmd(self, line: str) -> Optional[dict]:
        # Engine polling + tool calls can read state concurrently; a single
        # request/response socket must be serialized or replies desync.
        with self._io_lock:
            if not self._sock:
                if not self._connect():
                    return None
            try:
                self._sock.sendall((line + "\n").encode())
                while b"\n" not in self._buf:
                    chunk = self._sock.recv(65536)
                    if not chunk:
                        raise ConnectionError("socket closed")
                    self._buf += chunk
                raw, self._buf = self._buf.split(b"\n", 1)
                return json.loads(raw.decode())
            except Exception as e:  # noqa: BLE001
                log.warning("mGBA cmd failed: %s", e)
                self._close()
                return None

    def _read(self, addr: int, length: int) -> bytes:
        r = self._cmd(f"READ {addr:08X} {length}")
        if not r or not r.get("ok"):
            return b""
        try:
            return bytes.fromhex(r.get("hex", ""))
        except ValueError:
            return b""

    def _u8(self, addr: int) -> int:
        d = self._read(addr, 1)
        return d[0] if d else 0

    def _u16(self, addr: int) -> int:
        return _u16(self._read(addr, 2), 0)

    def _u32(self, addr: int) -> int:
        return _u32(self._read(addr, 4), 0)

    # ---- state parsing ---------------------------------------------

    def _decode_text_buf(self, data: bytes) -> str:
        txt = decode_emerald_text(data)
        return txt.strip()

    def _parse_bag(self, sb1: bytes, enc_key: int = 0) -> list[dict]:
        # (offset, capacity, encrypted_quantity); PC items qty is plaintext,
        # bag pockets XOR the low 16 bits with SaveBlock2.encryptionKey.
        pockets = [
            (SB1_PC_ITEMS, 50, False), (SB1_BAG_ITEMS, 30, True),
            (SB1_BAG_KEY, 30, True), (SB1_BAG_BALLS, 16, True),
            (SB1_BAG_TMHM, 64, True), (SB1_BAG_BERRIES, 46, True),
        ]
        out = []
        key16 = enc_key & 0xFFFF
        for off, cap, encrypted in pockets:
            for i in range(cap):
                p = off + i * 4
                if p + 4 > len(sb1):
                    break
                item_id = _u16(sb1, p)
                qty_raw = _u16(sb1, p + 2)
                if not item_id:
                    continue
                qty = (qty_raw ^ key16) if encrypted else qty_raw
                out.append({
                    "id": item_id,
                    "name": ITEM_NAMES.get(item_id, f"Item{item_id}"),
                    "qty": qty,
                })
                if len(out) >= 30:
                    return out
        return out

    def _badge_count(self, sb1: bytes) -> int:
        count = 0
        for i in range(8):
            flag = 0x860 + 7 + i
            byte_off = SB1_FLAGS + flag // 8
            if byte_off < len(sb1) and (sb1[byte_off] & (1 << (flag % 8))):
                count += 1
        return count

    def _walkable(self, grid: bytes, gw: int, gh: int, px: int, py: int,
                  entities: list[dict]) -> dict:
        gx, gy = px + 7, py + 7
        blocked_pos = {(e["cell"][0], e["cell"][1]) for e in entities
                       if not e.get("is_player") and e.get("active", True)}
        result = {}
        for name, dx, dy in (("up", 0, -1), ("down", 0, 1), ("left", -1, 0), ("right", 1, 0)):
            tx, ty = px + dx, py + dy
            nx, ny = gx + dx, gy + dy
            ok = True
            if tx < 0 or ty < 0 or nx < 0 or ny < 0 or nx >= gw or ny >= gh:
                ok = False
            else:
                idx = (ny * gw + nx) * 2
                if idx + 2 > len(grid):
                    ok = False
                else:
                    block = grid[idx] | (grid[idx + 1] << 8)
                    collision = (block >> 10) & 0x3
                    if block == 0x03FF or collision != 0:
                        ok = False
            if ok and (tx, ty) in blocked_pos:
                ok = False
            result[name] = bool(ok)
        return result

    def get_state(self) -> dict[str, Any]:
        m = EMERALD
        sb1_ptr = self._u32(m["saveblock1_ptr"])
        sb1 = self._read(sb1_ptr, 0x1480) if sb1_ptr else b""
        sb2_ptr = self._u32(m["saveblock2_ptr"])
        sb2 = self._read(sb2_ptr, 0xB4) if sb2_ptr else b""

        pos_x = _s16(sb1, SB1_POS) if sb1 else 0
        pos_y = _s16(sb1, SB1_POS + 2) if sb1 else 0
        map_group = sb1[SB1_LOCATION] if len(sb1) > SB1_LOCATION else 0
        map_num = sb1[SB1_LOCATION + 1] if len(sb1) > SB1_LOCATION + 1 else 0
        map_layout = _u16(sb1, SB1_MAP_LAYOUT) if sb1 else 0

        party_count = self._u8(m["player_party_count"])
        if party_count > 6:
            party_count = 6
        party_raw = self._read(m["player_party"], 600)
        party = []
        for i in range(party_count):
            mon = _parse_party_mon(party_raw[i * 100:(i + 1) * 100]) if party_raw else None
            if mon:
                party.append(mon)

        enc_key = _u32(sb2, 0xAC) if len(sb2) > 0xAF else 0
        money = ((_u32(sb1, SB1_MONEY) if sb1 else 0) ^ enc_key) & 0xFFFFFFFF
        bag = self._parse_bag(sb1, enc_key) if sb1 else []
        badges = self._badge_count(sb1) if sb1 else 0

        in_battle_byte = self._read(m["main_in_battle"], 1)
        battle_active = bool(in_battle_byte and (in_battle_byte[0] & 0x02))
        battle_flags = self._u32(m["battle_type_flags"]) if battle_active else 0
        battle = {"active": False}
        if battle_active:
            bm = self._read(m["battle_mons"], 0x160)
            me = _parse_battle_mon(bm[0:0x58]) if bm else None
            en = _parse_battle_mon(bm[0x58:0xB0]) if bm else None
            battle = {
                "active": True,
                "type_flags": battle_flags,
                "is_double": bool(battle_flags & 1),
                "is_trainer": bool(battle_flags & (1 << 3)),
                "player": me or {},
                "enemy": en or {},
                "move_cursor": (self._read(m["move_cursor"], 1) or b"\x00")[0],
            }
        btxt = self._decode_text_buf(self._read(m["displayed_battle"], 300))
        sbattle = self._decode_text_buf(self._read(m["string_var4"], 1000))

        mh = self._read(m["map_header"], 0x20)
        header_layout = _u16(mh, 0x12)
        region = mh[0x14] if len(mh) > 0x14 else 0
        warps = []
        events_ptr = _u32(mh, 4)
        if events_ptr:
            mev = self._read(events_ptr, 0x20)
            warp_count = mev[1] if len(mev) > 1 else 0
            warps_ptr = _u32(mev, 8)
            if warp_count and warps_ptr and warp_count <= 32:
                wraw = self._read(warps_ptr, warp_count * 8)
                for i in range(warp_count):
                    wb = wraw[i * 8:(i + 1) * 8]
                    if len(wb) < 8:
                        break
                    warps.append({
                        "x": _s16(wb, 0), "y": _s16(wb, 2),
                        "warp_id": wb[5], "map_num": wb[6], "map_group": wb[7],
                    })
        bml = self._read(m["backup_map_layout"], 12)
        grid_w = _u32(bml, 0) if bml else 0
        grid_h = _u32(bml, 4) if bml else 0
        grid_ptr = _u32(bml, 8) if bml else 0
        grid = b""
        if 0 < grid_w <= 256 and 0 < grid_h <= 256 and grid_ptr:
            total = grid_w * grid_h * 2
            if total <= 32768:
                grid = self._read(grid_ptr, total)

        oe = self._read(m["object_events"], 16 * 0x24)
        entities = []
        player_facing = ""
        for i in range(16):
            raw = oe[i * 0x24:(i + 1) * 0x24]
            if len(raw) < 0x24:
                break
            active = bool(raw[0] & 1)
            invisible = bool((raw[1] >> 5) & 1)
            is_player = bool(raw[2] & 1)
            # ObjectEvent coords include the map-grid border offset (7,7)
            # while SaveBlock1.pos/warps/map layouts use map-local coords.
            cx = _s16(raw, 0x10) - 7
            cy = _s16(raw, 0x12) - 7
            facing_id = raw[0x18] & 0x0F
            facing = DIR_NAMES.get(facing_id, "")
            if is_player:
                player_facing = facing
                if not pos_x and not pos_y:
                    pos_x, pos_y = cx, cy
            if active and not invisible:
                entities.append({
                    "active": True,
                    "is_player": is_player,
                    "cell": [cx, cy],
                    "facing": facing,
                    "local_id": raw[0x08],
                    "graphics_id": raw[0x05],
                    "trainer_type": raw[0x07],
                    "sprite_id": raw[0x04],
                })
        walkable = (self._walkable(grid, grid_w, grid_h, pos_x, pos_y, entities)
                    if grid else {"up": True, "down": True, "left": True, "right": True})
        local_map = []
        if grid:
            blocked_cells = {(e["cell"][0], e["cell"][1]) for e in entities
                             if not e.get("is_player") and e.get("active", True)}
            for dy in range(-2, 3):
                row = []
                for dx in range(-2, 3):
                    tx, ty = pos_x + dx, pos_y + dy
                    if dx == 0 and dy == 0:
                        row.append("@")
                        continue
                    gx2, gy2 = tx + 7, ty + 7
                    ok = 0 <= gx2 < grid_w and 0 <= gy2 < grid_h
                    if ok:
                        idx2 = (gy2 * grid_w + gx2) * 2
                        if idx2 + 2 > len(grid):
                            ok = False
                        else:
                            blk = grid[idx2] | (grid[idx2 + 1] << 8)
                            if blk == 0x03FF or ((blk >> 10) & 3) != 0:
                                ok = False
                    if ok and (tx, ty) in blocked_cells:
                        ok = False
                    row.append("." if ok else "#")
                local_map.append("".join(row))
        others = [e for e in entities if not e["is_player"]]
        others.sort(key=lambda e: abs(e["cell"][0] - pos_x) + abs(e["cell"][1] - pos_y))
        near = others[:8]

        dialog = btxt if (battle_active and btxt) else (sbattle or btxt)
        dopen = self._cmd("DIALOG_OPEN")
        dialog_active = bool(dopen.get("open")) if isinstance(dopen, dict) and dopen.get("ok") else bool(dialog)
        mopen = self._cmd("MENU_OPEN")
        menu_open = bool(mopen.get("open")) if isinstance(mopen, dict) and mopen.get("ok") else False
        if battle_active:
            menu_open = False
        snap = {
            "stage": "battle" if battle_active else "overworld",
            "player": {
                "cell": [pos_x, pos_y],
                "facing": player_facing,
                "money": money,
                "badges": badges,
                "party_count": len(party),
                "party": party,
                "bag": bag,
                "name": decode_emerald_text(sb2[:8]) if sb2 else "",
            },
            "world": {
                "map": (MAP_NAMES.get(f"{map_group}-{map_num}", f"{map_group}-{map_num}")
                        if (map_group or map_num or header_layout or map_layout)
                        else "Title/Intro"),
                "map_key": f"{map_group}-{map_num}",
                "map_id": map_group * 100 + map_num,
                "map_group": map_group,
                "map_num": map_num,
                "layout_id": header_layout or map_layout,
                "region": region,
                "walkable": walkable,
                "local_map": local_map,
                "warps": warps,
            },
            "dialog": dialog,
            "dialog_active": dialog_active,
            "battle_active": battle_active,
            "battle": battle,
            "menu": {"open": True} if menu_open else None,
            "entities": near,
            "game": {"engine": "mgba", "version": self.game_version},
        }
        self.last_snapshot = snap
        self.cached_snapshot = snap
        return snap

    # ---- actions / extras -------------------------------------------

    def act(self, steps: list[dict]) -> bool:
        for step in steps:
            # Accept both {"action": "confirm"} and {"type": "press", "key": "a"}.
            action = str(step.get("action") or step.get("key") or "")
            frames = int(step.get("frames", 8) or 8)
            key = KEY_MAP.get(action, KEY_MAP.get(action.lower(), ""))
            if not key:
                self.last_error = f"unknown action {action!r}"
                return False
            if key == "wait":
                time.sleep(min(2.0, max(0.02, frames / 60.0)))
                continue
            r = self._cmd(f"KEY {key} {max(1, frames)}")
            if not r or not r.get("ok"):
                self.last_error = f"mGBA key failed: {r}"
                return False
        return True

    def save_state(self, slot: int = 0) -> bool:
        r = self._cmd(f"SAVE_STATE {int(slot)}")
        return bool(r and r.get("ok"))

    def load_state(self, slot: int = 0) -> bool:
        r = self._cmd(f"LOAD_STATE {int(slot)}")
        return bool(r and r.get("ok"))

    def reset(self) -> bool:
        r = self._cmd("RESET")
        return bool(r and r.get("ok"))

    def screenshot(self, path: str) -> bool:
        r = self._cmd(f"SCREENSHOT {path}")
        return bool(r and r.get("ok"))

    def info(self, force: bool = False) -> dict[str, Any]:
        """Helper info (cached briefly: live view polls frames several times/s)."""
        now = time.monotonic()
        if not force and self._info_cache and (now - self._info_cache_at) < 3.0:
            return self._info_cache
        r = self._cmd("INFO")
        if isinstance(r, dict) and r.get("ok"):
            self._info_cache = r
            self._info_cache_at = now
            return r
        return {}

    def window_active(self) -> bool:
        """True when the running helper has an SDL2 window open."""
        info = self.info()
        return bool(info.get("window"))

    def capture_frame(self) -> Optional[dict[str, Any]]:
        """Grab the current framebuffer as raw RGB.

        Returns {"width", "height", "rgb": bytes, "frame": n} or None when the
        helper is unreachable. Used by the WebUI live view and by chat
        screenshots (encoded to PNG by the caller).
        """
        r = self._cmd("FRAME")
        if not isinstance(r, dict) or not r.get("ok"):
            return None
        try:
            rgb = base64.b64decode(r.get("rgb", ""))
        except Exception:  # noqa: BLE001
            return None
        w = int(r.get("width") or 0)
        h = int(r.get("height") or 0)
        if w <= 0 or h <= 0 or w > 1024 or h > 1024 or len(rgb) < w * h * 3:
            return None
        return {"width": w, "height": h, "rgb": rgb, "frame": int(r.get("frame") or 0)}

    def screenshot_png(self, path: str, scale: int = 2) -> bool:
        """Capture the framebuffer and write a PNG (via Pillow, or raw PPM)."""
        frame = self.capture_frame()
        if not frame:
            # Fallback: helper-side PPM dump.
            ppm = path + ".ppm" if not path.lower().endswith(".ppm") else path + ".ppm"
            if not self.screenshot(ppm):
                return False
            try:
                from PIL import Image
                with Image.open(ppm) as im:
                    im.convert("RGB").save(path, format="PNG")
                return True
            except Exception:  # noqa: BLE001
                return False
            finally:
                try:
                    os.unlink(ppm)
                except OSError:
                    pass
        try:
            from PIL import Image
            im = Image.frombytes("RGB", (frame["width"], frame["height"]), frame["rgb"])
            if scale and int(scale) > 1:
                im = im.resize((frame["width"] * int(scale), frame["height"] * int(scale)),
                               Image.NEAREST)
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            im.save(path, format="PNG")
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("screenshot_png failed: %s", e)
            return False
