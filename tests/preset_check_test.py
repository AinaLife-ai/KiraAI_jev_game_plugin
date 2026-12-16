"""Automatic 233 preset legality checker tests (offline, injected probe)."""
from __future__ import annotations
import _bootstrap  # noqa: E402,F401
import kira_stubs  # noqa: E402
kira_stubs.install()

import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from jev_game_plugin import ygo_preset_check as pc
from jev_game_plugin import ygo_agent
from jev_game_plugin.ygo_ops import (
    format_decks, preset_deck_names, removed_preset_names, set_preset_state_path,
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


DECK = "#main\n" + "\n".join(["46986414"] * 3 + [str(90000000 + i) for i in range(37)]) + "\n#extra\n!side\n"


def make_install(td: Path, src_names, out_names):
    src = td / "windbot-src" / "Decks"
    out = td / "out" / "Decks"
    src.mkdir(parents=True)
    out.mkdir(parents=True)
    for n in src_names:
        (src / n).write_text(DECK, encoding="utf-8")
    for n in out_names:
        (out / n).write_text(DECK, encoding="utf-8")
    return src, out


def main():
    print("== checker reconcile + cache + dynamic classifier ==")
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        names = ["AI_Keep.ydk", "AI_New.ydk", "AI_Err.ydk", "AI_Banned.ydk", "AI_Preserved.ydk"]
        src, out = make_install(td, names, names)
        default_bytes = (Path(__file__).resolve().parent.parent / "ygo_bridge" / "default_deck.ydk").read_bytes()
        (out / "AI_Preserved.ydk").write_bytes(default_bytes)
        (out / "AI_New.ydk").unlink()  # will be restored
        (out / "my_own.ydk").write_text(DECK, encoding="utf-8")
        now = time.time()
        pc._write_cache(td, {
            "ok": True, "checked_at": now - 8 * 86400, "server": pc.DEFAULT_SERVER,
            "legal": ["AI_Keep.ydk", "AI_Err.ydk"],
            "removed": ["AI_New.ydk", "AI_Banned.ydk", "AI_Preserved.ydk"],
        })
        check("stale cache is due", pc.is_due(td, now=now) is True)

        verdicts = {
            "AI_Keep.ydk": ("legal", ""),
            "AI_New.ydk": ("legal", ""),
            "AI_Err.ydk": ("error", "timeout"),
            "AI_Banned.ydk": ("banned", "type=1 card=123"),
            "AI_Preserved.ydk": ("banned", "type=1 card=456"),
        }
        res = pc.check_presets(td, probe_fn=lambda n, p: verdicts[n], now=now)
        check("check ok", res.get("ok") is True, res)
        check("legal includes retained error preset",
              set(res["legal"]) == {"AI_Keep.ydk", "AI_New.ydk", "AI_Err.ydk"}, res.get("legal"))
        check("removed computed from candidates",
              set(res["removed"]) == {"AI_Banned.ydk", "AI_Preserved.ydk"}, res.get("removed"))
        check("newly legal deck restored", res.get("restored") == ["AI_New.ydk"] and (out / "AI_New.ydk").exists(),
              res.get("restored"))
        check("banned deck deleted", res.get("deleted") == ["AI_Banned.ydk"] and not (out / "AI_Banned.ydk").exists(),
              res.get("deleted"))
        check("default-content old starter preserved", (out / "AI_Preserved.ydk").exists())
        check("user deck untouched", (out / "my_own.ydk").exists())
        check("errors recorded", "AI_Err.ydk" in res.get("errors", {}), res.get("errors"))
        check("cache written with checked_at", pc.load_cache(td)["checked_at"] == now)
        check("fresh cache not due", pc.is_due(td, now=now + 60) is False)
        check("weekly due after 7 days", pc.is_due(td, now=now + 7 * 86400 + 1) is True)

        # dynamic classifier overlay
        set_preset_state_path(pc.cache_path(td))
        try:
            check("dynamic legal names", preset_deck_names() == {"AI_Keep.ydk", "AI_New.ydk", "AI_Err.ydk"},
                  preset_deck_names())
            check("dynamic removed names", removed_preset_names() == {"AI_Banned.ydk", "AI_Preserved.ydk"},
                  removed_preset_names())
            decks = [{"name": n, "main": 40} for n in names] + [{"name": "my_own.ydk", "main": 40}]
            listing = format_decks({"decks": decks}, current="my_own.ydk")
            check("dynamic classifier hides removed presets", "AI_Banned.ydk" not in listing and "AI_Preserved.ydk" not in listing)
            listing_all = format_decks({"decks": decks}, include_presets=True)
            check("dynamic classifier shows legal presets on all=true",
                  "AI_New.ydk" in listing_all and "AI_Err.ydk" in listing_all)
        finally:
            set_preset_state_path(None)

    print("== failed probe keeps files and retries sooner ==")
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        src, out = make_install(td, ["A.ydk", "B.ydk"], ["A.ydk", "B.ydk"])
        now = time.time()
        res = pc.check_presets(td, probe_fn=lambda n, p: ("error", "offline"), now=now)
        check("all-error check reports failure", res.get("ok") is False, res)
        check("all-error keeps preset files", (out / "A.ydk").exists() and (out / "B.ydk").exists())
        check("failed cache retries after 6h (not now)",
              pc.is_due(td, now=now + 60) is False and pc.is_due(td, now=now + 6 * 3600 + 1) is True)

    print("== tool check_presets output ==")
    async def fake_run(server=""):
        return {"ok": True, "checked_at": time.time(), "server": "s1.ygo233.com:233",
                "legal": ["A.ydk"], "removed": ["B.ydk"], "total": 2,
                "restored": ["A.ydk"], "deleted": [], "errors": {}}
    fake_plugin = SimpleNamespace(
        ygo_installer=SimpleNamespace(dir=Path("/tmp"), _run_script_path=lambda: Path(__file__)),
        ygo_cfg={}, run_preset_check=fake_run,
    )
    import asyncio
    out_txt = asyncio.run(ygo_agent.lifecycle(
        fake_plugin, SimpleNamespace(sid="s"), "check_presets"))
    check("check_presets tool text", "合法 1 套" in out_txt and "移除 1 套" in out_txt
          and "恢复" in out_txt, out_txt[:240])

    print("== check_deck_zones parsing for user decks ==")
    orig_probe = pc._probe_zones
    orig_choose = pc.choose_transport
    try:
        pc.choose_transport = lambda h, p, timeout=6.0: ("direct", "")
        pc._probe_zones = lambda z, h, p, tr, timeout=6.0: ("banned", "type=1 card=73628505")
        r = pc.check_deck_zones({"main": ["46986414"] * 40, "extra": [], "side": []}, "s1.ygo233.com:233")
        check("user deck banned parsed", r.get("status") == "banned" and r.get("card_id") == 73628505
              and r.get("error_type") == 1 and r.get("ok") is True, r)
        pc._probe_zones = lambda z, h, p, tr, timeout=6.0: ("legal", "")
        r = pc.check_deck_zones({"main": ["46986414"] * 40, "extra": [], "side": []}, "s1.ygo233.com:233")
        check("user deck legal parsed", r.get("status") == "legal" and r.get("ok") is True, r)
        pc._probe_zones = lambda z, h, p, tr, timeout=6.0: ("error", "timeout")
        r = pc.check_deck_zones({"main": ["46986414"] * 40, "extra": [], "side": []}, "s1.ygo233.com:233")
        check("user deck error parsed", r.get("status") == "error" and r.get("ok") is False
              and "timeout" in r.get("error", ""), r)
    finally:
        pc._probe_zones = orig_probe
        pc.choose_transport = orig_choose

    print("== plugin run_preset_check integration ==")
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        make_install(td, ["P1.ydk", "P2.ydk"], ["P1.ydk", "P2.ydk"])
        (td / "run_bridge.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        from jev_game_plugin.main import KiraGameAgentPlugin

        class Ctx:
            def __init__(self):
                self.config = {"providers": {}}
                self.plugin_mgr = None
            async def publish_notice(self, *a, **k):
                pass
            def get_plugin_data_dir(self):
                return None

        cfg = {"section_jev": {"backend": "laya", "auto_decisions": False},
               "section_bridge": {"enabled_games": ["ygo_engine"]},
               "section_ygo": {}, "section_notify": {"notify_enabled": False}}
        plugin = KiraGameAgentPlugin(Ctx(), cfg)
        plugin.ygo_installer.dir = td
        original = pc.check_presets

        def fake_check(install_dir, server=pc.DEFAULT_SERVER, probe_fn=None, now=None, max_workers=4):
            return original(install_dir, server=server,
                            probe_fn=lambda n, p: ("legal", ""), now=now)

        pc.check_presets = fake_check
        try:
            res = asyncio.run(plugin.run_preset_check("s1.ygo233.com:233"))
            check("plugin run_preset_check ok", res.get("ok") is True, res)
            check("plugin preset cache written", pc.load_cache(td) is not None)
            check("plugin updates live classifier",
                  preset_deck_names() == {"P1.ydk", "P2.ydk"}, preset_deck_names())
            check("plugin check marks cache fresh", pc.is_due(td) is False)
        finally:
            pc.check_presets = original
            set_preset_state_path(None)

    print(f"\n== {PASS} passed, {FAIL} failed ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
