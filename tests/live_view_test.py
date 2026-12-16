"""Live view + screenshot tests (plugin APIs + tool screenshot attach)."""
from __future__ import annotations
import asyncio
import base64
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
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
from jev_game_plugin.bridge.adapters.mgba_socket import MgbaSocketAdapter  # noqa: E402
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
        await tools["game_ygo"].execute(event, op="ready")
        out = await tools["game_ygo"].execute(event, op="start")
        await asyncio.sleep(0.2)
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
        # live action
        res2 = await plugin.api_live_ygo()
        acts = res2.get("actions") or []
        if acts:
            opt = acts[0]["option"]
            act_res = await plugin.api_live_ygo_act({"option": str(opt)})
            check("live ygo act accepted", act_res.get("ok") is True, str(act_res)[:160])
        else:
            check("live ygo act (no actions yet, skipped)", True)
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
        check("rom present", False, rom)
        return
    ctx = FakeCtx()
    cfg = {
        "section_jev": {"backend": "jev", "api_key": "", "decision_hz": 1.0},
        "section_bridge": {"enabled_games": ["mgba_http"], "tool_granularity": "merged", "live_view": True,
                           "rom": rom, "mgba_port": 19921},
        "section_ygo": {}, "section_notify": {"notify_enabled": False},
    }
    plugin = KiraGameAgentPlugin(ctx, cfg)
    await plugin.initialize()
    event = SimpleNamespace(sid="qq:gm:2")
    eng = plugin._get_or_create_engine(event.sid, "mgba_http")
    check("engine created", eng is not None)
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
    await asyncio.sleep(0.2)
    res2 = await plugin.api_live_gba(2)
    check("frame advanced after key", (res2.get("frame") or 0) > (f1 or 0), f"{f1} -> {res2.get('frame')}")
    sh = await plugin.api_live_gba_shot({})
    check("live gba shot saved", sh.get("ok") is True and os.path.exists(sh.get("path", "")), str(sh)[:160])
    # tool screenshot attach (game_inspect scope=state screenshot=true)
    out = await plugin.game_inspect(event, scope="state", screenshot=True)
    check("game_inspect screenshot note", "截图" in out, out[-160:])
    check("gba image sent", len(ctx.sent) >= 1, ctx.sent)
    await asyncio.to_thread(eng.adapter.stop)

async def test_notify_image():
    print("== notify image support ==")
    from jev_game_plugin.notify import NotifyRouter, _accepts_image
    from jev_game_plugin.main import KiraGameAgentPlugin
    check("_send_notice accepts image kwarg", _accepts_image(KiraGameAgentPlugin._send_notice))
    sent = []

    async def send(sid, text, image=None):
        sent.append((sid, text, image))

    calls = {"n": 0}

    def factory():
        calls["n"] += 1
        return "/tmp/fake.png"

    r = NotifyRouter(send, min_interval=0.5, default_session=True)
    r.start()
    r.enqueue("e1", "need_input", "T1", ["qq:gm:1"], dedupe_key="fp1", image=factory)
    await asyncio.sleep(0.15)
    # rate-limited duplicate (same dedupe key) must NOT invoke the image factory
    r.enqueue("e1", "need_input", "T2", ["qq:gm:1"], dedupe_key="fp1", image=factory)
    await asyncio.sleep(0.1)
    await r.stop()
    check("notify sent with image", len(sent) == 1 and sent[0][2] == "/tmp/fake.png", sent)
    check("image factory called once (lazy)", calls["n"] == 1, calls)
    check("stats count images", r.images == 1 and r.stats().get("images") == 1, r.stats())

    # _send_notice attaches an Image element
    ctx = FakeCtx()
    cfg = {"section_jev": {"backend": "jev", "api_key": ""}, "section_bridge": {"enabled_games": []},
           "section_ygo": {}, "section_notify": {"notify_enabled": False}}
    plugin = KiraGameAgentPlugin(ctx, cfg)
    await plugin._send_notice("qq:gm:1", "hi", image="/tmp/fake.png")
    check("notice contains image element", len(ctx.notices) == 1 and any(
        type(e).__name__ == "Image" for e in ctx.notices[0][1].elements), ctx.notices)

async def main():
    # renderer unit checks (no bridge)
    print("== renderer units ==")
    check("cjk font available", shots.has_cjk_font())
    png = shots.render_ygo_board({"stage": "idle", "room": {"name": "x"}, "game": {}})
    check("empty snapshot renders", png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 2000)
    png2 = shots.render_ygo_board(None)
    check("none snapshot renders", png2[:8] == b"\x89PNG\r\n\x1a\n")
    await test_notify_image()
    await test_ygo_live()
    await test_mgba_live()
    print(f"\n== {PASS} passed, {FAIL} failed ==")
    return 1 if FAIL else 0

if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
