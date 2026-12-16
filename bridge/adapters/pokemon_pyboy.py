"""Pokémon Gen1 adapter — PyBoy in-process emulator (zero VLM).

State comes from PyBoy RAM reads (correct Gen1 addresses from pret/pokered):
party / HP / status / moves, position / facing / badges / money, map tilemap
dialog text, menu cursor, battle state (player & enemy active mons), bag and
sprite entities.  The emulator ticks with wall-clock time between polls so it
runs at a natural speed while the main LLM / decision loop only polls at its
own cadence.

PyBoy 2.x is required (window="null"); a 1.x fallback is kept for old installs.
ROM: user's own legally obtained Pokémon Red/Blue/Yellow .gb
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

from .pokemon_data import MAP_NAMES, item_name, move_name

log = logging.getLogger("kira_game_agent.adapter.pokemon")

ROM_ENV = "POKEMON_ROM"
DEFAULT_ROM_HINT = "pokemon-red.gb"

# ---- Gen1 addresses (verified against pret/pokered pokered.sym) -----------
W_IS_IN_BATTLE = 0xD057
W_BATTLE_TYPE = 0xD05A
W_CUR_MAP = 0xD35E
W_Y_COORD = 0xD361
W_X_COORD = 0xD362
W_Y_BLOCK_COORD = 0xD363
W_X_BLOCK_COORD = 0xD364
W_PLAYER_DIRECTION = 0xD52A
W_OBTAINED_BADGES = 0xD356
W_PLAYER_MONEY = 0xD347  # 3 bytes BCD
W_PARTY_COUNT = 0xD163
W_PARTY_SPECIES = 0xD164
W_PARTY_MONS = 0xD16B       # 6 x 0x2C party_struct
W_TILEMAP = 0xC3A0          # 20 x 18 tiles
W_NUM_SPRITES = 0xD4E1
W_SPRITE_STATE_DATA1 = 0xC100
W_SPRITE_STATE_DATA2 = 0xC200
W_CURRENT_MENU_ITEM = 0xCC26
W_MAX_MENU_ITEM = 0xCC28
W_TOP_MENU_Y = 0xCC24
W_TOP_MENU_X = 0xCC25
W_BATTLE_SAVED_MENU_ITEM = 0xCC2D
W_PLAYER_MOVE_LIST_INDEX = 0xCC2E
W_PLAYER_MON_NUMBER = 0xCC2F
W_BAG_COUNT = 0xD31D
W_BAG_ITEMS = 0xD31E
W_BATTLE_MON = 0xD014        # battle_struct (player active)
W_BATTLE_MON_SPECIES = 0xD014
W_BATTLE_MON_HP = 0xD015
W_BATTLE_MON_STATUS = 0xD018
W_BATTLE_MON_MOVES = 0xD01C
W_BATTLE_MON_LEVEL = 0xD022
W_BATTLE_MON_MAX_HP = 0xD023
W_BATTLE_MON_PP = 0xD02D
W_ENEMY_MON = 0xCFE5         # battle_struct (enemy active)
W_ENEMY_MON_SPECIES = 0xCFE5
W_ENEMY_MON_HP = 0xCFE6
W_ENEMY_MON_STATUS = 0xCFE9
W_ENEMY_MON_MOVES = 0xCFED
W_ENEMY_MON_LEVEL = 0xCFF3
W_ENEMY_MON_MAX_HP = 0xCFF4
W_ENEMY_MON_PP = 0xCFFE

PARTY_STRIDE = 0x2C
# party_struct offsets
P_SPECIES = 0
P_HP = 1
P_STATUS = 4
P_MOVES = 8
P_PP = 29
P_LEVEL = 33
P_MAX_HP = 34
P_ATTACK = 36
P_DEFENSE = 38
P_SPEED = 40
P_SPECIAL = 42

EVENT_ARRIVE = "到达"
EVENT_CATCH = "捕获"
EVENT_GYM = "道馆"
EVENT_SAVE = "存档"
EVENT_BATTLE_START = "战斗开始"
EVENT_BATTLE_END = "战斗结束"

GEN1_SPECIES_NAMES = {
    0x01: "Bulbasaur", 0x02: "Ivysaur", 0x03: "Venusaur", 0x04: "Charmander",
    0x05: "Charmeleon", 0x06: "Charizard", 0x07: "Squirtle", 0x08: "Wartortle",
    0x09: "Blastoise", 0x0A: "Caterpie", 0x0B: "Metapod", 0x0C: "Butterfree",
    0x0D: "Weedle", 0x0E: "Kakuna", 0x0F: "Beedrill", 0x10: "Pidgey",
    0x11: "Pidgeotto", 0x12: "Pidgeot", 0x13: "Rattata", 0x14: "Raticate",
    0x15: "Spearow", 0x16: "Fearow", 0x17: "Ekans", 0x18: "Arbok",
    0x19: "Pikachu", 0x1A: "Raichu", 0x1B: "Sandshrew", 0x1C: "Sandslash",
    0x1D: "Nidoran♀", 0x1E: "Nidorina", 0x1F: "Nidoqueen", 0x20: "Nidoran♂",
    0x21: "Nidorino", 0x22: "Nidoking", 0x23: "Clefairy", 0x24: "Clefable",
    0x25: "Vulpix", 0x26: "Ninetales", 0x27: "Jigglypuff", 0x28: "Wigglytuff",
    0x29: "Zubat", 0x2A: "Golbat", 0x2B: "Oddish", 0x2C: "Gloom", 0x2D: "Vileplume",
    0x2E: "Paras", 0x2F: "Parasect", 0x30: "Venonat", 0x31: "Venomoth",
    0x32: "Diglett", 0x33: "Dugtrio", 0x34: "Meowth", 0x35: "Persian",
    0x36: "Psyduck", 0x37: "Golduck", 0x38: "Mankey", 0x39: "Primeape",
    0x3A: "Growlithe", 0x3B: "Arcanine", 0x3C: "Poliwag", 0x3D: "Poliwhirl",
    0x3E: "Poliwrath", 0x3F: "Abra", 0x40: "Kadabra", 0x41: "Alakazam",
    0x42: "Machop", 0x43: "Machoke", 0x44: "Machamp", 0x45: "Bellsprout",
    0x46: "Weepinbell", 0x47: "Victreebel", 0x48: "Tentacool", 0x49: "Tentacruel",
    0x4A: "Geodude", 0x4B: "Graveler", 0x4C: "Golem", 0x4D: "Ponyta",
    0x4E: "Rapidash", 0x4F: "Slowpoke", 0x50: "Slowbro", 0x51: "Magnemite",
    0x52: "Magneton", 0x53: "Farfetch'd", 0x54: "Doduo", 0x55: "Dodrio",
    0x56: "Seel", 0x57: "Dewgong", 0x58: "Grimer", 0x59: "Muk",
    0x5A: "Shellder", 0x5B: "Cloyster", 0x5C: "Gastly", 0x5D: "Haunter",
    0x5E: "Gengar", 0x5F: "Onix", 0x60: "Drowzee", 0x61: "Hypno",
    0x62: "Krabby", 0x63: "Kingler", 0x64: "Voltorb", 0x65: "Electrode",
    0x66: "Exeggcute", 0x67: "Exeggutor", 0x68: "Cubone", 0x69: "Marowak",
    0x6A: "Hitmonlee", 0x6B: "Hitmonchan", 0x6C: "Lickitung", 0x6D: "Koffing",
    0x6E: "Weezing", 0x6F: "Rhyhorn", 0x70: "Rhydon", 0x71: "Chansey",
    0x72: "Tangela", 0x73: "Kangaskhan", 0x74: "Horsea", 0x75: "Seadra",
    0x76: "Goldeen", 0x77: "Seaking", 0x78: "Staryu", 0x79: "Starmie",
    0x7A: "Mr. Mime", 0x7B: "Scyther", 0x7C: "Jynx", 0x7D: "Electabuzz",
    0x7E: "Magmar", 0x7F: "Pinsir", 0x80: "Tauros", 0x81: "Magikarp",
    0x82: "Gyarados", 0x83: "Lapras", 0x84: "Ditto", 0x85: "Eevee",
    0x86: "Vaporeon", 0x87: "Jolteon", 0x88: "Flareon", 0x89: "Porygon",
    0x8A: "Omanyte", 0x8B: "Omastar", 0x8C: "Kabuto", 0x8D: "Kabutops",
    0x8E: "Aerodactyl", 0x8F: "Snorlax", 0x90: "Articuno", 0x91: "Zapdos",
    0x92: "Moltres", 0x93: "Dratini", 0x94: "Dragonair", 0x95: "Dragonite",
    0x96: "Mewtwo", 0x97: "Mew",
}

FACING_MAP = {0: "down", 4: "up", 8: "left", 12: "right"}


def _tile_to_char(tile: int) -> str:
    """Gen1 tilemap character tile -> text (from pokered constants/charmap)."""
    if tile == 0x7F:
        return " "
    if 0x80 <= tile <= 0x99:
        return chr(ord("A") + tile - 0x80)
    if 0x9A <= tile <= 0x9F:
        return {0x9A: "(", 0x9B: ")", 0x9C: ":", 0x9D: ";", 0x9E: "[", 0x9F: "]"}[tile]
    if 0xA0 <= tile <= 0xB9:
        return chr(ord("a") + tile - 0xA0)
    special = {
        0x6D: ":", 0x70: "‘", 0x71: "’", 0x72: "“", 0x73: "”",
        0x75: "…", 0xE0: "'", 0xE1: "<PK>", 0xE2: "<MN>", 0xE3: "-",
        0xE6: "?", 0xE7: "!", 0xE8: ".", 0xEF: "♂", 0xF2: ".", 0xF3: "/",
        0xF4: ",", 0xF5: "♀",
        0x49: "\n", 0x4E: " ", 0x4F: "\n", 0x51: "\n", 0x55: "",
        0x58: "", 0x52: "", 0x53: "", 0x54: "POKé",
        0x79: "", 0x7A: "", 0x7B: "", 0x7C: "", 0x7D: "", 0x7E: "",
        0xEC: "", 0xED: "▶", 0xEE: "▼",
    }
    if tile == 0xBA:
        return "é"
    if tile in special:
        return special[tile]
    if 0xF6 <= tile <= 0xFF:
        return chr(ord("0") + tile - 0xF6)
    if 0x56 == tile:
        return "…"
    if tile == 0x4A:
        return "PKMN"
    if tile == 0x4B:
        return ""
    return ""


class AdventureLog:
    """Event-driven long-term journal persisted under the plugin data dir."""

    def __init__(self, data_dir, enabled: bool = True, max_entries: int = 200):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.enabled = enabled
        self.max_entries = max_entries
        self.path = self.data_dir / "adventure_log.json"
        self.entries: list[dict] = []
        self._load()

    def _load(self):
        if self.path.exists():
            try:
                import json
                with open(self.path, encoding="utf-8") as f:
                    self.entries = json.load(f).get("entries", [])
            except Exception:  # noqa: BLE001
                self.entries = []

    def _save(self):
        if not self.enabled:
            return
        try:
            import json
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump({"entries": self.entries}, f, indent=2, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            log.warning("adventure log save failed: %s", e)

    def add(self, event: str, details: str):
        if not self.enabled:
            return
        self.entries.append({
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "event": event,
            "details": details,
        })
        if len(self.entries) > self.max_entries:
            self.entries = self.entries[-self.max_entries:]
        self._save()

    def recent(self, n: int = 5) -> list[dict]:
        return self.entries[-n:] if self.entries else []

    def clear(self):
        self.entries = []
        self._save()


class PokemonPyBoyAdapter:
    """PyBoy Gen1 adapter implementing: start/stop/health/get_state/act."""

    name = "pokemon_pyboy"

    def __init__(self, rom: Optional[str] = None, headless: bool = True,
                 data_dir: Optional[Any] = None) -> None:
        self.rom = (rom or os.environ.get(ROM_ENV, "") or "").strip()
        self.headless = headless
        self._pyboy = None
        self.last_snapshot: dict[str, Any] = {}
        self.cached_snapshot: dict[str, Any] = {}
        self.running = False
        self.last_error = ""
        self._emul_lock = threading.RLock()
        self._frame_count = 0
        self._last_wall = 0.0
        self._boot_ticks = 0
        base_dir = Path(data_dir) if data_dir else (
            Path(os.path.expanduser("~")) / ".kira_game_agent" / "pokemon_pyboy"
        )
        self.data_dir = base_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.adventure_log = AdventureLog(self.data_dir, enabled=True)
        self._last_map_id: Optional[int] = None
        self._last_badges = 0
        self._last_party_count = 0
        self._in_battle = False

    # ---- lifecycle -------------------------------------------------

    def start(self) -> bool:
        try:
            from pyboy import PyBoy
        except ImportError:
            self.last_error = "PyBoy 未安装：pip install pyboy (需要 2.x)"
            log.error(self.last_error)
            return False
        if not self.rom or not os.path.exists(self.rom):
            self.last_error = f"找不到 ROM：{self.rom!r}（在配置页填写 PyBoy ROM 路径）"
            log.error(self.last_error)
            return False
        try:
            try:
                self._pyboy = PyBoy(self.rom, window="null", sound_emulated=False)
            except TypeError:
                # PyBoy 1.x fallback
                self._pyboy = PyBoy(self.rom, window_type="headless", game_wrapper=False)
            try:
                if hasattr(self._pyboy, "set_emulation_speed"):
                    self._pyboy.set_emulation_speed(0)  # unthrottled; we tick by wall clock
            except Exception:  # noqa: BLE001
                pass
            self.running = True
            self.last_error = ""
            self._last_wall = time.monotonic()
            log.info("PyBoy started: %s", self.rom)
            self.adventure_log.add("启动", f"加载 ROM: {os.path.basename(self.rom)}")
            return True
        except Exception as e:  # noqa: BLE001
            self.last_error = f"PyBoy 启动失败: {e}"
            log.exception(self.last_error)
            self._pyboy = None
            self.running = False
            return False

    def stop(self) -> None:
        if self._pyboy:
            try:
                self.adventure_log.add("关闭", "模拟器停止")
                self._pyboy.stop()
            except Exception:  # noqa: BLE001
                pass
        self._pyboy = None
        self.running = False

    # ---- bridge contract ------------------------------------------

    def health(self) -> bool:
        return self.running and self._pyboy is not None

    def get_state(self) -> dict[str, Any]:
        if not self.health():
            return {}
        try:
            with self._emul_lock:
                self._advance_realtime()
                snap = self._build_snapshot()
            self.last_snapshot = snap
            self.cached_snapshot = snap
            self._track_events(snap)
            return snap
        except Exception as e:  # noqa: BLE001
            self.last_error = f"读取状态失败: {e}"
            log.warning(self.last_error)
            return {}

    def _tick_frames(self, n: int, render: bool = False) -> None:
        if self._pyboy is None or n <= 0:
            return
        try:
            self._pyboy.tick(n, render)
        except TypeError:
            for _ in range(n):
                self._pyboy.tick()
        self._frame_count += n

    def _advance_realtime(self) -> None:
        """Advance the emulator to match elapsed wall-clock time (60 fps cap)."""
        if self._pyboy is None:
            return
        now = time.monotonic()
        if self._last_wall <= 0:
            self._last_wall = now
            return
        elapsed = min(now - self._last_wall, 3.0)
        self._last_wall = now
        frames = int(elapsed * 60)
        if frames > 0:
            self._tick_frames(frames, False)

    def act(self, steps: list[dict]) -> bool:
        if not self.health():
            return False
        try:
            with self._emul_lock:
                ok = True
                for step in steps:
                    action = str(step.get("action", "wait"))
                    frames = int(step.get("frames", 8) or 8)
                    if not self._press(action, frames):
                        ok = False
                self._last_wall = time.monotonic()
            return ok
        except Exception as e:  # noqa: BLE001
            self.last_error = f"按键失败: {e}"
            log.warning(self.last_error)
            return False

    def _press(self, action: str, frames: int) -> bool:
        if self._pyboy is None:
            return False
        btn = {
            "confirm": "a", "a": "a",
            "cancel": "b", "b": "b",
            "menu": "start", "start": "start",
            "select": "select",
            "move_up": "up", "up": "up",
            "move_down": "down", "down": "down",
            "move_left": "left", "left": "left",
            "move_right": "right", "right": "right",
        }.get(action.lower())
        if btn is None:
            if action.lower() == "wait":
                self._tick_frames(max(1, frames), False)
                return True
            return False
        self._pyboy.button_press(btn)
        self._tick_frames(max(1, frames), False)
        self._pyboy.button_release(btn)
        self._tick_frames(2, False)
        return True

    # ---- memory -----------------------------------------------------

    def _read_mem(self, addr: int, length: int = 1) -> bytes:
        if self._pyboy is None:
            return b"\x00" * length
        try:
            return bytes(self._pyboy.memory[addr: addr + length])
        except Exception:  # noqa: BLE001
            return b"\x00" * length

    def _u8(self, addr: int) -> int:
        return self._read_mem(addr, 1)[0]

    def _u16(self, addr: int) -> int:
        b = self._read_mem(addr, 2)
        return b[0] | (b[1] << 8)

    def _bcd_money(self) -> int:
        b = self._read_mem(W_PLAYER_MONEY, 3)
        val = 0
        for byte in b:
            hi, lo = byte >> 4, byte & 0x0F
            val = val * 100 + (hi if hi <= 9 else 0) * 10 + (lo if lo <= 9 else 0)
        return val

    @staticmethod
    def _species_name(sid: int) -> str:
        return GEN1_SPECIES_NAMES.get(sid, f"#{sid}")

    def _read_party(self) -> tuple[int, list[dict]]:
        count = min(self._u8(W_PARTY_COUNT), 6)
        party = []
        for i in range(count):
            base = W_PARTY_MONS + i * PARTY_STRIDE
            struct_species = self._u8(base + P_SPECIES)
            list_species = self._u8(W_PARTY_SPECIES + i)
            sid = list_species or struct_species
            if not sid:
                continue
            hp = self._u16(base + P_HP)
            max_hp = self._u16(base + P_MAX_HP)
            level = self._u8(base + P_LEVEL)
            status = self._u8(base + P_STATUS)
            moves = []
            for k in range(4):
                mid = self._u8(base + P_MOVES + k)
                if mid:
                    moves.append({"id": mid, "name": move_name(mid)})
            pp = list(self._read_mem(base + P_PP, 4))
            party.append({
                "index": i,
                "species": self._species_name(sid),
                "species_id": sid,
                "level": level,
                "hp": hp,
                "max_hp": max_hp,
                "hp_percent": int(hp * 100 / max(1, max_hp)),
                "status": status,
                "moves": moves,
                "pp": pp,
                "attack": self._u16(base + P_ATTACK),
                "defense": self._u16(base + P_DEFENSE),
                "speed": self._u16(base + P_SPEED),
                "special": self._u16(base + P_SPECIAL),
            })
        return count, party

    def _read_battle_mon(self, base: int) -> dict:
        sid = self._u8(base)
        hp = self._u16(base + 1)
        max_hp = self._u16(base + 0x0F)
        level = self._u8(base + 0x0E)
        status = self._u8(base + 0x04)
        moves = []
        for k in range(4):
            mid = self._u8(base + 0x08 + k)
            if mid:
                moves.append({"id": mid, "name": move_name(mid)})
        pp = list(self._read_mem(base + 0x19, 4))
        return {
            "species": self._species_name(sid) if sid else "?",
            "species_id": sid,
            "level": level,
            "hp": hp,
            "max_hp": max_hp,
            "status": status,
            "moves": moves,
            "pp": pp,
        }

    def _read_battle(self) -> dict:
        if not self._u8(W_IS_IN_BATTLE):
            return {"active": False}
        try:
            me = self._read_battle_mon(W_BATTLE_MON)
            enemy = self._read_battle_mon(W_ENEMY_MON)
        except Exception:  # noqa: BLE001
            me, enemy = {}, {}
        return {
            "active": True,
            "type": self._u8(W_BATTLE_TYPE),
            "player": me,
            "enemy": enemy,
        }

    def _read_menu(self) -> dict:
        cursor = self._u8(W_CURRENT_MENU_ITEM)
        maximum = self._u8(W_MAX_MENU_ITEM)
        return {
            "cursor": cursor,
            "max": maximum,
            "top": [self._u8(W_TOP_MENU_X), self._u8(W_TOP_MENU_Y)],
            "battle_saved": self._u8(W_BATTLE_SAVED_MENU_ITEM),
            "move_index": self._u8(W_PLAYER_MOVE_LIST_INDEX),
            "mon_index": self._u8(W_PLAYER_MON_NUMBER),
        }

    def _read_bag(self) -> list[dict]:
        count = min(self._u8(W_BAG_COUNT), 20)
        out = []
        for i in range(count):
            iid = self._u8(W_BAG_ITEMS + i * 2)
            qty = self._u8(W_BAG_ITEMS + i * 2 + 1)
            if not iid:
                continue
            out.append({"name": item_name(iid), "id": iid, "qty": qty})
        return out

    def _read_tilemap(self) -> list[list[int]]:
        raw = self._read_mem(W_TILEMAP, 20 * 18)
        return [list(raw[r * 20:(r + 1) * 20]) for r in range(18)]

    def _has_message_box(self, tiles: list[list[int]]) -> bool:
        # Standard message box spans x=0..19, y=12..17 (battle menu: x=8..19).
        # Its right border is at column 19, rows 12..17.
        if len(tiles) <= 17 or len(tiles[0]) <= 19:
            return False
        right_edge = [tiles[y][19] for y in range(12, 18)]
        return right_edge[0] == 0x7B and right_edge[-1] == 0x7E and any(
            t in (0x7C, 0x7A) for t in right_edge
        )

    def _decode_dialog(self, tiles: Optional[list[list[int]]] = None) -> str:
        if tiles is None:
            tiles = self._read_tilemap()
        lines = []
        for y in range(13, 17):
            row_chars = []
            for x in range(1, 19):
                t = tiles[y][x]
                ch = _tile_to_char(t)
                if ch:
                    row_chars.append(ch)
            line = "".join(row_chars).strip()
            if line:
                lines.append(" ".join(line.split()))
        return "\n".join(lines).strip()

    def _read_objects(self) -> list[dict]:
        n = min(self._u8(W_NUM_SPRITES), 16)
        px = self._u8(W_X_BLOCK_COORD)
        py = self._u8(W_Y_BLOCK_COORD)
        out = []
        for i in range(1, n):
            s1 = W_SPRITE_STATE_DATA1 + i * 0x10
            s2 = W_SPRITE_STATE_DATA2 + i * 0x10
            pic = self._u8(s1)
            mv = self._u8(s1 + 1)
            if pic == 0 or mv == 0:
                continue
            facing = self._u8(s1 + 9)
            oy = self._u8(s2 + 4)
            ox = self._u8(s2 + 5)
            dist = abs(ox - px) + abs(oy - py)
            out.append({
                "id": i,
                "cell": [ox, oy],
                "facing": FACING_MAP.get(facing, str(facing)),
                "distance": dist,
            })
        return out

    def _build_snapshot(self) -> dict[str, Any]:
        x = self._u8(W_X_COORD)
        y = self._u8(W_Y_COORD)
        facing_raw = self._u8(W_PLAYER_DIRECTION)
        if facing_raw not in FACING_MAP:
            facing_raw = self._u8(W_SPRITE_STATE_DATA1 + 9)
        facing = FACING_MAP.get(facing_raw, str(facing_raw))
        badges = self._u8(W_OBTAINED_BADGES)
        badge_count = bin(badges).count("1")
        map_id = self._u8(W_CUR_MAP)
        location = MAP_NAMES.get(map_id) or MAP_NAMES.get(str(map_id)) or f"Map {map_id}"
        battle_active = self._u8(W_IS_IN_BATTLE) != 0
        party_count, party = self._read_party()
        tiles = self._read_tilemap()
        has_box = self._has_message_box(tiles)
        dialog_text = self._decode_dialog(tiles) if has_box else ""
        battle = self._read_battle() if battle_active else {"active": False}
        menu = self._read_menu() if (has_box or battle_active) else {}
        dialog_active = bool(has_box and (dialog_text or not battle_active))
        stage = "battle" if battle_active else ("dialog" if dialog_active else "overworld")
        return {
            "stage": stage,
            "player": {
                "cell": [x, y],
                "block": [self._u8(W_X_BLOCK_COORD), self._u8(W_Y_BLOCK_COORD)],
                "facing": facing,
                "money": self._bcd_money(),
                "badges": badge_count,
                "party_count": party_count,
                "party": party,
                "bag": self._read_bag(),
            },
            "world": {
                "map": str(map_id),
                "location": location,
                "map_id": map_id,
            },
            "dialog": dialog_text[:300],
            "dialog_active": dialog_active,
            "battle_active": battle_active,
            "battle": battle,
            "menu": menu,
            "entities": self._read_objects(),
            "game": {
                "engine": "pyboy",
                "frame": self._frame_count,
                "adventure_log": self.adventure_log.recent(3),
            },
        }

    # ---- adventure log event tracking -------------------------------

    def _track_events(self, snap: dict) -> None:
        world = snap.get("world", {})
        player = snap.get("player", {})
        map_id = world.get("map_id")
        badges = player.get("badges", 0)
        party_count = player.get("party_count", 0)
        battle = snap.get("battle_active", False)

        if self._last_map_id is not None and map_id != self._last_map_id:
            loc = world.get("location", "?")
            self.adventure_log.add(EVENT_ARRIVE, f"到达 {loc}")
        if badges > self._last_badges:
            self.adventure_log.add(EVENT_GYM, f"获得第 {badges} 枚徽章")
        if party_count > self._last_party_count:
            self.adventure_log.add(EVENT_CATCH, f"捕获宝可梦，队伍现有 {party_count} 只")
        if battle and not self._in_battle:
            self.adventure_log.add(EVENT_BATTLE_START, "进入战斗")
        elif not battle and self._in_battle:
            self.adventure_log.add(EVENT_BATTLE_END, "战斗结束")

        self._last_map_id = map_id
        self._last_badges = badges
        self._last_party_count = party_count
        self._in_battle = battle

    # ---- misc ------------------------------------------------------

    def save_state(self, slot: int = 0) -> bool:
        if not self.health():
            return False
        try:
            with self._emul_lock:
                path = self.data_dir / f"slot{int(slot)}.state"
                with open(path, "wb") as f:
                    self._pyboy.save_state(f)
            self.adventure_log.add(EVENT_SAVE, f"存档到槽 {slot}")
            return True
        except Exception:  # noqa: BLE001
            return False

    def load_state(self, slot: int = 0) -> bool:
        if not self.health():
            return False
        try:
            with self._emul_lock:
                path = self.data_dir / f"slot{int(slot)}.state"
                if not path.exists():
                    return False
                with open(path, "rb") as f:
                    self._pyboy.load_state(f)
            return True
        except Exception:  # noqa: BLE001
            return False
