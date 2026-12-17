"""Manual-mode wake logic tests (no busy gate needed).

Covers:
  - fingerprint filtering (Pokemon / YGO): only decision-relevant changes
  - stability window: dialog typing / animation frames do not wake
  - note_seen: a state the LLM saw in a tool result is not re-woken
  - 30s same-state repeat and manual_prompt_interval throttling
  - game_command / game_chain return the settled state summary + note_seen
  - YGO need_input notice includes compact legal options
  - diag exposes wake/fingerprint status

Run: python3 tests/input_wake_test.py
"""
from __future__ import annotations
import _bootstrap  # noqa: E402,F401

import asyncio
import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import kira_stubs  # noqa: E402
kira_stubs.install()

import jev_game_plugin.engine as engine_mod  # noqa: E402
from jev_game_plugin.engine import DecisionEngine  # noqa: E402
from jev_game_plugin.jev.gate import DecisionGate  # noqa: E402
from jev_game_plugin.main import KiraGameAgentPlugin  # noqa: E402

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

class FakeTime:
    def __init__(self, t=1000.0):
        self.t = float(t)
    def monotonic(self):
        return self.t
    def time(self):
        return 1_700_000_000.0 + self.t
    def advance(self, dt):
        self.t += dt

class FakeAdapter:
    name = "fake"

    def __init__(self, snaps=None):
        self.snaps = list(snaps or [])
        self.i = 0
        self.acted = []
        self.last_error = ""
        self.calls = 0

    def start(self):
        return True
    def stop(self):
        pass
    def health(self):
        return True
    def get_state(self):
        self.calls += 1
        if not self.snaps:
            return {}
        s = self.snaps[min(self.i, len(self.snaps) - 1)]
        self.i += 1
        return copy.deepcopy(s)
    def act(self, steps):
        self.acted.extend(steps)
        return True

def pokemon_snapshot(**over):
    snap = {
        "stage": "overworld",
        "player": {
            "cell": [5, 4], "facing": "down", "money": 300, "badges": 0,
            "party_count": 1,
            "party": [
                {"species": "TORCHIC", "level": 5, "hp": 20, "max_hp": 20, "status": 0},
            ],
            "bag": [{"name": "POTION", "qty": 1}],
        },
        "world": {"map_id": 9, "map": "Littleroot Town",
                  "walkable": {"up": True, "down": True, "left": True, "right": True}},
        "dialog": "", "dialog_active": False,
        "battle_active": False, "battle": {"active": False},
        "menu": None,
    }
    for k, v in over.items():
        snap[k] = v
    return snap

def battle_snapshot(**over):
    snap = pokemon_snapshot(
        stage="battle", battle_active=True,
        battle={
            "active": True, "is_trainer": False, "move_cursor": 0,
            "player": {"species": "TORCHIC", "hp": 20, "max_hp": 20, "status": 0},
            "enemy": {"species": "ZIGZAGOON", "hp": 13, "max_hp": 13, "status": 0},
        },
    )
    snap.update(over)
    return snap

def ygo_snapshot(**game_over):
    g = {
        "turn": 1, "phase": "main1", "is_my_turn": True,
        "my_lp": 8000, "op_lp": 8000, "has_duel": True, "is_duel_active": True,
        "hand": [{"name": "Dark Magician"}],
        "field_my": [], "field_op": [],
        "options": [
            {"action": "summon", "card": "Dark Magician", "desc": "通常召唤"},
            {"action": "switch", "phase": "battle", "desc": "进入战斗阶段"},
            {"action": "switch", "phase": "end", "desc": "结束回合"},
        ],
    }
    g.update(game_over)
    return {"game": g}

def test_fingerprints():
    print("== input fingerprints ==")
    eng = DecisionEngine(FakeAdapter(), None, DecisionGate(),
                         auto_decision=False, game="mgba_http")
    base = pokemon_snapshot()
    fp = eng._input_fingerprint(base)
    check("pokemon fingerprint non-empty", bool(fp), fp)

    s = copy.deepcopy(base)
    s["player"]["money"] = 9999
    s["player"]["badges"] = 3
    s["player"]["party"][0]["level"] = 9
    s["player"]["bag"] = [{"name": "POTION", "qty": 9}]
    check("money/badges/level/bag ignored", eng._input_fingerprint(s) == fp)

    s = copy.deepcopy(base); s["dialog"] = "博士：欢迎来到宝可梦世界！"; s["dialog_active"] = True
    check("dialog text change detected", eng._input_fingerprint(s) != fp)
    s2 = copy.deepcopy(s); s2["dialog"] = "博士：欢迎来到宝可梦世界！ "
    check("dialog text whitespace change detected", eng._input_fingerprint(s2) != eng._input_fingerprint(s))

    s = copy.deepcopy(base); s["player"]["cell"] = [5, 5]
    check("cell change detected", eng._input_fingerprint(s) != fp)
    s = copy.deepcopy(base); s["player"]["facing"] = "left"
    check("facing change detected", eng._input_fingerprint(s) != fp)
    s = copy.deepcopy(base); s["player"]["hp_percent"] = 55
    check("player hp_percent change detected", eng._input_fingerprint(s) != fp)
    s = copy.deepcopy(base); s["world"]["map_id"] = 16
    check("map change detected", eng._input_fingerprint(s) != fp)
    s = copy.deepcopy(base); s["player"]["party_count"] = 2
    check("party_count change detected", eng._input_fingerprint(s) != fp)
    s = copy.deepcopy(base); s["player"]["party"][0]["hp"] = 11
    check("lead HP change detected", eng._input_fingerprint(s) != fp)
    s = copy.deepcopy(base); s["player"]["party"][0]["species"] = "TREECKO"
    check("lead species change detected", eng._input_fingerprint(s) != fp)
    s = copy.deepcopy(base); s["menu"] = {"cursor": 1, "max": 5}
    check("menu change detected", eng._input_fingerprint(s) != fp)

    fb = eng._input_fingerprint(battle_snapshot())
    s = battle_snapshot(); s["battle"]["enemy"]["hp"] = 4
    check("battle enemy HP change detected", eng._input_fingerprint(s) != fb)
    s = battle_snapshot(); s["battle"]["player"]["hp"] = 12
    check("battle player HP change detected", eng._input_fingerprint(s) != fb)
    s = battle_snapshot(); s["battle"]["move_cursor"] = 2
    check("battle move_cursor change detected", eng._input_fingerprint(s) != fb)
    s = battle_snapshot(); s["battle"]["is_trainer"] = True
    check("battle is_trainer change detected", eng._input_fingerprint(s) != fb)
    s = battle_snapshot(); s["battle"]["enemy"]["status"] = 3
    check("battle status change detected", eng._input_fingerprint(s) != fb)

    ygo = DecisionEngine(FakeAdapter(), None, DecisionGate(),
                         auto_decision=False, game="ygo_engine")
    y0 = ygo_snapshot()
    fy = ygo._input_fingerprint(y0)
    check("ygo fingerprint non-empty", bool(fy), fy)
    s = ygo_snapshot(my_lp=5000, op_lp=1200)
    check("ygo LP-only change ignored", ygo._input_fingerprint(s) == fy)
    s = ygo_snapshot()
    s["game"]["options"] = s["game"]["options"] + [{"action": "set", "card": "Mirror Force"}]
    check("ygo option set change detected", ygo._input_fingerprint(s) != fy)
    s = ygo_snapshot()
    s["game"]["options"][0]["desc"] = "通常召唤（不同描述）"
    check("ygo option semantic desc change detected", ygo._input_fingerprint(s) != fy)
    s = ygo_snapshot()
    s["game"]["options"] = [s["game"]["options"][1], s["game"]["options"][0], s["game"]["options"][2]]
    check("ygo option reorder (same semantics) ignored", ygo._input_fingerprint(s) == fy)
    s = ygo_snapshot(response_window=True)
    check("ygo response_window change detected", ygo._input_fingerprint(s) != fy)

    # malformed snapshots must never raise (adapters can return odd shapes)
    for i, bad in enumerate((None, {}, {"battle": "oops"}, {"player": "x", "world": 3},
                             {"battle": {"active": True, "player": "x", "enemy": 5}},
                             {"player": {"party": "notalist", "party_count": None}},
                             {"menu": "str"}, {"game": {"options": ["x", 1, None]}},
                             {"game": "oops"})):
        ok = True
        try:
            eng._input_fingerprint(bad)
            eng.note_seen(bad)
            eng._maybe_request_input(bad)
            ygo._input_fingerprint(bad)
            ygo.note_seen(bad)
            ygo._maybe_request_input(bad)
        except Exception as e:  # noqa: BLE001
            ok = False
            print("    malformed:", i, repr(bad), e)
        check(f"malformed snapshot tolerated #{i}", ok)


def test_wake_state_machine():
    print("== wake state machine (fake clock) ==")
    real_time = engine_mod.time
    ft = FakeTime()
    engine_mod.time = ft
    try:
        events = []
        eng = DecisionEngine(FakeAdapter(), None, DecisionGate(),
                             auto_decision=False, game="mgba_http",
                             manual_prompt_interval=3.0,
                             on_event=lambda k, p: events.append((k, p)))
        s0 = pokemon_snapshot()

        # t=0: first sample -> just starts the stability window
        eng._maybe_request_input(s0)
        check("first sample not yet notified", events == [])
        ft.advance(0.3)
        eng._maybe_request_input(s0)
        check("not stable before 0.5s", events == [])
        ft.advance(0.3)
        eng._maybe_request_input(s0)
        check("stable -> changed wake emitted", len(events) == 1
              and events[0][0] == "need_input"
              and events[0][1].get("wake_reason") == "changed", events)
        fp0 = eng._last_input_fingerprint

        # money change -> same fingerprint -> no wake
        ft.advance(5.0)
        s_money = copy.deepcopy(s0); s_money["player"]["money"] = 12345
        eng._maybe_request_input(s_money)
        eng._maybe_request_input(s_money)
        check("money change does not wake", len(events) == 1)

        # dialog typing: fingerprint changes every poll -> never stable -> no wake
        ft.advance(1.0)
        for text in ("博", "博士", "博士：", "博士：欢", "博士：欢迎"):
            s_t = copy.deepcopy(s0); s_t["dialog_active"] = True; s_t["dialog"] = text
            eng._maybe_request_input(s_t)
            ft.advance(0.2)
        check("typing text does not wake mid-typing", len(events) == 1)
        s_done = copy.deepcopy(s0); s_done["dialog_active"] = True; s_done["dialog"] = "博士：欢迎"
        eng._maybe_request_input(s_done)
        ft.advance(0.2)
        eng._maybe_request_input(s_done)
        check("still not stable at 0.4s", len(events) == 1)
        ft.advance(0.2)
        eng._maybe_request_input(s_done)
        check("stable dialog wakes once", len(events) == 2 and events[-1][1].get("wake_reason") == "changed", events)

        # throttled by manual_prompt_interval (3s)
        s_next = copy.deepcopy(s_done); s_next["dialog"] = "博士：欢迎！"
        eng._maybe_request_input(s_next)
        ft.advance(0.6)
        eng._maybe_request_input(s_next)
        check("new state within 3s is throttled", len(events) == 2)
        ft.advance(3.0)
        eng._maybe_request_input(s_next)
        check("new state after interval wakes", len(events) == 3, events)

        # 30s same-state repeat
        t_last = ft.t
        ft.advance(20.0)
        eng._maybe_request_input(s_next)
        check("same state before 30s stays quiet", len(events) == 3)
        ft.advance(11.0)
        eng._maybe_request_input(s_next)
        check("same state after 30s repeats", len(events) == 4
              and events[-1][1].get("wake_reason") == "repeat30s", events)

        # note_seen: the LLM just looked at the state -> no immediate repeat;
        # 30s timer restarts from seen.
        eng.note_seen(s_next)
        check("note_seen updates fingerprint", eng._last_input_fingerprint == eng._input_fingerprint(s_next))
        ft.advance(20.0)
        eng._maybe_request_input(s_next)
        check("seen state not repeated before 30s", len(events) == 4)
        ft.advance(11.0)
        eng._maybe_request_input(s_next)
        check("seen state repeats after 30s", len(events) == 5)

        # after seen, a genuinely new state wakes (after 3s interval)
        s_battle = battle_snapshot()
        ft.advance(5.0)
        eng._maybe_request_input(s_battle)
        ft.advance(0.3); eng._maybe_request_input(s_battle)
        ft.advance(0.3); eng._maybe_request_input(s_battle)
        check("new state after seen wakes", len(events) == 6, events)

        # YGO: changed wakes (0.8s floor), same state repeats at 30s,
        # empty options never wake, LP-only change never wakes.
        yevents = []
        yeng = DecisionEngine(FakeAdapter(), None, DecisionGate(),
                              auto_decision=False, game="ygo_engine",
                              on_event=lambda k, p: yevents.append((k, p)) if k == "need_input" else None)
        yeng.set_stage("dueling")
        ft2 = FakeTime(2000.0)
        engine_mod.time = ft2
        y0 = ygo_snapshot()
        yeng._maybe_request_input(y0)
        check("ygo first state wakes immediately", len(yevents) == 1)
        ft2.advance(0.3)
        yeng._maybe_request_input(ygo_snapshot(my_lp=7000))
        check("ygo LP-only change silent", len(yevents) == 1)
        y1 = ygo_snapshot()
        y1["game"]["options"] = y1["game"]["options"] + [{"action": "set", "card": "Mirror Force"}]
        yeng._maybe_request_input(y1)
        check("ygo 0.8s floor holds", len(yevents) == 1)
        ft2.advance(0.6)
        yeng._maybe_request_input(y1)
        check("ygo changed state wakes after floor", len(yevents) == 2)
        ft2.advance(10.0)
        yeng._maybe_request_input(y1)
        check("ygo same state quiet", len(yevents) == 2)
        ft2.advance(21.0)
        yeng._maybe_request_input(y1)
        check("ygo same state repeats at 30s", len(yevents) == 3)
        ft2.advance(2.0)
        yeng._maybe_request_input(ygo_snapshot(is_my_turn=False, options=[]))
        check("ygo empty options never wake", len(yevents) == 3)
        # RPS / first-hand decisions happen before the duel is active
        # (is_duel_active == False, stage == readying) -> must still wake.
        yeng.set_stage("readying")
        rps = {"game": {
            "is_duel_active": False, "has_duel": False,
            "decision": {"kind": "rps", "min": 1, "max": 1},
            "options": [{"action": "select_option", "desc": "石头", "value": 1},
                        {"action": "select_option", "desc": "布", "value": 2}],
        }}
        yeng._maybe_request_input(rps)
        check("ygo pre-duel RPS decision wakes", len(yevents) == 4, yevents)
    finally:
        engine_mod.time = real_time


class FakeCtx:
    def __init__(self):
        self.config = {}
        self.plugin_mgr = None
        self.notices = []

    async def publish_notice(self, sid, chain, is_mentioned=True):
        self.notices.append((sid, chain, is_mentioned))


async def test_tools_and_notice():
    print("== tool results / settle / YGO option notice ==")
    cfg = {
        "section_jev": {"backend": "jev", "api_key": "", "decision_hz": 5.0},
        "section_bridge": {"enabled_games": ["mgba_http"], "tool_granularity": "merged"},
        "section_ygo": {}, "section_notify": {"notify_enabled": False},
    }
    plugin = KiraGameAgentPlugin(FakeCtx(), cfg)
    await plugin.initialize()
    sid = "qq:gm:77"
    eid = f"{sid}::mgba_http"
    s0 = pokemon_snapshot()
    s_typing = pokemon_snapshot(dialog="博士：欢", dialog_active=True)
    s_stable = pokemon_snapshot(dialog="博士：欢迎来到宝可梦世界！", dialog_active=True)
    # get_state sequence after act: typing frames, then the settled state.
    adapter = FakeAdapter([s_typing, s_typing, s_stable, s_stable, s_stable, s_stable, s_stable])
    eng = DecisionEngine(adapter, None, DecisionGate(), auto_decision=False,
                         game="mgba_http", sid=sid, manual_prompt_interval=3.0)
    plugin.engines[eid] = eng
    plugin.sessions.bind(sid, eid)
    event = SimpleNamespace(sid=sid)

    out = await plugin.game_command(event, action="confirm", frames=0)
    check("game_command reports frames + state", "已执行 confirm（8 帧）" in out and "当前状态" in out, out[:200])
    check("game_command state has settled dialog text",
          "博士：欢迎来到宝可梦世界！" in out, out[:240])
    check("game_command marks state seen",
          eng._last_input_fingerprint == eng._input_fingerprint(s_stable),
          eng._last_input_fingerprint)
    check("game_command used adapter act", adapter.acted and adapter.acted[0]["frames"] == 8, adapter.acted)
    check("state summary after command is compact",
          "游戏=" in out and "阶段=" in out, out[:200])

    # direction key gets a 16-frame default hold
    adapter2 = FakeAdapter([s_stable] * 8)
    eng.adapter = adapter2
    out = await plugin.game_command(event, action="move_left")
    check("direction default frames = 16", adapter2.acted and adapter2.acted[0]["frames"] == 16, adapter2.acted)

    # game_chain returns final state summary and settles between steps
    adapter3 = FakeAdapter([s0, s_stable, s_stable, s_stable, s_stable, s_stable,
                            s_stable, s_stable, s_stable, s_stable, s_stable, s_stable])
    eng.adapter = adapter3
    out = await plugin.game_chain(event, actions="confirm,confirm")
    check("game_chain reports completion + state",
          "预输入链全部执行完成（2 步" in out and "当前状态" in out, out[:240])
    check("game_chain executed both steps with default frames",
          [s["frames"] for s in adapter3.acted] == [8, 8], adapter3.acted)

    # game_direct(kind=command) delegates and also returns state
    adapter4 = FakeAdapter([s_stable] * 8)
    eng.adapter = adapter4
    out = await plugin.game_direct(event, kind="command", action="confirm")
    check("game_direct command returns state", "当前状态" in out and "已执行 confirm" in out, out[:200])

    # diag exposes input status
    diag = await plugin.game_inspect(event, scope="diag")
    check("diag shows wake/fingerprint status", "输入提醒:" in diag and "指纹=" in diag, diag[:400])

    # YGO need_input notice carries compact legal options
    yid = f"{sid}::ygo_engine"
    yeng = DecisionEngine(FakeAdapter(), None, DecisionGate(), auto_decision=False,
                          game="ygo_engine", sid=sid)
    ysnap = ygo_snapshot()
    yeng.cached_snapshot = ysnap
    plugin.engines[yid] = yeng
    plugin.sessions.bind(sid, yid)
    text = plugin._event_text("need_input", {
        "options": 3, "reason": "我方回合", "fingerprint": "fpx",
        "game": "ygo_engine", "wake_reason": "changed",
    }, yid)
    check("ygo notice lists compact options",
          "#0" in text and "通常召唤" in text and "进入战斗阶段" in text, text[:400])
    check("ygo notice tells the bot it can chain in the same turn",
          "连续 op=act" in text and "op=chain" in text, text[-240:])

    # malformed snapshots must not crash the compact summary / YGO summary
    for i, bad in enumerate((None, {}, {"player": "x", "battle": {"active": True, "player": 3}},
                             {"player": {"cell": {"x": 1}}, "world": "bad", "dialog": 123},
                             {"menu": "str", "game": "oops"})):
        ok = True
        try:
            plugin._compact_summary(eng, bad or {})
            plugin._compact_summary(yeng, bad or {})
        except Exception as e:  # noqa: BLE001
            ok = False
            print("    compact malformed:", i, repr(bad), e)
        check(f"compact summary tolerates malformed #{i}", ok)

    await plugin.terminate()


async def test_state_scope():
    print("== state summary scope / origin-only / extra injection list ==")
    cfg = {
        "section_jev": {"backend": "jev", "api_key": "", "decision_hz": 5.0},
        "section_bridge": {"enabled_games": ["mgba_http"], "tool_granularity": "merged"},
        "section_ygo": {},
        "section_notify": {"notify_enabled": True, "notify_screenshot": True,
                           "notify_min_interval": 0.0, "notify_sids": ["qq:gm:extra"]},
    }
    plugin = KiraGameAgentPlugin(FakeCtx(), cfg)
    await plugin.initialize()
    sid = "qq:gm:origin"
    eid = f"{sid}::mgba_http"
    snap = pokemon_snapshot()
    eng = DecisionEngine(FakeAdapter([snap] * 10), None, DecisionGate(),
                         auto_decision=False, game="mgba_http", sid=sid)
    eng.set_stage("overworld")
    eng.cached_snapshot = snap
    plugin.engines[eid] = eng
    plugin.sessions.bind(sid, eid)

    check("origin_only default on", plugin.notify_cfg["origin_only"] is True)
    check("summary audience = origin + extra",
          plugin._summary_sessions(eid) == [sid, "qq:gm:extra"], plugin._summary_sessions(eid))

    calls = []

    class FakeNotify:
        def enqueue(self, eid, kind, text, bound, dedupe_key="", image=None, channel="wake"):
            calls.append({"eid": eid, "kind": kind, "text": text,
                          "bound": list(bound), "channel": channel})

    real_notify = plugin.notify
    plugin.notify = FakeNotify()
    plugin._on_engine_event(eid, "need_input", {
        "options": 1, "reason": "轮到你操作", "fingerprint": "fp1", "game": "mgba_http"})
    check("wake notice only to origin session",
          bool(calls) and calls[0]["bound"] == [sid], calls)
    check("ride-along screenshot only to origin session",
          any(c["channel"] == "chat" and c["bound"] == [sid] for c in calls), calls)
    check("extra list never gets wake/ride-along",
          all("qq:gm:extra" not in c["bound"] for c in calls), calls)
    plugin.notify = real_notify

    # hitchhike: playing session sees its own game without owner label
    req = SimpleNamespace(system_prompt=[], user_prompt=[], tool_set=None)
    await plugin.hitchhike(SimpleNamespace(sid=sid), req, None)
    check("origin session gets summary",
          len(req.user_prompt) == 1 and "[游戏 Agent]" in req.user_prompt[0].content,
          req.user_prompt)
    check("summary not placed in system prompt (cache-safe)",
          len(req.system_prompt) == 0, req.system_prompt)
    check("origin summary not labeled as other session",
          "正在玩的游戏" not in (req.user_prompt[0].content if req.user_prompt else ""),
          req.user_prompt)

    # extra session gets summary labeled with the playing session
    req2 = SimpleNamespace(system_prompt=[], user_prompt=[], tool_set=None)
    await plugin.hitchhike(SimpleNamespace(sid="qq:gm:extra"), req2, None)
    txt2 = req2.user_prompt[0].content if req2.user_prompt else ""
    check("extra session gets summary", len(req2.user_prompt) == 1, req2.user_prompt)
    check("extra summary names the playing session",
          sid in txt2 and "正在玩的游戏" in txt2, txt2[:240])
    check("extra summary has no action hints", "op=act option=编号" not in txt2, txt2[:240])

    # unrelated session gets nothing while origin_only is on
    req3 = SimpleNamespace(system_prompt=[], user_prompt=[], tool_set=None)
    await plugin.hitchhike(SimpleNamespace(sid="qq:gm:other"), req3, None)
    check("unrelated session gets no summary", len(req3.user_prompt) == 0, req3.user_prompt)

    # game ended -> state machine disappears everywhere
    eng.set_stage("ended")
    check("ended engine is inactive", plugin._engine_active(eng) is False)
    req4 = SimpleNamespace(system_prompt=[], user_prompt=[], tool_set=None)
    await plugin.hitchhike(SimpleNamespace(sid=sid), req4, None)
    check("ended game injects no summary in origin", len(req4.user_prompt) == 0)
    req5 = SimpleNamespace(system_prompt=[], user_prompt=[], tool_set=None)
    await plugin.hitchhike(SimpleNamespace(sid="qq:gm:extra"), req5, None)
    check("ended game injects no summary in extra session", len(req5.user_prompt) == 0)

    # origin_only off -> known sessions also get the labeled summary
    eng.set_stage("overworld")
    plugin.notify_cfg["origin_only"] = False
    await plugin.track_session(SimpleNamespace(sid="qq:gm:known", is_notice=False))
    req6 = SimpleNamespace(system_prompt=[], user_prompt=[], tool_set=None)
    await plugin.hitchhike(SimpleNamespace(sid="qq:gm:known"), req6, None)
    txt6 = req6.user_prompt[0].content if req6.user_prompt else ""
    check("origin_only off injects summary to known session",
          len(req6.user_prompt) == 1 and sid in txt6 and "正在玩的游戏" in txt6, txt6[:240])

    # even with origin_only off, wake / ride-along stay in the playing session
    calls.clear()
    plugin.notify = FakeNotify()
    plugin._on_engine_event(eid, "need_input", {
        "options": 1, "reason": "轮到你操作", "fingerprint": "fp2", "game": "mgba_http"})
    check("wake still origin-only when origin_only off",
          bool(calls) and all(c["bound"] == [sid] for c in calls), calls)
    plugin.notify = real_notify

    # notice events do not pollute the known-session list
    await plugin.track_session(SimpleNamespace(sid="qq:gm:notice", is_notice=True))
    check("notice events not tracked as sessions",
          "qq:gm:notice" not in plugin._known_sids, plugin._known_sids)

    await plugin.terminate()


def main():
    test_fingerprints()
    test_wake_state_machine()
    asyncio.run(test_tools_and_notice())
    asyncio.run(test_state_scope())
    print(f"\n== {PASS} passed, {FAIL} failed ==")
    return 1 if FAIL else 0

if __name__ == "__main__":
    raise SystemExit(main())
