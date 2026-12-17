"""Real KiraAI runtime E2E: user message / notice -> real chat-plugin
buffer+debounce -> batch -> real workflow -> scripted LLM -> real plugin
tools -> mock YGO bridge -> tool results -> final reply.

Requires a KiraAI v3.5.1 checkout:
    KIRAAI_ROOT=/path/to/KiraAI python3 tests/kira_e2e_test.py

Checks:
  - plugin loads via real PluginManager (root layout, real tools/hooks)
  - real DefaultChatPlugin buffers + debounces + merges notice & user message
  - scripted LLM receives [游戏 Agent] context + game_ygo_duel tool schema
  - tool_call -> plugin -> bridge -> tool result -> next LLM step
  - final reply delivered to the chat adapter (real MessageDeliveryService)
  - seen marker: after tool results the loop does not wake the LLM again
  - external state change -> need_input -> new batch -> LLM turn
  - a notice published while a turn is running is queued (not lost) and
    delivered as the next batch after the session lock is released
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
KIRAAI_ROOT = os.environ.get("KIRAAI_ROOT", "")
if not KIRAAI_ROOT or not Path(KIRAAI_ROOT, "core", "plugin", "manager.py").exists():
    print("SKIP: set KIRAAI_ROOT to a KiraAI source checkout")
    sys.exit(0)

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, KIRAAI_ROOT)
os.chdir(KIRAAI_ROOT)

import mock_ygo_bridge as mock  # noqa: E402

from core.adapter.adapter_info import AdapterInfo  # noqa: E402
from core.adapter.capabilities import IMCapability  # noqa: E402
from core.agent.config import ToolExecutionConfig  # noqa: E402
from core.agent.func_tool_manager import FuncToolManager  # noqa: E402
from core.agent.main_agent_runs import MainAgentRuns  # noqa: E402
from core.chat.im_message_route import IMMessageRoute  # noqa: E402
from core.chat.message_elements import Text  # noqa: E402
from core.chat.message_router import MessageRouter  # noqa: E402
from core.chat.message_utils import (  # noqa: E402
    KiraIMMessage,
    KiraIMSentResult,
    KiraMessageBatchEvent,
    KiraMessageEvent,
    MessageChain,
)
from core.chat.session import Group, Session, User  # noqa: E402
from core.chat.session_buffer import SessionBufferManager  # noqa: E402
from core.event_bus import EventBus  # noqa: E402
from core.message_manager import MessageProcessor  # noqa: E402
from core.plugin.builtin_plugins.chat.main import DefaultChatPlugin  # noqa: E402
from core.plugin.handlers import EventHandler, EventType, Priority, event_handler_reg  # noqa: E402
from core.plugin.manager import PluginManager  # noqa: E402
from core.plugin.plugin_context import PluginContext  # noqa: E402
from core.provider import LLMResponse  # noqa: E402
from core.statistics.statistics import Statistics  # noqa: E402
from core.workflow.src.im.context import IMWorkflowContext  # noqa: E402
from core.workflow.src.im.message_delivery import MessageDeliveryService  # noqa: E402
from core.workflow.src.im.native_content import MessageMediaService  # noqa: E402
from core.workflow.src.im.workflow import DefaultIMWorkflow  # noqa: E402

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


class Cfg(dict):
    def get_config(self, path, default=None):
        cur = self
        for part in str(path).split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return default
        return cur

    def get(self, key, default=None):
        return super().get(key, default)


class FakeCapability:
    def __init__(self, sent):
        self.sent = sent

    async def get_message_metadata(self):
        return SimpleNamespace(supported_elements=["text", "image"])

    async def send_group_message(self, pid, chain):
        self.sent.append(("gm", pid, chain))
        return KiraIMSentResult(message_id=f"m{len(self.sent)}")

    async def send_direct_message(self, pid, chain):
        self.sent.append(("dm", pid, chain))
        return KiraIMSentResult(message_id=f"m{len(self.sent)}")


class FakeAdapter:
    def __init__(self, sent):
        self.info = AdapterInfo(enabled=True, adapter_id="fake", name="qq",
                                platform="qq", description="fake")
        self.config = {"self_id": "bot-1"}
        self.cap = FakeCapability(sent)

    def get_capability(self, _cls=None):
        return self.cap


class FakeAdapterMgr:
    def __init__(self, adapter):
        self.adapter = adapter

    def get_adapter(self, name):
        return self.adapter if name == "qq" else None


class FakeSessionManager:
    def __init__(self):
        self.updated_memory = []

    def _mk(self, sid):
        parts = str(sid).split(":", 2)
        if len(parts) == 3:
            return Session(parts[0], parts[1], parts[2], session_title="测试群",
                           internal_id="sess_test")
        return Session("qq", "gm", str(sid), session_title="测试群", internal_id="sess_test")

    async def get_session(self, sid, *, ensure_session=False, include_content=True):
        return self._mk(sid)

    async def resolve_session(self, session):
        return session if isinstance(session, Session) else self._mk(session)

    async def update_session(self, sid, **kw):
        return None

    async def update_memory(self, sid, new_messages):
        self.updated_memory.append((sid, list(new_messages)))

    async def get_effective_capabilities(self, sid, default):
        return default or {}


class FakeFormatter:
    async def format_to_text(self, chain, sid, capabilities):
        out = []
        for el in chain:
            if isinstance(el, Text):
                out.append(el.text)
        return "".join(out)


class FakeHistory:
    async def record_incoming_safely(self, message, sid, platform):
        return None

    async def link_incoming_messages(self, *a, **k):
        return None

    async def record_outgoing(self, *a, **k):
        return None

    async def finish_outgoing(self, *a, **k):
        return None


async def _fake_parse_xml(xml_data, tag_set):
    chains = []
    for m in re.finditer(r"<msg>(.*?)</msg>", xml_data or "", re.S):
        texts = re.findall(r"<text>(.*?)</text>", m.group(1), re.S)
        if texts:
            chains.append(MessageChain([Text(t) for t in texts]))
    return chains


class ScriptedModel:
    """OpenAI-compatible model stub driven by the live request messages."""

    def __init__(self):
        self.model = SimpleNamespace(provider_name="test", model_id="test", model_name="test")
        self.requests = []
        self.tool_calls_made = []
        self.mode = "state_act_reply"
        self.delay = 0.0

    async def chat(self, request):
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        msgs = request.messages
        tool_msgs = [m for m in msgs if getattr(m, "role", "") == "tool"]
        assistant_tool_msgs = [m for m in msgs if getattr(m, "role", "") == "assistant"
                               and getattr(m, "tool_calls", None)]
        if self.mode == "reply_only":
            return LLMResponse("<msg><text>好的，我看着呢</text></msg>")
        # step 1: inspect state
        if not tool_msgs:
            call = {"id": "call_state", "type": "function",
                    "function": {"name": "game_ygo_duel", "arguments": json.dumps({"op": "state"})}}
            self.tool_calls_made.append("state")
            return LLMResponse("", tool_calls=[call])
        # step 2: act on the first legal option found in the state result
        last_tool = tool_msgs[-1]
        content = last_tool.content if isinstance(last_tool.content, str) else str(last_tool.content)
        if len(assistant_tool_msgs) == 1:
            m = re.search(r"#(\d+)\s", content)
            oid = m.group(1) if m else "0"
            call = {"id": "call_act", "type": "function",
                    "function": {"name": "game_ygo_duel",
                                 "arguments": json.dumps({"op": "act", "option": oid})}}
            self.tool_calls_made.append(f"act:{oid}")
            return LLMResponse("", tool_calls=[call])
        # step 3: final reply
        return LLMResponse("<msg><text>我出牌了，轮到你了</text></msg>")


def start_bridge():
    srv = mock.ThreadingHTTPServer(("127.0.0.1", 0), mock.YgoBridgeHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, srv.server_address[1]


def make_user_event(sid, text):
    adapter_info = AdapterInfo(enabled=True, adapter_id="fake", name="qq",
                               platform="qq", description="fake")
    parts = str(sid).split(":", 2)
    msg = KiraIMMessage(
        message_id="user-1", self_id="bot-1", timestamp=int(time.time()),
        chain=MessageChain([Text(text)]),
        sender=User(user_id="10001", nickname="玩家"),
        group=Group(group_id=parts[2], group_name="测试群") if len(parts) == 3 and parts[1] == "gm" else None,
    )
    msg.is_mentioned = True
    return KiraMessageEvent(
        adapter=adapter_info, supported_elements=["text", "image"],
        message=msg, timestamp=int(time.time()),
    )


async def wait_until(pred, timeout=8.0, step=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(step)
    return pred()


async def main():
    srv, port = start_bridge()
    tmp = tempfile.mkdtemp(prefix="kira_e2e_")
    try:
        dest = Path(tmp) / "KiraAI_jev_game_plugin"
        shutil.copytree(ROOT, dest, ignore=shutil.ignore_patterns(
            ".git", "__pycache__", "*.pyc", "tests", "guides"))

        stats = Statistics()
        bus = EventBus(stats, asyncio.Queue(), db=None)
        bus_task = asyncio.create_task(bus.dispatch())

        sent = []
        adapter = FakeAdapter(sent)
        adapter_mgr = FakeAdapterMgr(adapter)
        session_mgr = FakeSessionManager()

        cfg = Cfg({
            "providers": {},
            "bot_config": {
                "agent": {"max_tool_loop": 8, "max_tool_calls_per_turn": 4},
                "bot": {"min_message_delay": 0, "max_message_delay": 0,
                        "max_message_interval": 0.25, "max_buffer_messages": 5},
                "capabilities": {},
            },
        })

        tool_mgr = FuncToolManager(ToolExecutionConfig())
        model = ScriptedModel()
        provider_mgr = SimpleNamespace(get_default_llm=lambda session=None: model)

        class FakePromptMgr:
            async def get_agent_prompt(self, chat_env):
                return []

        prompt_mgr = FakePromptMgr()
        skills_mgr = SimpleNamespace(skills_info=[], is_skill_allowed=lambda *a: False,
                                     build_skills_prompt=lambda *a: "")
        subagent_mgr = SimpleNamespace(
            presets=SimpleNamespace(build_presets_prompt=lambda sid: None))
        mcp_mgr = SimpleNamespace(get_tool_server_map=lambda: {},
                                  is_server_allowed=lambda *a: True)

        async def _noop(*a, **k):
            return None

        db = SimpleNamespace(add_telemetry_llm_usage=_noop, add_telemetry_message=_noop)
        history = FakeHistory()
        buffer_mgr = SessionBufferManager()
        delivery = MessageDeliveryService(cfg, adapter_mgr, SimpleNamespace(
            get_persona=_noop), history)
        delivery.parse_xml = _fake_parse_xml

        router = MessageRouter(session_manager=session_mgr)
        im_ctx = IMWorkflowContext(
            message_formatter=FakeFormatter(),
            message_media=MessageMediaService(),
            message_buffer=buffer_mgr,
            message_delivery=delivery,
            message_router=router,
            config=cfg,
            session_manager=session_mgr,
            prompt_manager=prompt_mgr,
            provider_mgr=provider_mgr,
            tool_manager=tool_mgr,
            skills_manager=skills_mgr,
            subagent_manager=subagent_mgr,
            mcp_manager=mcp_mgr,
            db=db,
            event_bus=bus,
            message_history=history,
            main_agent_runs=MainAgentRuns(),
        )
        workflow = DefaultIMWorkflow(im_ctx)
        router.register_route(IMMessageRoute(delivery=delivery, adapter_mgr=adapter_mgr,
                                             workflow=workflow), priority=-100)
        processor = MessageProcessor(workflow, message_router=router)
        bus.subscribe(KiraMessageEvent, router.handle_event)
        bus.subscribe(KiraMessageBatchEvent, router.handle_event)

        # real chat plugin (buffers, debounces, merges) — register its hook manually
        chat_plugin_holder = {}

        class ChatCtxProxy:
            def __getattr__(self, item):
                return getattr(plugin_ctx, item)

        plugin_ctx = PluginContext(
            db=db, config=cfg, event_bus=bus, provider_mgr=provider_mgr,
            tool_mgr=tool_mgr, adapter_mgr=adapter_mgr,
            persona_mgr=SimpleNamespace(get_persona=_noop), sticker_mgr=SimpleNamespace(),
            session_mgr=session_mgr, prompt_mgr=prompt_mgr, skills_mgr=skills_mgr,
            mcp_mgr=mcp_mgr, message_processor=processor, message_history=history,
            image_desc_cache=SimpleNamespace(), session_buffer_mgr=buffer_mgr,
            message_delivery=delivery, message_router=router,
            subagent_mgr=subagent_mgr, _main_agent_runs=im_ctx.main_agent_runs,
            plugin_mgr=None,
        )
        chat_plugin = DefaultChatPlugin(plugin_ctx, {})
        await chat_plugin.initialize()
        event_handler_reg.register(EventHandler(EventType.ON_IM_MESSAGE, Priority.HIGH,
                                                chat_plugin.handle_msg))
        chat_plugin_holder["p"] = chat_plugin

        mgr = PluginManager(plugin_ctx)
        plugin_ctx.plugin_mgr = mgr
        plugin_id = await mgr.load_plugin_from_dir(dest, auto_install=False)
        check("plugin loads in real KiraAI", plugin_id == "KiraAI_jev_game_plugin", str(plugin_id))
        inst = mgr.get_plugin_inst(plugin_id)
        check("plugin instance ready", inst is not None)
        # cancel the weekly preset-check background task (would hit the network)
        if getattr(inst, "_preset_task", None) is not None:
            inst._preset_task.cancel()
        # keep deck validation offline in the harness
        import importlib
        pc = importlib.import_module("plugins.KiraAI_jev_game_plugin.ygo_preset_check")
        pc.check_deck_zones = lambda zones, server=pc.DEFAULT_SERVER, timeout=6.0: {
            "ok": True, "status": "legal", "server": server, "detail": ""}

        # configure YGO bridge (mock) + notify
        inst.apply_cfg({
            **inst._cfg,
            "section_jev": {"backend": "jev", "api_key": "", "decision_hz": 5.0,
                            "auto_decisions": False},
            "section_bridge": {"enabled_games": ["ygo_engine"], "tool_granularity": "merged",
                               "manual_prompt_interval": 0.3},
            "section_ygo": {"ygo_mode": "network", "ygo_host": "127.0.0.1",
                            "ygo_port": port, "ygo_server": f"127.0.0.1:{port}"},
            "section_notify": {"notify_enabled": True, "notify_min_interval": 0.0,
                               "notify_screenshot": False, "notify_sids": []},
        })

        sid = "qq:gm:1001"
        event = SimpleNamespace(sid=sid)

        # --- setup: host + join + ready + start via plugin methods (mock bridge) ---
        out = await inst._ygo_op(event, "host", room="e2e", deck="dragon.ydk")
        check("host room ok", "已创建房间" in out, out[:160])
        import requests
        human = requests.post(f"http://127.0.0.1:{port}/join",
                              json={"room": "e2e", "deck": "demo.ydk"}, timeout=5).json()
        hs = {"session": human["session"]}
        await inst._ygo_op(event, "ready")
        requests.post(f"http://127.0.0.1:{port}/ready", json={**hs, "ready": True}, timeout=5)
        out = await inst._ygo_op(event, "start")
        check("duel started", "对局已开始" in out, out[:160])

        eng = inst._default_engine(sid, "ygo_engine")
        check("engine exists (manual)", eng is not None and eng.auto_decision is False)
        # deterministic mid-duel scenario
        room = mock.STATE.rooms["e2e"]
        me, opp = room.seats[0], room.seats[1]
        me.hand = ["Mystic Tomato", "Gemini Elf", "Pot of Greed"]
        opp.hand = ["Summoned Skull"]
        me.field, opp.field = [], []
        me.lp = opp.lp = 8000
        room.current, room.phase, room.turn = 0, "main1", 1

        # make the engine think the LLM has NOT seen this state yet:
        # (setup calls above marked it seen via _brief_state)
        eng._last_input_fingerprint = ""
        eng._last_input_prompt_at = 0.0

        # --- 1. engine need_input -> notify -> chat plugin -> batch -> LLM turn ---
        system_texts = []
        ok = await wait_until(lambda: len(model.requests) >= 1, timeout=6.0)
        check("need_input notice woke the LLM via real workflow", ok,
              f"requests={len(model.requests)} events={[e['kind'] for e in inst._events][-6:]}")
        if model.requests:
            req0 = model.requests[0]
            sys_text = "\n".join(getattr(p, "content", "") for p in req0.system_prompt)
            user_txt = "\n".join(getattr(p, "content", "") for p in req0.user_prompt)
            check("LLM request has [游戏 Agent] summary in user prompt",
                  "[游戏 Agent]" in user_txt, user_txt[:200])
            check("dynamic summary not in system prompt (cache-safe)",
                  "[游戏 Agent]" not in sys_text, sys_text[:200])
            tool_names = [t.name for t in (req0.tool_set.tools if req0.tool_set else [])]
            check("LLM request has game_ygo_duel tool", "game_ygo_duel" in tool_names, str(tool_names))
            check("LLM request has game_ygo tool", "game_ygo" in tool_names, str(tool_names))
            check("notice text includes compact legal options", "#0" in user_txt or "#1" in user_txt, user_txt[:400])
            system_texts.append(sys_text)

        # wait for the turn to finish (state -> act -> final reply)
        ok = await wait_until(lambda: any(
            "我出牌了" in "".join(getattr(e, "text", "") for e in ch) for _, _, ch in sent), timeout=8.0)
        check("scripted LLM drove state->act->reply through real tools", ok,
              f"sent={len(sent)} calls={model.tool_calls_made}")
        check("tool call sequence was state then act",
              len(model.tool_calls_made) >= 2 and model.tool_calls_made[0] == "state"
              and model.tool_calls_made[1].startswith("act:"), str(model.tool_calls_made))
        check("adapter received the final text reply",
              any("我出牌了" in "".join(getattr(e, "text", "") for e in ch) for _, _, ch in sent),
              str(sent)[:200])
        check("duel state changed by the act", any(c.get("name") == "Mystic Tomato" for c in me.field)
              or len(room.log) > 0, str(me.field))
        check("seen marker updated after tool results",
              eng._last_input_fingerprint == eng._input_fingerprint(eng.cached_snapshot or {}),
              eng._last_input_fingerprint)

        # --- 2. no extra wake after the LLM saw the state ---
        n_requests = len(model.requests)
        await asyncio.sleep(1.0)
        check("no spurious extra LLM turn after seen state", len(model.requests) == n_requests,
              f"{n_requests} -> {len(model.requests)}")

        # --- 3. external state change (not from a tool call) wakes the LLM ---
        room.phase = "main2"
        ok = await wait_until(lambda: len(model.requests) > n_requests, timeout=6.0)
        check("external state change wakes the LLM", ok,
              f"requests={len(model.requests)} events={[e['kind'] for e in inst._events][-4:]}")
        # the scripted model will call state->act again; wait for the turn to settle
        await wait_until(lambda: len(model.requests) > n_requests + 2, timeout=8.0)
        await asyncio.sleep(0.5)

        # --- 4. notice + user message inside the debounce window merge into ONE batch ---
        model.mode = "reply_only"
        before_requests = len(model.requests)
        await plugin_ctx.publish_notice(
            sid, MessageChain([Text("🎮 测试提醒：轮到你操作")]), is_mentioned=True)
        await bus.publish(make_user_event(sid, "你在干嘛呢"))
        ok = await wait_until(lambda: len(model.requests) > before_requests, timeout=6.0)
        check("merged notice+user batch processed", ok, f"requests={len(model.requests)}")
        await asyncio.sleep(0.4)
        check("notice and user message merged into one LLM turn",
              len(model.requests) == before_requests + 1, f"requests={len(model.requests)}")
        if len(model.requests) > before_requests:
            req = model.requests[-1]
            user_txt = "\n".join(getattr(p, "content", "") for p in req.user_prompt)
            check("user message reached the LLM", "你在干嘛呢" in user_txt, user_txt[:300])
            check("notice merged into the same turn", "测试提醒" in user_txt, user_txt[:300])

        # --- 5. notice published while a turn is running is queued, not lost ---
        model.mode = "reply_only"
        model.delay = 0.8
        before_requests = len(model.requests)
        await bus.publish(make_user_event(sid, "慢慢回"))
        await wait_until(lambda: len(model.requests) > before_requests, timeout=4.0)
        # while the turn is running, publish a need_input notice via the real notify path
        inst.notify_cfg["enabled"] = True
        inst._on_engine_event(f"{sid}::ygo_engine", "need_input", {
            "options": 2, "reason": "我方回合", "fingerprint": "manual-fp",
            "game": "ygo_engine", "wake_reason": "changed",
        })
        ok = await wait_until(lambda: len(model.requests) >= before_requests + 2, timeout=8.0)
        check("notice during a running turn is queued and delivered after it", ok,
              f"requests={len(model.requests)}")
        if len(model.requests) >= before_requests + 2:
            txt = "\n".join(getattr(p, "content", "") for p in model.requests[-1].user_prompt)
            check("queued notice visible in the next turn",
                  "游戏王轮到你决策" in txt or "合法选项" in txt, txt[:240])
        model.delay = 0.0

        # --- 6. prompt-cache safety: system prompt stays identical every turn,
        #        while the dynamic game summary rides in the user prompt ---
        all_sys = ["\n".join(getattr(p, "content", "") for p in r.system_prompt)
                   for r in model.requests]
        check("system prompt identical across all LLM turns (cache-safe)",
              len(all_sys) >= 2 and len(set(all_sys)) == 1, f"n={len(all_sys)}")
        check("every turn carries [游戏 Agent] in user prompt (not system)",
              all(any("[游戏 Agent]" in getattr(p, "content", "") for p in r.user_prompt)
                  and all("[游戏 Agent]" not in getattr(p, "content", "")
                          for p in r.system_prompt)
                  for r in model.requests),
              f"n={len(model.requests)}")

        print(f"\n== {PASS} passed, {FAIL} failed ==")
        try:
            await mgr.terminate(plugin_id)
        except Exception:
            pass
        await chat_plugin.terminate()
        bus_task.cancel()
        return 1 if FAIL else 0
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
