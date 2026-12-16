"""Deck management + WebUI API contract tests.

Covers the "bot can build/save/inspect its own decks like a real player" loop:
- plain card-name/xN lists parse into main zone (same parser for tool + WebUI)
- card-name resolution is deduplicated and reports bridge errors
- build_deck saves the .ydk, selects it, persists the default deck config
- decks list always shows user-created decks even with 60+ AI presets
- show_deck returns grouped card names/counts/passwords
- WebUI /ygo/decks/import accepts plain name lists, selects the deck, and
  persists the config through the plugin manager
- stopping an engine leaves the YGO room (no bridge-side built-in AI takeover)

Run: python3 tests/deck_api_test.py
"""
from __future__ import annotations
import _bootstrap  # noqa: E402,F401

import asyncio
import json
import os
import sys
import tempfile
import threading
import types
from pathlib import Path
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kira_stubs  # noqa: E402
kira_stubs.install()

import mock_ygo_bridge as mock  # noqa: E402
from jev_game_plugin.main import KiraGameAgentPlugin  # noqa: E402
from jev_game_plugin import ygo_agent  # noqa: E402
from jev_game_plugin import ygo_preset_check as pc  # noqa: E402
from jev_game_plugin.ygo_ops import (  # noqa: E402
    format_deck_detail,
    format_decks,
    preset_deck_names,
    removed_preset_names,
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


class Ctx:
    def __init__(self, cfg, mgr=None):
        self.config = {"providers": {}}
        self.plugin_mgr = mgr
        self.notices = []

    async def publish_notice(self, sid, chain, is_mentioned=True):
        self.notices.append((sid, chain, is_mentioned))


class FakeMgr:
    def __init__(self, cfg):
        self.plugin_configs = {"KiraAI_jev_game_plugin": json.loads(json.dumps(cfg))}

    def get_plugin_config(self, pid):
        return json.loads(json.dumps(self.plugin_configs.get(pid, {})))


def base_cfg(port):
    return {
        "section_jev": {"backend": "laya", "api_key": "", "auto_decisions": False},
        "section_bridge": {"enabled_games": ["ygo_engine"], "tool_granularity": "merged"},
        "section_ygo": {"ygo_host": "127.0.0.1", "ygo_port": port,
                        "ygo_server": "s1.ygo233.com:233", "ygo_deck": ""},
        "section_notify": {"notify_enabled": False, "notify_min_interval": 0},
        "section_strategy": {}, "section_playbook": {}, "section_laya": {},
    }


NAMES = ["Dark Magician", "Blue-Eyes White Dragon", "Mystic Tomato",
         "Summoned Skull", "Gemini Elf", "Mystical Space Typhoon",
         "Pot of Greed", "Monster Reborn", "Trap Hole", "Mirror Force"]


def plain_main_list():
    # 10 names x3 copies + 10 distinct passwords = 40 cards
    return ", ".join(f"{n} x3" for n in NAMES) + ", " + ", ".join(
        str(90000000 + i) for i in range(10))


async def main():
    ban_state = {"status": "legal"}
    orig_ban_check = pc.check_deck_zones

    def fake_ban_check(zones, server=pc.DEFAULT_SERVER, timeout=6.0):
        if ban_state["status"] == "banned":
            return {"ok": True, "status": "banned", "server": server,
                    "error_type": 1, "card_id": 46986414, "detail": "type=1 card=46986414"}
        return {"ok": True, "status": "legal", "server": server, "detail": ""}

    pc.check_deck_zones = fake_ban_check
    print("== deck formatting (user decks default; presets hidden/all; illegal filtered) ==")
    legal = sorted(preset_deck_names())
    illegal = sorted(removed_preset_names())
    check("bundled preset list loaded", len(legal) == 15 and len(illegal) == 49,
          f"legal={len(legal)} illegal={len(illegal)}")
    decks = [{"name": n, "main": 40, "extra": 15, "side": 0} for n in legal]
    decks += [{"name": n, "main": 40, "extra": 0, "side": 0} for n in illegal[:2]]
    decks += [
        {"name": "my_own.ydk", "main": 40, "extra": 3, "side": 0},
        {"name": "AI_my_own.ydk", "main": 40, "extra": 1, "side": 0},
        {"name": "second.ydk", "main": 40, "extra": 0, "side": 0},
    ]
    out = format_decks({"decks": decks}, current="my_own.ydk")
    check("user deck listed first", out.splitlines()[2].startswith("- my_own.ydk"), out[:300])
    check("current deck marked", "← 当前" in out)
    check("AI_-named user deck still treated as user", "AI_my_own.ydk" in out, out[:400])
    check("legal presets hidden by default", legal[0] not in out and "另有 15 套内置预设" in out, out[:400])
    check("illegal presets filtered out", illegal[0] not in out and illegal[1] not in out, out[:400])
    out_all = format_decks({"decks": decks}, include_presets=True)
    check("all=true lists legal presets", all(n in out_all for n in legal), out_all[:300])
    check("all=true still hides illegal presets", illegal[0] not in out_all and illegal[1] not in out_all)
    out_no_user = format_decks({"decks": decks[:-3]}, current="")
    check("no user deck -> legal presets shown as starters",
          legal[0] in out_no_user and "还没有自己的卡组" in out_no_user, out_no_user[:300])
    check("no user deck -> illegal presets still hidden", illegal[0] not in out_no_user)
    out_current_preset = format_decks({"decks": decks}, current=legal[0])
    check("current preset stays visible with user decks",
          f"- {legal[0]}" in out_current_preset and "my_own.ydk" in out_current_preset, out_current_preset[:300])
    detail = format_deck_detail({"ok": True, "name": "x.ydk", "main_count": 2,
                                 "extra_count": 0, "side_count": 0,
                                 "main": [{"id": "46986414", "name": "黑魔术师", "count": 3}],
                                 "extra": [], "side": []})
    check("detail shows names/counts/id", "黑魔术师 x3 (46986414)" in detail, detail)

    # Existing-install cleanup: illegal presets removed, old default-content file kept.
    from jev_game_plugin.ygo_bridge_installer import YgoBridgeInstaller
    with tempfile.TemporaryDirectory() as td:
        decks_dir = Path(td) / "out" / "Decks"
        decks_dir.mkdir(parents=True)
        (decks_dir / illegal[0]).write_text("#illegal\n")
        default_bytes = (Path(ROOT) / "ygo_bridge" / "default_deck.ydk").read_bytes()
        (decks_dir / illegal[1]).write_bytes(default_bytes)
        (decks_dir / "my_kept.ydk").write_text("#mine\n")
        inst = YgoBridgeInstaller(SimpleNamespace(ygo_cfg={}))
        inst.dir = Path(td)
        removed_n = inst._prune_legacy_presets()
        check("legacy illegal preset removed", not (decks_dir / illegal[0]).exists() and removed_n == 1, removed_n)
        check("old default-content starter kept", (decks_dir / illegal[1]).exists())
        check("user deck untouched by prune", (decks_dir / "my_kept.ydk").exists())

    print("== plain card-name list parsing + dedupe ==")
    zones = ygo_agent._deck_zones(ydk="Dark Magician x3, Blue-Eyes White Dragon x2")
    check("ydk plain list expands xN", zones["main"] == ["Dark Magician"] * 3 + ["Blue-Eyes White Dragon"] * 2, zones)
    zones = ygo_agent._deck_zones(ydk="#created by x\n#main\n46986414\n#extra\n!side")
    check("standard ydk still parsed by zones", zones["main"] == ["46986414"], zones)

    class CountingAdapter:
        def __init__(self):
            self.calls = 0
            self.err = False

        def find_cards(self, q, exact, limit):
            self.calls += 1
            if self.err:
                return {"ok": False, "error": "db missing"}
            return {"ok": True, "cards": [
                {"id": 46986414 if q == "Dark Magician" else 89631139, "name": q}]}

    fake = CountingAdapter()
    resolved, err = await ygo_agent._resolve_card_names(
        fake, {"main": ["Dark Magician"] * 3 + ["Blue-Eyes White Dragon"] * 2, "extra": [], "side": []})
    check("name resolution deduped", fake.calls == 2, str(fake.calls))
    check("resolved ids correct", resolved["main"] == ["46986414"] * 3 + ["89631139"] * 2, resolved)
    fake.err = True
    _, err = await ygo_agent._resolve_card_names(fake, {"main": ["Dark Magician"], "extra": [], "side": []})
    check("bridge search error reported", "db missing" in err, err)

    print("== real plugin API + mock bridge ==")
    srv = mock.ThreadingHTTPServer(("127.0.0.1", 0), mock.YgoBridgeHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    # Local "online deck" HTTP source for URL import tests.
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    online_ids = [cid for cid in mock.CARD_IDS.keys() for _ in range(3)]
    online_ids += [str(91000000 + i) for i in range(10)]
    ONLINE_YDK = ("#created by online-test\n#main\n" + "\n".join(online_ids) +
                  "\n#extra\n!side\n")

    class DeckSourceHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/deck.ydk"):
                b = ONLINE_YDK.encode("utf-8-sig")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            elif self.path.startswith("/page"):
                b = b"<html><body>not a ydk</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args):
            pass

    web_srv = ThreadingHTTPServer(("127.0.0.1", 0), DeckSourceHandler)
    threading.Thread(target=web_srv.serve_forever, daemon=True).start()
    deck_url = f"http://127.0.0.1:{web_srv.server_address[1]}/deck.ydk"

    tmp = tempfile.mkdtemp(prefix="jev_cfg_")
    mgr_mod = types.ModuleType("core.plugin.manager")
    mgr_mod.PLUGIN_CONFIG_DIR = Path(tmp)
    sys.modules["core.plugin.manager"] = mgr_mod

    cfg = base_cfg(port)
    mgr = FakeMgr(cfg)
    ctx = Ctx(cfg, mgr)
    plugin = KiraGameAgentPlugin(ctx, cfg)
    await plugin.initialize()
    ev = SimpleNamespace(sid="qq:gm:deck-test")
    try:
        # 1) WebUI API import with a plain name list (no #main header).
        r = await plugin.api_ygo_deck_import({"name": "webui_names", "ydk": plain_main_list()})
        check("webui import ok", r.get("ok") is True, r)
        check("webui import selected", r.get("selected") is True, r)
        check("webui import counts", (r.get("main"), r.get("extra"), r.get("side")) == (40, 0, 0), r)
        check("runtime ygo_deck updated", plugin.ygo_cfg.get("ygo_deck") == "webui_names.ydk", plugin.ygo_cfg)
        cfg_file = mgr_mod.PLUGIN_CONFIG_DIR / "KiraAI_jev_game_plugin.json"
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        check("config file persisted deck", saved["section_ygo"]["ygo_deck"] == "webui_names.ydk", saved.get("section_ygo"))
        check("manager config updated", mgr.plugin_configs["KiraAI_jev_game_plugin"]["section_ygo"]["ygo_deck"] == "webui_names.ydk")

        # 2) Tool: show_deck shows grouped names + ids; decks lists it + current marker.
        out = await ygo_agent.lifecycle(plugin, ev, "show_deck", deck="webui_names")
        check("show_deck returns card contents", "Dark Magician x3 (46986414)" in out and "主40" in out, out[:240])
        out = await ygo_agent.lifecycle(plugin, ev, "decks")
        check("decks lists imported deck", "webui_names.ydk" in out and "← 当前" in out, out[:300])
        mock.STATE.decks["AI_Apophis.ydk"] = {"name": "AI_Apophis.ydk",
                                               "main": list(mock.DEFAULT_DECK), "extra": [], "side": []}
        out_default = await ygo_agent.lifecycle(plugin, ev, "decks")
        check("tool decks hides legal preset by default",
              "AI_Apophis.ydk" not in out_default and "另有 1 套内置预设" in out_default, out_default[:300])
        out_all = await ygo_agent.lifecycle(plugin, ev, "decks", all=True)
        check("tool decks all=true shows legal preset", "AI_Apophis.ydk" in out_all, out_all[:300])

        # 2b) Tool ops: build_deck (plain card names) saves + selects + persists;
        #     set_deck switches back and persists; show_deck reads it back.
        out = await ygo_agent.lifecycle(plugin, ev, "build_deck", name="tool_deck",
                                        ydk=plain_main_list())
        check("tool build_deck saved+selected", "卡组已保存：tool_deck.ydk" in out and "当前卡组" in out, out[:260])
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        check("tool build_deck persisted config", saved["section_ygo"]["ygo_deck"] == "tool_deck.ydk")
        out = await ygo_agent.lifecycle(plugin, ev, "set_deck", deck="webui_names.ydk")
        check("tool set_deck ok", "已选用卡组 webui_names.ydk" in out, out[:200])
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        check("tool set_deck persisted config", saved["section_ygo"]["ygo_deck"] == "webui_names.ydk")

        # 2b2) User-built / imported decks also get server banlist validation
        #      with the offending card name + password.
        ban_state["status"] = "banned"
        out_ban = await ygo_agent.lifecycle(plugin, ev, "build_deck", name="illegal_user",
                                            ydk=plain_main_list())
        check("banned user build rejected with card name",
              "未通过禁卡表检测" in out_ban and "Dark Magician" in out_ban and "46986414" in out_ban,
              out_ban[:300])
        check("banned user deck not saved", "illegal_user.ydk" not in mock.STATE.decks)
        ban_import = await plugin.api_ygo_deck_import({"name": "illegal_import", "ydk": plain_main_list()})
        check("banned WebUI import rejected with card name",
              ban_import.get("ok") is False and "Dark Magician" in ban_import.get("error", "")
              and "46986414" in ban_import.get("error", ""), ban_import)
        out_chk_ban = await ygo_agent.lifecycle(plugin, ev, "check_deck", deck="webui_names.ydk")
        check("check_deck reports illegal card",
              "未通过" in out_chk_ban and "Dark Magician" in out_chk_ban, out_chk_ban[:300])
        ban_state["status"] = "legal"
        out_chk_ok = await ygo_agent.lifecycle(plugin, ev, "check_deck", deck="webui_names.ydk")
        check("check_deck reports legal", "通过" in out_chk_ok and "未通过" not in out_chk_ok, out_chk_ok[:240])

        # 2c) Online deck import: fetch a raw .ydk over HTTP, reject HTML/non-http.
        tmp_txt = ygo_agent._fetch_deck_text_from_url(deck_url)
        check("online ydk fetched", "#main" in tmp_txt and "46986414" in tmp_txt)
        try:
            ygo_agent._fetch_deck_text_from_url("file:///etc/passwd")
            check("non-http url rejected", False)
        except Exception as e:
            check("non-http url rejected", "http" in str(e), str(e))
        try:
            ygo_agent._fetch_deck_text_from_url(
                f"http://127.0.0.1:{web_srv.server_address[1]}/page")
            check("html page rejected", False)
        except Exception as e:
            check("html page rejected", "网页" in str(e), str(e))
        r_url = await plugin.api_ygo_deck_import({"name": "online_api", "ydk_url": deck_url})
        check("webui online import ok", r_url.get("ok") is True and r_url.get("selected") is True, r_url)
        check("webui online deck saved", "online_api.ydk" in mock.STATE.decks, str(list(mock.STATE.decks))[:200])
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        check("webui online deck persisted", saved["section_ygo"]["ygo_deck"] == "online_api.ydk")
        out_url = await ygo_agent.lifecycle(plugin, ev, "build_deck", name="online_tool", ydk_url=deck_url)
        check("tool online build_deck ok", "卡组已保存：online_tool.ydk" in out_url, out_url[:240])
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        check("tool online deck persisted", saved["section_ygo"]["ygo_deck"] == "online_tool.ydk")
        # switch back to the deck used by the host assertion below
        out = await ygo_agent.lifecycle(plugin, ev, "set_deck", deck="webui_names.ydk")
        check("set_deck back after online tests", "已选用卡组 webui_names.ydk" in out, out[:200])

        # 3) host (no explicit deck) uses the selected deck.
        out = await ygo_agent.lifecycle(plugin, ev, "host", room="deckroom")
        check("host uses saved default deck", "卡组=webui_names.ydk" in out, out[:240])

        # 5) stopping the engine closes the room on the bridge.
        eng = plugin._default_engine(ev.sid, "ygo_engine")
        await plugin._stop_engine(f"{ev.sid}::ygo_engine")
        check("engine stop removes room", "deckroom" not in mock.STATE.rooms, str(list(mock.STATE.rooms)))

        # 6) config GET/POST roundtrip visible to frontend.
        got = await plugin.api_get_config()
        check("GET /config has full sections", {"section_jev", "section_bridge", "section_ygo",
                                               "section_playbook", "section_strategy", "section_notify",
                                               "section_laya"} <= set(got))
        got["section_ygo"]["ygo_server"] = "example.test:233"
        res = await plugin.api_set_config(got)
        check("POST /config ok", res.get("ok") is True, res)
        check("POST /config hot applied", plugin.ygo_cfg["ygo_server"] == "example.test:233")
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        check("POST /config persisted", saved["section_ygo"]["ygo_server"] == "example.test:233")
        status = await plugin.api_status()
        check("status has frontend keys", {"engines", "backend", "auto_decisions", "engine_key",
                                           "jev_stats", "notify", "events", "ygo"} <= set(status))
        prov = await plugin.api_list_providers()
        check("providers shape", isinstance(prov.get("providers"), list))

        # 7) hot-switching the decision backend must update engines that are
        #    already running (they cached the old client object).
        await ygo_agent.lifecycle(plugin, ev, "host", room="deckroom2")
        eng2 = plugin._default_engine(ev.sid, "ygo_engine")
        check("engine created for backend hot-swap", eng2 is not None)
        cfg2 = await plugin.api_get_config()
        cfg2["section_jev"] = {**cfg2.get("section_jev", {}), "backend": "jev",
                               "api_key": "test-key", "model": "jev-latest", "base_url": ""}
        await plugin.api_set_config(cfg2)
        check("backend hot-swapped", plugin.backend_name == "jev", plugin.backend_name)
        check("running engine sees new backend client", eng2 is not None and eng2.client is plugin.client)
        check("engine backend cache reset", eng2 is not None and eng2._backend_checked_at == 0.0)
        await plugin._stop_engine(f"{ev.sid}::ygo_engine")
        check("deckroom2 closed after stop", "deckroom2" not in mock.STATE.rooms, str(list(mock.STATE.rooms)))
    finally:
        pc.check_deck_zones = orig_ban_check
        await plugin.terminate()
        srv.shutdown()
        web_srv.shutdown()

    # restore module for other tests in same process (not needed cross-process)
    sys.modules.pop("core.plugin.manager", None)
    print(f"\n== {PASS} passed, {FAIL} failed ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
