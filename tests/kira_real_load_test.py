"""Load the plugin in a REAL KiraAI checkout and verify the current contract.

Requires a KiraAI source checkout (tested against v3.5.1):
    KIRAAI_ROOT=/path/to/KiraAI python3 tests/kira_real_load_test.py

Checks: plugin loads from a root-layout directory, manifest info, tools /
hooks / APIs register, per-game YGO tools build against the real BaseTool,
llm_request injection uses real ToolSet + LLMRequest, merged granularity,
prompt cache safety (no shared chat_env mutation), and hot config reload.
"""
from __future__ import annotations
import _bootstrap  # noqa: E402,F401

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
KIRAAI_ROOT = os.environ.get("KIRAAI_ROOT", "")
if not KIRAAI_ROOT or not Path(KIRAAI_ROOT, "core", "plugin", "manager.py").exists():
    print("SKIP: set KIRAAI_ROOT to a KiraAI source checkout")
    sys.exit(0)

sys.path.insert(0, KIRAAI_ROOT)
os.chdir(KIRAAI_ROOT)

from core.plugin.manager import PluginManager  # noqa: E402
from core.plugin import registry  # noqa: E402
from core.provider.llm_model import LLMRequest  # noqa: E402
from core.agent.tool import ToolSet  # noqa: E402
from core.prompt_manager import Prompt  # noqa: E402

try:
    from core.agent.func_tool_manager import FuncToolManager
    from core.agent.config import ToolExecutionConfig
except Exception:  # pragma: no cover
    FuncToolManager = None
    ToolExecutionConfig = None

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  OK   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} :: {detail}")


class Cfg(dict):
    def get_config(self, path, default=None):
        cur = self
        for part in str(path).split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return default
        return cur


class FakeToolMgr:
    """Compatibility shim for older test frameworks lacking FuncToolManager."""

    def __init__(self):
        self.registered = {}
        self.tool_set = ToolSet()

    def register_tool(self, name, description="", parameters=None, func=None, **kw):
        self.registered[name] = {"description": description, "parameters": parameters, "func": func}
        self.tool_set.add(type("T", (), {
            "name": name, "description": description, "parameters": parameters,
            "get_schema": classmethod(lambda cls: {"name": name, "description": description, "parameters": parameters}),
        })())

    def unregister_tool(self, name):
        self.registered.pop(name, None)
        self.tool_set.remove(name)


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "KiraAI_jev_game_plugin"
        shutil.copytree(
            ROOT, dest,
            ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "tests", "guides"),
        )
        if FuncToolManager is not None:
            tool_mgr = FuncToolManager(ToolExecutionConfig())
        else:
            tool_mgr = FakeToolMgr()

        async def publish_notice(*a, **k):
            return None

        ctx = SimpleNamespace(
            tool_mgr=tool_mgr,
            config=Cfg(providers={}),
            plugin_mgr=None,
            adapter_mgr=None,
            publish_notice=publish_notice,
            send_message_chain=publish_notice,
            get_timezone=lambda: None,
            get_lang=lambda: "zh",
        )
        mgr = PluginManager(ctx)
        ctx.plugin_mgr = mgr
        plugin_id = await mgr.load_plugin_from_dir(dest, auto_install=False)
        check("plugin loads in real framework", plugin_id == "KiraAI_jev_game_plugin", str(plugin_id))
        if not plugin_id:
            print(f"\n== {PASS} passed, {FAIL} failed ==")
            return 1
        inst = mgr.get_plugin_inst(plugin_id)
        check("plugin instance available", inst is not None)
        if inst is None:
            return 1
        comp = registry._plugin_components.get(plugin_id)
        check("components registered", comp is not None)
        names = sorted(getattr(comp, "tools", {}).keys()) if comp else []
        check("generic tools registered", {"game_play", "game_control", "game_chain"} <= set(names), str(names))
        check("hooks registered", comp is not None and len(comp.hooks) >= 4,
              str([getattr(h, "event_type", None) for h in (comp.hooks if comp else [])]))

        # Per-game YGO tools build against the real BaseTool.
        import importlib
        tools_mod = importlib.import_module("plugins.KiraAI_jev_game_plugin.tools")
        tools = {t.name: t for t in tools_mod.build_tools_for("ygo_engine", inst)}
        check("two merged ygo tools", set(tools) == {"game_ygo", "game_ygo_duel"}, str(set(tools)))
        check("tools bound to plugin instance", all(getattr(t, "_plugin", None) is inst for t in tools.values()))
        check("schemas valid for function calling", all(
            t.get_schema()["name"] and t.get_schema()["parameters"]["type"] == "object"
            for t in tools.values()))

        # Real LLMRequest + ToolSet injection.
        inst.bridge_cfg["enabled_games"] = ["ygo_engine"]
        req = LLMRequest(system_prompt=[Prompt("ENV", name="chat_env", source="system")],
                         tool_set=ToolSet())
        event = SimpleNamespace(sid="qq:gm:1")
        shared = req.system_prompt[0]
        await inst.hitchhike(event, req, None)
        names = [t.name for t in req.tool_set.tools]
        check("ygo tools injected via llm_request", "game_ygo" in names and "game_ygo_duel" in names, str(names))
        check("merged granularity drops fine tools", "game_jev_ask" not in names and "game_logs" not in names, str(names))
        check("shared chat_env untouched", shared.content == "ENV", shared.content[:60])
        check("persisted prompt not polluted", all(p.content == "ENV" for p in req.system_prompt if p is shared))

        # Default mode is main-LLM manual.
        check("auto_decisions default false", inst._auto_enabled("ygo_engine") is False and inst._auto_enabled("pokemon_pyboy") is False)
        check("no autoinstall object", not hasattr(inst, "autoinstall"))

        # Hot reload of the YGO network section.
        inst.apply_cfg({**inst._cfg, "section_ygo": {"ygo_mode": "network", "ygo_port": 5299,
                                                     "ygo_server": "s1.ygo233.com:233", "ygo_auto": False}})
        check("hot ygo config applied", inst.ygo_cfg["ygo_port"] == 5299 and inst.ygo_cfg["ygo_server"] == "s1.ygo233.com:233")
        eng = inst._get_or_create_engine("qq:gm:1", "ygo_engine")
        check("engine uses ygo network config", eng is not None and eng.adapter.port == 5299,
              str(getattr(getattr(eng, "adapter", None), "port", None)))
        check("engine honours manual default", eng is not None and eng.auto_decision is False)
        check("adapter network mode", eng.adapter.game_mode == "network")
        check("adapter server address", eng.adapter.server_url == "s1.ygo233.com:233")
        check("no key -> manual despite auto toggle", eng._decision_enabled() is False)
        # Hot apply must not reset custom game instructions.
        inst.apply_cfg({**inst._cfg, "section_playbook": {"game_instructions": "CUSTOM", "per_game_playbook": {}}})
        check("hot config keeps game instructions", eng.builder.game_instructions == "CUSTOM", eng.builder.game_instructions[:40])

        print(f"\n== {PASS} passed, {FAIL} failed ==")
        try:
            await mgr.terminate(plugin_id)
        except Exception:
            pass
        return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
