"""Pokémon Gen1 adapter tests: verified RAM addresses + real PyBoy 2.x start.

Run: python3 tests/pokemon_adapter_test.py
"""
from __future__ import annotations
import _bootstrap  # noqa: E402,F401

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from jev_game_plugin.bridge.adapters.pokemon_pyboy import (  # noqa: E402
    PokemonPyBoyAdapter,
    W_BAG_COUNT, W_BAG_ITEMS, W_BATTLE_MON, W_BATTLE_MON_HP,
    W_BATTLE_MON_LEVEL, W_BATTLE_MON_MAX_HP, W_BATTLE_MON_MOVES, W_BATTLE_MON_PP,
    W_BATTLE_MON_SPECIES, W_BATTLE_MON_STATUS, W_BATTLE_TYPE, W_CURRENT_MENU_ITEM,
    W_CUR_MAP, W_ENEMY_MON_HP, W_ENEMY_MON_LEVEL, W_ENEMY_MON_MAX_HP,
    W_ENEMY_MON_MOVES, W_ENEMY_MON_SPECIES, W_IS_IN_BATTLE, W_MAX_MENU_ITEM,
    W_OBTAINED_BADGES, W_PARTY_COUNT, W_PARTY_MONS, W_PARTY_SPECIES,
    W_PLAYER_DIRECTION, W_PLAYER_MONEY, W_TOP_MENU_X, W_TOP_MENU_Y, W_TILEMAP,
    W_X_COORD, W_Y_COORD,
)

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name} {detail}")


class FakePyBoy:
    def __init__(self, rom=None, **kwargs):
        self.rom = rom
        self.memory = bytearray(0x10000)
        self.ticks = 0
        self.pressed = []
        self.released = []
        self.stopped = False
        self.saved = None

    def tick(self, count=1, render=True):
        self.ticks += count
        return True

    def button_press(self, btn):
        self.pressed.append(btn)

    def button_release(self, btn):
        self.released.append(btn)

    def stop(self):
        self.stopped = True

    def set_emulation_speed(self, speed):
        pass

    def save_state(self, f):
        f.write(b"state")

    def load_state(self, f):
        self.saved = f.read()


def _w8(mem, addr, val):
    mem[addr] = val & 0xFF


def _w16(mem, addr, val):
    mem[addr] = val & 0xFF
    mem[addr + 1] = (val >> 8) & 0xFF


def test_gen1_memory_mapping():
    print("== gen1 RAM mapping ==")
    with tempfile.TemporaryDirectory() as tmp:
        a = PokemonPyBoyAdapter(rom="fake.gb", data_dir=Path(tmp))
        pb = FakePyBoy()
        a._pyboy = pb
        a.running = True
        a._last_wall = 0
        mem = pb.memory
        # world / player
        _w8(mem, W_CUR_MAP, 0)  # Pallet Town
        _w8(mem, W_X_COORD, 7)
        _w8(mem, W_Y_COORD, 9)
        _w8(mem, W_PLAYER_DIRECTION, 4)  # up
        _w8(mem, W_OBTAINED_BADGES, 0b101)
        mem[W_PLAYER_MONEY] = 0x01
        mem[W_PLAYER_MONEY + 1] = 0x23
        mem[W_PLAYER_MONEY + 2] = 0x45
        # party: 2 mons
        _w8(mem, W_PARTY_COUNT, 2)
        _w8(mem, W_PARTY_SPECIES + 0, 0x19)  # Pikachu
        _w8(mem, W_PARTY_SPECIES + 1, 0x04)  # Charmander
        b1 = W_PARTY_MONS
        _w8(mem, b1 + 0, 0x19)
        _w16(mem, b1 + 1, 35)
        _w8(mem, b1 + 4, 0)
        _w8(mem, b1 + 8, 84)
        _w8(mem, b1 + 9, 86)
        _w8(mem, b1 + 29, 15)
        _w8(mem, b1 + 33, 12)
        _w16(mem, b1 + 34, 40)
        _w16(mem, b1 + 36, 22)
        _w16(mem, b1 + 42, 18)
        b2 = W_PARTY_MONS + 0x2C
        _w8(mem, b2 + 0, 0x04)
        _w16(mem, b2 + 1, 12)
        _w8(mem, b2 + 4, 0x08)
        _w8(mem, b2 + 8, 10)
        _w8(mem, b2 + 29, 30)
        _w8(mem, b2 + 33, 5)
        _w16(mem, b2 + 34, 19)
        # bag: 1 potion
        _w8(mem, W_BAG_COUNT, 1)
        _w8(mem, W_BAG_ITEMS, 20)
        _w8(mem, W_BAG_ITEMS + 1, 2)
        # dialog box (bottom) with HELLO on row 13
        for y in range(12, 18):
            _w8(mem, W_TILEMAP + y * 20 + 19, 0x7C)
        _w8(mem, W_TILEMAP + 12 * 20 + 19, 0x7B)
        _w8(mem, W_TILEMAP + 17 * 20 + 19, 0x7E)
        for i, tile in enumerate([0x87, 0x84, 0x8B, 0x8B, 0x8E]):  # HELLO
            _w8(mem, W_TILEMAP + 13 * 20 + 1 + i, tile)
        # battle state
        _w8(mem, W_IS_IN_BATTLE, 1)
        _w8(mem, W_BATTLE_TYPE, 0)
        _w8(mem, W_BATTLE_MON_SPECIES, 0x19)
        _w16(mem, W_BATTLE_MON_HP, 20)
        _w8(mem, W_BATTLE_MON_STATUS, 0)
        _w8(mem, W_BATTLE_MON_MOVES, 84)
        _w8(mem, W_BATTLE_MON_LEVEL, 12)
        _w16(mem, W_BATTLE_MON_MAX_HP, 40)
        _w8(mem, W_BATTLE_MON_PP, 15)
        _w8(mem, W_ENEMY_MON_SPECIES, 0x13)  # Rattata
        _w16(mem, W_ENEMY_MON_HP, 10)
        _w8(mem, W_ENEMY_MON_MOVES, 33)
        _w8(mem, W_ENEMY_MON_LEVEL, 3)
        _w16(mem, W_ENEMY_MON_MAX_HP, 15)
        _w8(mem, W_CURRENT_MENU_ITEM, 1)
        _w8(mem, W_MAX_MENU_ITEM, 3)
        _w8(mem, W_TOP_MENU_X, 10)
        _w8(mem, W_TOP_MENU_Y, 14)

        snap = a.get_state()
        check("map location", snap["world"]["location"] == "Pallet Town", snap["world"])
        check("player cell", snap["player"]["cell"] == [7, 9], snap["player"])
        check("facing", snap["player"]["facing"] == "up", snap["player"]["facing"])
        check("badges", snap["player"]["badges"] == 2, snap["player"]["badges"])
        check("money BCD", snap["player"]["money"] == 12345, snap["player"]["money"])
        party = snap["player"]["party"]
        check("party count", len(party) == 2, len(party))
        check("party1 species", party[0]["species"] == "Pikachu", party[0]["species"])
        check("party1 hp", party[0]["hp"] == 35 and party[0]["max_hp"] == 40, party[0])
        check("party1 level", party[0]["level"] == 12, party[0]["level"])
        check("party1 move", party[0]["moves"] and party[0]["moves"][0]["name"] == "THUNDERSHOCK", party[0]["moves"])
        check("party2 species", party[1]["species"] == "Charmander", party[1]["species"])
        check("party2 hp", party[1]["hp"] == 12 and party[1]["max_hp"] == 19, party[1])
        check("party2 status", party[1]["status"] == 8, party[1]["status"])
        check("bag", snap["player"]["bag"] and snap["player"]["bag"][0]["qty"] == 2, snap["player"]["bag"])
        check("dialog text decoded", snap["dialog"].startswith("HELLO"), repr(snap["dialog"]))
        check("dialog active", snap["dialog_active"] is True)
        check("battle active", snap["battle_active"] is True and snap["battle"]["active"] is True)
        check("battle player", snap["battle"]["player"]["species"] == "Pikachu" and snap["battle"]["player"]["hp"] == 20, snap["battle"]["player"])
        check("battle enemy", snap["battle"]["enemy"]["species"] == "Rattata" and snap["battle"]["enemy"]["hp"] == 10, snap["battle"]["enemy"])
        check("battle enemy level", snap["battle"]["enemy"]["level"] == 3, snap["battle"]["enemy"])
        check("menu cursor", snap["menu"].get("cursor") == 1, snap["menu"])
        check("stage battle", snap["stage"] == "battle", snap["stage"])
        # act: confirm presses a, unknown returns False
        check("act confirm", a.act([{"action": "confirm", "frames": 4}]) is True)
        check("button pressed", "a" in pb.pressed, pb.pressed)
        check("unknown action false", a.act([{"action": "dance", "frames": 4}]) is False)
        check("frames ticked", pb.ticks > 0, pb.ticks)


def test_real_pyboy_start():
    print("== real PyBoy 2.x start ==")
    rom = "/usr/lib/python3.12/site-packages/pyboy/default_rom.gb"
    if not os.path.exists(rom):
        print("SKIP: no default_rom.gb")
        return
    import warnings
    warnings.filterwarnings("ignore")
    with tempfile.TemporaryDirectory() as tmp:
        a = PokemonPyBoyAdapter(rom=rom, data_dir=Path(tmp))
        ok = a.start()
        check("PyBoy 2.x start ok", ok, a.last_error)
        if ok:
            snap = a.get_state()
            check("state returned", isinstance(snap, dict) and "player" in snap and "battle" in snap)
            check("act works", a.act([{"action": "confirm", "frames": 2}]))
            check("save/load works", a.save_state(0) and a.load_state(0))
            a.stop()
            check("stop works", a.running is False)


if __name__ == "__main__":
    test_gen1_memory_mapping()
    test_real_pyboy_start()
    print(f"\n== {PASS} passed, {FAIL} failed ==")
    sys.exit(1 if FAIL else 0)
