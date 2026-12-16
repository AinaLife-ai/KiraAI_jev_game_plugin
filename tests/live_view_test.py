"""Live view + screenshot tests (plugin APIs + tool screenshot attach)."""
from __future__ import annotations
import asyncio
import base64
import os
import sys
import threading
from types import SimpleNamespace

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "tests"))

import _bootstrap  # noqa: E402,F401
import kira_stubs  # noqa: E402
kira_stubs.install()

import mock_ygo_bridge as mock  # noqa: E402
from jev_game_plugin.main import KiraGameAgentPlugin  # noqa: E402
from jev_game_plugin import shots  # noqa: E402
from jev_game_plugin.tools import build_tools_for  # noqa: E402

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

class FakeCtx:
    def __init__(self):
        self.config = {}
        self.plugin_mgr = None
        self.notices = []
        self.sent = []

    async def publish_notice(self, sid, chain, is_mentioned=True):
        self.notices.append((sid, chain, is_mentioned))

    async def send_message_chain(self, sid, chain):
        self.sent.append((sid, chain))
        return SimpleNamespace(ok=True)

def start_bridge():
    srv = mock.ThreadingHTTPServer(("127.0.0.1", 0), mock.YgoBridgeHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, srv.server_address[1]

def free_port():
    import socket as _sock
    s = _sock.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port

async def test_ygo_live():
    print("== YGO live board + screenshot tool ==")
    srv, port = start_bridge()
    ctx = FakeCtx()
    cfg = {
        "section_jev": {"backend": "jev", "api_key": "", "decision_hz": 5.0},
        "section_bridge": {"enabled_games": ["ygo_engine"], "tool_granularity": "merged", "live_view": True},
        "section_ygo": {"ygo_mode": "network", "ygo_host": "127.0.0.1", "ygo_port": port},
        "section_notify": {"notify_enabled": True, "notify_min_interval": 0.0, "notify_screenshot": True},
    }
    plugin = KiraGameAgentPlugin(ctx, cfg)
    await plugin.initialize()
    event = SimpleNamespace(sid="qq:gm:1")
    tools = {t.name: t for t in build_tools_for("ygo_engine", plugin)}
    try:
        out = await tools["game_ygo"].execute(event, op="host", room="livetest", deck="dragon.ydk")
        check("host room ok", "livetest" in out or "房间" in out, out[:120])
        adapter = plugin._default_engine(event.sid, "ygo_engine").adapter
        # second player joins via a raw HTTP call (simulate a human)
        import requests
        r = requests.post(f"http://127.0.0.1:{port}/join", json={"room": "livetest", "session": "human", "deck": "dragon.ydk"})
        check("human joined", r.status_code == 200, r.text[:120])
        human_session = (r.json() or {}).get("session", "")
        requests.post(f"http://127.0.0.1:{port}/ready",
                      json={"session": human_session, "ready": True}, timeout=5)
        await tools["game_ygo"].execute(event, op="ready")
        out = await tools["game_ygo"].execute(event, op="start")
        await asyncio.sleep(0.2)
        snap_now = await asyncio.to_thread(adapter.get_state)
        check("duel started", (snap_now or {}).get("stage") == "dueling", str(snap_now.get("stage")))
        info = await plugin.api_live_info()
        check("live info enabled", info["enabled"] is True)
        check("live info ygo available", info["ygo"].get("available") is True, info["ygo"])
        res = await plugin.api_live_ygo()
        check("live ygo ok", res.get("ok") is True, str(res)[:160])
        png = base64.b64decode(res.get("image", ""))
        check("live ygo png header", png[:8] == b"\x89PNG\r\n\x1a\n", png[:8])
        check("live ygo has actions", isinstance(res.get("actions"), list), res.get("actions"))
        # screenshot via tool
        st = await tools["game_ygo_duel"].execute(event, op="state", screenshot=True)
        check("duel state screenshot note", "截图" in st, st[-160:])
        check("image sent to chat", len(ctx.sent) >= 1, ctx.sent)
        if ctx.sent:
            sid, chain = ctx.sent[-1]
            elems = getattr(chain, "elements", None) or getattr(chain, "message_list", [])
            check("chain contains image element", any(type(e).__name__ == "Image" for e in elems), str(elems))
            check("tool screenshot chain is bare image (no caption text)",
                  len(elems) == 1 and type(elems[0]).__name__ == "Image", str(elems))
        # live action: there must be legal options in the duel, and clicking one works
        res2 = await plugin.api_live_ygo()
        acts = res2.get("actions") or []
        check("live ygo has clickable options", len(acts) >= 1, str(acts)[:160])
        if acts:
            opt = acts[0]["option"]
            act_res = await plugin.api_live_ygo_act({"option": str(opt)})
            check("live ygo act accepted", act_res.get("ok") is True, str(act_res)[:160])
            check("live ygo act keeps options valid", "option" in act_res or act_res.get("ok") is True, str(act_res)[:120])
        bad_act = await plugin.api_live_ygo_act({"option": "999"})
        check("live ygo invalid option rejected", bad_act.get("ok") is False, str(bad_act)[:120])
        # screenshot endpoint
        sh = await plugin.api_live_ygo_shot({})
        check("live ygo shot saved", sh.get("ok") is True and os.path.exists(sh.get("path", "")), str(sh)[:160])
        await tools["game_ygo"].execute(event, op="leave")
    finally:
        await plugin.terminate() if hasattr(plugin, "terminate") else None
        srv.shutdown()

async def test_mgba_live():
    print("== mGBA live frame + key + screenshot ==")
    rom = os.environ.get("JEV_TEST_ROM", "/var/minis/workspace/jev_audit/roms/emerald.gba")
    if not os.path.exists(rom):
        print(f"  - skip mGBA live test (ROM not found: {rom})")
        return
    ctx = FakeCtx()
    port = free_port()
    cfg = {
        "section_jev": {"backend": "jev", "api_key": "", "decision_hz": 1.0},
        "section_bridge": {"enabled_games": ["mgba_http"], "tool_granularity": "merged", "live_view": True,
                           "rom": rom, "mgba_port": port},
        "section_ygo": {}, "section_notify": {"notify_enabled": False},
    }
    plugin = KiraGameAgentPlugin(ctx, cfg)
    await plugin.initialize()
    event = SimpleNamespace(sid="qq:gm:2")
    eng = plugin._get_or_create_engine(event.sid, "mgba_http")
    check("engine created", eng is not None)
    try:
        ok = await asyncio.to_thread(eng.adapter.start)
        check("mgba adapter started", ok, getattr(eng.adapter, "last_error", ""))
        await asyncio.sleep(0.4)
        info = await plugin.api_live_info()
        check("live info gba available", info["gba"].get("available") is True, info["gba"])
        res = await plugin.api_live_gba(2)
        check("live gba ok", res.get("ok") is True, str(res)[:160])
        png = base64.b64decode(res.get("image", ""))
        check("live gba png header", png[:8] == b"\x89PNG\r\n\x1a\n")
        check("live gba width/height", res.get("width") == 240 and res.get("height") == 160, str(res.get("width")))
        f1 = res.get("frame")
        k = await plugin.api_live_gba_key({"key": "start", "hold_ms": 60})
        check("live gba key ok", k.get("ok") is True, str(k))
        k2 = await plugin.api_live_gba_key({"key": "l", "hold_ms": "bad"})
        check("live gba shoulder L + bad hold tolerated", k2.get("ok") is True and k2.get("key") == "l", str(k2))
        k3 = await plugin.api_live_gba_key({"key": "nope"})
        check("live gba unknown key rejected", k3.get("ok") is False, str(k3))
        await asyncio.sleep(0.2)
        res2 = await plugin.api_live_gba(2)
        check("frame advanced after key", (res2.get("frame") or 0) > (f1 or 0), f"{f1} -> {res2.get('frame')}")
        sh = await plugin.api_live_gba_shot({})
        check("live gba shot saved", sh.get("ok") is True and os.path.exists(sh.get("path", "")), str(sh)[:160])
        # live_view off gates the API
        plugin.bridge_cfg["live_view"] = False
        gated = await plugin.api_live_gba(2)
        check("live_view=false gates live API", gated.get("ok") is False, str(gated))
        plugin.bridge_cfg["live_view"] = True
        # tool screenshot attach (game_inspect scope=state screenshot=true)
        out = await plugin.game_inspect(event, scope="state", screenshot=True)
        check("game_inspect screenshot note", "截图" in out, out[-160:])
        check("gba image sent", len(ctx.sent) >= 1, ctx.sent)
        if ctx.sent:
            elems = ctx.sent[-1][1].elements
            check("gba screenshot is bare image (no caption text)",
                  len(elems) == 1 and type(elems[0]).__name__ == "Image", elems)
        # ---- real-ROM savestate: menu detection + turn/step frames ----
        state_src = os.environ.get("JEV_TEST_STATE", "/tmp/emerald_states/state_0.ss1")
        if os.path.exists(state_src):
            import shutil
            sd = eng.adapter._state_dir
            os.makedirs(sd, exist_ok=True)
            shutil.copy(state_src, os.path.join(sd, "state_0.ss1"))
            loaded = await asyncio.to_thread(eng.adapter.load_state, 0)
            check("savestate loaded", loaded)
            await asyncio.sleep(0.4)
            s0 = await asyncio.to_thread(eng.adapter.get_state)
            check("savestate is overworld house", "Brendans House" in str(s0.get("world", {}).get("map", "")),
                  s0.get("world", {}).get("map"))
            check("menu closed initially", s0.get("menu") is None, s0.get("menu"))
            await asyncio.to_thread(eng.adapter.act, [{"action": "menu", "frames": 8}])
            await asyncio.sleep(0.4)
            s1 = await asyncio.to_thread(eng.adapter.get_state)
            check("menu open detected (pixel probe)",
                  isinstance(s1.get("menu"), dict) and s1["menu"].get("open") is True, s1.get("menu"))
            await asyncio.to_thread(eng.adapter.act, [{"action": "cancel", "frames": 8}])
            await asyncio.sleep(0.4)
            s2 = await asyncio.to_thread(eng.adapter.get_state)
            check("menu closed after cancel", s2.get("menu") is None, s2.get("menu"))
            # direction default: 16 frames turns + walks one tile in one press
            cell0 = tuple(s2["player"]["cell"])
            out = await plugin.game_command(event, action="move_left")
            s3 = await asyncio.to_thread(eng.adapter.get_state)
            check("game_command direction default 16f walks one tile",
                  tuple(s3["player"]["cell"]) != cell0 and "已执行 move_left（16 帧）" in out, out[:200])
            check("game_command returns settled state summary", "当前状态" in out, out[:200])
            # 8 frames only turns when facing the opposite direction
            c4 = tuple(s3["player"]["cell"])
            await asyncio.to_thread(eng.adapter.act, [{"action": "move_right", "frames": 8}])
            await asyncio.sleep(0.35)
            s5 = await asyncio.to_thread(eng.adapter.get_state)
            check("8f direction press only turns when facing away",
                  tuple(s5["player"]["cell"]) == c4 and s5["player"]["facing"] == "east",
                  f"{s5['player'].get('cell')} {s5['player'].get('facing')}")
    finally:
        await asyncio.to_thread(eng.adapter.stop)

async def test_notify_image():
    print("== notify channels: wake (LLM) vs chat (user, ride-along screenshot) ==")
    from jev_game_plugin.notify import NotifyRouter, _accepts_image
    from jev_game_plugin.main import KiraGameAgentPlugin
    check("_send_notice accepts image kwarg", _accepts_image(KiraGameAgentPlugin._send_notice))
    check("_send_chat accepts image kwarg", _accepts_image(KiraGameAgentPlugin._send_chat))
    import inspect as _inspect
    check("_send_screenshot has no caption parameter",
          "caption" not in _inspect.signature(KiraGameAgentPlugin._send_screenshot).parameters)
    sent = []
    chat_sent = []

    async def send(sid, text, image=None):
        sent.append((sid, text, image))

    async def chat_send(sid, text, image=None):
        chat_sent.append((sid, text, image))

    calls = {"n": 0}

    def factory():
        calls["n"] += 1
        return "/tmp/fake.png"

    r = NotifyRouter(send, chat_send=chat_send, min_interval=0.5, default_session=True)
    r.start()
    # wake channel: per-fingerprint dedupe
    r.enqueue("e1", "need_input", "W1", ["qq:gm:1"], dedupe_key="fp1")
    await asyncio.sleep(0.1)
    r.enqueue("e1", "need_input", "W2", ["qq:gm:1"], dedupe_key="fp1")   # deduped
    await asyncio.sleep(0.1)
    # chat channel: ride-along screenshot; throttled per (sid, kind) by min_interval
    r.enqueue("e1", "need_input", "C1", ["qq:gm:1"], dedupe_key="", image=factory, channel="chat")
    await asyncio.sleep(0.15)
    r.enqueue("e1", "need_input", "C2", ["qq:gm:1"], dedupe_key="", image=factory, channel="chat")  # throttled
    await asyncio.sleep(0.1)
    await r.stop()
    check("wake channel sent once (deduped)", [t for _, t, _ in sent] == ["W1"], sent)
    check("chat channel sent with image", len(chat_sent) == 1 and chat_sent[0][2] == "/tmp/fake.png", chat_sent)
    check("throttled chat event did not call image factory", calls["n"] == 1, calls)
    check("stats count images/chat_sent", r.images == 1 and r.chat_sent == 1, r.stats())

    # _send_notice is wake-only (text to LLM, no image element);
    # _send_chat sends a bare picture to chat via send_message_chain (no LLM wake).
    ctx = FakeCtx()
    cfg = {"section_jev": {"backend": "jev", "api_key": ""}, "section_bridge": {"enabled_games": []},
           "section_ygo": {}, "section_notify": {"notify_enabled": False}}
    plugin = KiraGameAgentPlugin(ctx, cfg)
    await plugin._send_notice("qq:gm:1", "hi", image="/tmp/fake.png")
    check("notice text sent to LLM", len(ctx.notices) == 1 and ctx.notices[0][1].elements[0].text == "hi", ctx.notices)
    check("notice chain stays text-only", len(ctx.notices[0][1].elements) == 1, ctx.notices[0][1].elements)
    check("image delivered to chat separately", len(ctx.sent) == 1 and any(
        type(e).__name__ == "Image" for e in ctx.sent[0][1].elements), ctx.sent)

    ctx.sent.clear(); ctx.notices.clear()
    await plugin._send_chat("qq:gm:1", image="/tmp/fake.png")
    check("chat broadcast does not wake LLM", len(ctx.notices) == 0, ctx.notices)
    check("chat broadcast is a bare image (no caption text)",
          len(ctx.sent) == 1 and len(ctx.sent[0][1].elements) == 1
          and type(ctx.sent[0][1].elements[0]).__name__ == "Image", ctx.sent)
    # Even if a text is passed, the chat channel only ever sends the picture.
    ctx.sent.clear()
    await plugin._send_chat("qq:gm:1", "ignored", image="/tmp/fake.png")
    check("chat channel drops text argument",
          len(ctx.sent) == 1 and len(ctx.sent[0][1].elements) == 1
          and type(ctx.sent[0][1].elements[0]).__name__ == "Image", ctx.sent)

    # Without send_message_chain, chat broadcast fails gracefully (no crash)
    class CtxNoSend(FakeCtx):
        async def send_message_chain(self, sid, chain):
            raise AttributeError("no send_message_chain")
    ctx2 = CtxNoSend()
    plugin2 = KiraGameAgentPlugin(ctx2, cfg)
    await plugin2._send_chat("qq:gm:1", "hi", image="/tmp/fake.png")
    check("no send_message_chain tolerated", len(ctx2.sent) == 0 and len(ctx2.notices) == 0, ctx2.sent)

    # End-to-end: engine need_input event -> wake notice to LLM + chat broadcast
    # with ride-along screenshot to the user (single event, two channels).
    ctx3 = FakeCtx()
    cfg3 = {"section_jev": {"backend": "jev", "api_key": ""},
            "section_bridge": {"enabled_games": ["ygo_engine"]},
            "section_ygo": {},
            "section_notify": {"notify_enabled": True, "notify_min_interval": 0.0,
                               "notify_screenshot": True}}
    plugin3 = KiraGameAgentPlugin(ctx3, cfg3)
    await plugin3.initialize()
    fake_eng = SimpleNamespace(
        game="ygo_engine", sid="qq:gm:1", cached_snapshot={"game": {"my_lp": 8000, "op_lp": 8000, "turn": 1}},
        stage=lambda: "dueling", goal="", recent_decisions=[],
        adapter=SimpleNamespace(get_cached_state=lambda max_age=1.5: {"game": {"my_lp": 8000, "op_lp": 8000}}),
    )
    plugin3.engines["qq:gm:1::ygo_engine"] = fake_eng
    plugin3.sessions.bind("qq:gm:1", "qq:gm:1::ygo_engine")
    plugin3._on_engine_event("qq:gm:1::ygo_engine", "need_input",
                             {"options": 3, "reason": "我方回合", "fingerprint": "fp-e2e", "game": "ygo_engine"})
    await asyncio.sleep(0.8)
    plugin3.engines.clear()   # fake engine has no stop(); just drop it before terminate
    await plugin3.terminate()
    wake_texts = [e[1].elements[0].text for e in ctx3.notices if e[1].elements and hasattr(e[1].elements[0], "text")]
    check("e2e: wake notice sent to LLM", any("轮到你决策" in t or "需要你的操作" in t for t in wake_texts), wake_texts)
    check("e2e: chat broadcast sent to user", len(ctx3.sent) == 1, ctx3.sent)
    if ctx3.sent:
        elems = ctx3.sent[0][1].elements
        check("e2e: chat broadcast is a bare image", len(elems) == 1
              and type(elems[0]).__name__ == "Image", elems)

    # Empty YGO snapshot must be an error, not an empty board
    fake_eng = SimpleNamespace(game="ygo_engine", sid="qq:gm:9", cached_snapshot={},
                               adapter=SimpleNamespace(get_cached_state=lambda max_age=1.0: {}))
    plugin.engines["qq:gm:9::ygo_engine"] = fake_eng
    bad = await plugin.api_live_ygo()
    plugin.engines.pop("qq:gm:9::ygo_engine", None)
    check("live ygo empty snapshot -> error", bad.get("ok") is False, str(bad))

    # Multi-select live act submits one comma-joined index list
    class FakeYgoAdapter:
        def __init__(self, snap):
            self.snap = snap
            self.calls = []
        def get_state(self):
            return self.snap
        def submit(self, payload):
            self.calls.append(payload)
            return {"ok": True}
    snap_multi = {"stage": "dueling", "room": {}, "game": {
        "legal_actions": [{"action": "select_card", "card": "A"},
                          {"action": "select_card", "card": "B"},
                          {"action": "select_card", "card": "C"}],
        "multi_select": {"min": 2, "max": 2},
    }}
    ad = FakeYgoAdapter(snap_multi)
    fe2 = SimpleNamespace(game="ygo_engine", sid="qq:gm:8", cached_snapshot=snap_multi, adapter=ad, wake=lambda: None)
    plugin.engines["qq:gm:8::ygo_engine"] = fe2
    multi_res = await plugin.api_live_ygo_act({"options": ["0", "2"]})
    plugin.engines.pop("qq:gm:8::ygo_engine", None)
    check("live ygo multi act ok", multi_res.get("ok") is True, str(multi_res))
    check("live ygo multi submits comma list",
          ad.calls and ad.calls[0].get("option") == "0,2", str(ad.calls))

    # Numeric option 0 (JSON number, falsy in Python) must not be treated as missing
    snap_single = {"stage": "dueling", "room": {}, "game": {
        "legal_actions": [{"action": "summon", "card": "X"}],
    }}
    ad2 = FakeYgoAdapter(snap_single)
    fe3 = SimpleNamespace(game="ygo_engine", sid="qq:gm:7", cached_snapshot=snap_single, adapter=ad2, wake=lambda: None)
    plugin.engines["qq:gm:7::ygo_engine"] = fe3
    zero_res = await plugin.api_live_ygo_act({"option": 0})
    plugin.engines.pop("qq:gm:7::ygo_engine", None)
    check("live ygo numeric option 0 accepted", zero_res.get("ok") is True, str(zero_res))
    check("live ygo single act carries option 0",
          ad2.calls and ad2.calls[0].get("option") == "0", str(ad2.calls))

async def main():
    # renderer unit checks (no bridge)
    print("== renderer units ==")
    check("cjk font available", shots.has_cjk_font())
    png = shots.render_ygo_board({"stage": "idle", "room": {"name": "x"}, "game": {}})
    check("empty snapshot renders", png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 2000)
    png2 = shots.render_ygo_board(None)
    check("none snapshot renders", png2[:8] == b"\x89PNG\r\n\x1a\n")
    # Zone-tagged face-down cards must be split by zone, not by (hidden) type.
    flat = [{"name": "里侧卡", "hidden": True, "position": "face-down-def", "zone": "monster"},
            {"name": "里侧卡", "hidden": True, "position": "face-down-def", "zone": "spell"}]
    check("renderer splits face-down by zone",
          len(shots._split_field(flat, "monster")) == 1 and len(shots._split_field(flat, "spell")) == 1)
    snap_z = {"stage": "dueling", "room": {"name": "r"},
              "game": {"has_duel": True, "my_lp": 8000, "op_lp": 8000, "turn": 1, "phase": "main1",
                       "is_my_turn": True, "hand": [],
                       "field_my_monster": [], "field_my_spell": [],
                       "field_op_monster": [{"name": "里侧卡", "hidden": True, "zone": "monster",
                                             "position": "face-down-def"}],
                       "field_op_spell": [{"name": "里侧卡", "hidden": True, "zone": "spell",
                                           "position": "face-down-def"}],
                       "legal_actions": []}}
    png3 = shots.render_ygo_board(snap_z)
    check("zone-tagged board renders", png3[:8] == b"\x89PNG\r\n\x1a\n" and len(png3) > 3000, len(png3))
    await test_notify_image()
    await test_ygo_live()
    await test_mgba_live()
    print(f"\n== {PASS} passed, {FAIL} failed ==")
    return 1 if FAIL else 0

if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
