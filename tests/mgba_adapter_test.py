"""Offline tests for Emerald Gen3 adapter (charmap, party, battle, tables)."""
from __future__ import annotations
import _bootstrap  # noqa: E402,F401
import struct, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "tests"))
import kira_stubs  # noqa: E402
kira_stubs.install()
from jev_game_plugin.bridge.adapters import mgba_socket as mg  # noqa: E402
from jev_game_plugin.bridge.adapters.gen3_data import ITEM_NAMES, MAP_NAMES, MOVE_NAMES, SPECIES_NAMES  # noqa: E402

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"  ✓ {name}")
    else: FAIL += 1; print(f"  ✗ {name} {detail}")

def make_mon(p, ot=0x0D2F6DFD, sp=280):
    slots = [bytearray(12) for _ in range(4)]
    order = mg.SUBSTRUCT_ORDER[p % 24]
    slots[order[0]] = bytearray(struct.pack("<HHIBBH", sp, 0, 0, 0, 0, 0))
    slots[order[1]] = bytearray(struct.pack("<4H4B", 10, 45, 0, 0, 35, 40, 0, 0))
    sec = bytearray().join(slots); key = p ^ ot
    for i in range(0, 48, 4):
        struct.pack_into("<I", sec, i, struct.unpack_from("<I", sec, i)[0] ^ key)
    box = struct.pack("<II", p, ot) + b"\0" * 10 + bytes([2, 0]) + b"\0" * 7 + b"\0" + struct.pack("<HH", 0, 0)
    return bytes(box + sec) + struct.pack("<IBBHH", 0, 5, 0, 20, 20) + b"\0" * 10

def main():
    global PASS, FAIL
    print("== Emerald charmap/party/battle tables ==")
    raw = bytes.fromhex("09d904e93cfb054309d90773030f089e3cfb0d980c0c0e2c0cf0079d37fb0b4b095f036102480d980d70fe016307d7096601c40c0437fb")
    txt = mg.decode_emerald_text(raw)
    check("chinese text decoded", txt.startswith("你好！") and "宝可梦博士" in txt, txt)
    check("controls become newlines", "\n" in txt and "切页" not in txt)
    check("charmap loaded", len(mg._CN_CHARMAP) > 3000, len(mg._CN_CHARMAP))
    live = mg.decode_emerald_text(bytes.fromhex("0f000bd8030b0bbd0d8c0e670d02089e027808293cfb"))
    check("battle text decoded", live == "野生的蛇纹熊跳了出来！", live)
    mon = mg._parse_party_mon(make_mon(0x3E1E5282))
    check("party mon parsed", mon is not None, mon)
    check("species/level/hp", mon and mon["species"] == "TORCHIC" and mon["level"] == 5 and mon["hp"] == 20, mon)
    check("moves/pp", mon and [m["name"] for m in mon["moves"]] == ["SCRATCH", "GROWL"]
          and [m["pp"] for m in mon["moves"]] == [35, 40], mon)
    check("all 24 substruct orders", all(mg._parse_party_mon(make_mon(p))["species_id"] == 280 for p in range(24)))
    bm = bytearray(0x58); struct.pack_into("<H", bm, 0, 288)
    struct.pack_into("<HH", bm, 0x0C, 33, 45); bm[0x24] = 35; bm[0x25] = 40
    struct.pack_into("<H", bm, 0x28, 13); bm[0x2A] = 2; struct.pack_into("<H", bm, 0x2C, 13)
    b = mg._parse_battle_mon(bytes(bm))
    check("battle mon parsed", b and b["species"] == "ZIGZAGOON" and b["level"] == 2
          and b["hp"] == 13 and [m["name"] for m in b["moves"]] == ["TACKLE", "GROWL"], b)
    check("map names", MAP_NAMES.get("25-40") == "Inside Of Truck"
          and MAP_NAMES.get("0-9") == "Littleroot Town" and "Professor Birchs Lab" in MAP_NAMES.get("1-4", ""))
    check("item/move names", ITEM_NAMES.get(13) == "POTION" and MOVE_NAMES.get(10) == "SCRATCH")
    check("emerald addresses", mg.EMERALD["main_in_battle"] == 0x030026F9 and mg.EMERALD["player_party"] == 0x020244EC)
    print("== chain interruption / main-LLM state formatting ==")
    from jev_game_plugin.main import KiraGameAgentPlugin
    ci = KiraGameAgentPlugin._chain_interrupted
    base = {"battle": {"active": False}, "world": {"map_key": "0-9", "map": "Littleroot Town"},
            "player": {"party": [{"species": "TORCHIC", "level": 5, "hp": 20, "status": 0}]}}
    check("chain stops on battle start", ci(None, base, {**base, "battle": {"active": True}}))
    check("chain stops on map change", ci(None, base, {**base, "world": {"map_key": "0-16", "map": "Route101"}}))
    check("chain stops on party damage", ci(None, base, {**base, "player": {"party": [{"species": "TORCHIC", "level": 5, "hp": 14, "status": 0}]}}))
    check("chain continues on same state", not ci(None, base, base))
    check("ygo chain interruption preserved",
          ci(None, {"game": {"turn": 1, "phase": "main1", "my_lp": 8000, "op_lp": 8000}},
             {"game": {"turn": 1, "phase": "battle", "my_lp": 8000, "op_lp": 8000}}))

    print(f"\n== {PASS} passed, {FAIL} failed ==")
    return 1 if FAIL else 0

if __name__ == "__main__":
    raise SystemExit(main())
