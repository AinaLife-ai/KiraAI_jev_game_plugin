"""Tool surface / lazy injection / TerraBlind merge tests."""
from __future__ import annotations
import _bootstrap  # noqa: E402,F401

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import kira_stubs  # noqa: E402
kira_stubs.install()

from jev_game_plugin.main import KiraGameAgentPlugin  # noqa: E402
from jev_game_plugin import tools as game_tools  # noqa: E402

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


class DummyTool:
    def __init__(self, name):
        self.name = name
        self.description = name
        self.parameters = {"type": "object", "properties": {}}

    def get_schema(self):
        return {"name": self.name, "description": self.description, "parameters": self.parameters}


class DummyToolSet:
    def __init__(self, names=()):
        self.tools = [DummyTool(n) for n in names]

    def get(self, name):
        return next((t for t in self.tools if t.name == name), None)

    def add(self, tool):
        self.tools = [t for t in self.tools if t.name != tool.name]
        self.tools.append(tool)

    def remove(self, *names):
        s = set(names)
        self.tools = [t for t in self.tools if t.name not in s]


class FakePrompt:
    def __init__(self, content):
        self.content = content
        self.name = "chat_env"
        self.source = "test"
        self.persist = False


class Ctx:
    def __init__(self):
        self.config = {"providers": {}}
        self.plugin_mgr = None

    async def publish_notice(self, *a, **k):
        pass

    def get_plugin_data_dir(self):
        return None


GENERIC = [
    "game_play", "game_state", "game_command", "game_set_goal", "game_jev_ask",
    "game_logs", "game_diag", "game_pause", "game_resume", "game_stop",
    "game_chain", "game_control", "game_inspect", "game_direct",
]
FINE = {"game_state", "game_logs", "game_diag", "game_command", "game_set_goal",
        "game_jev_ask", "game_pause", "game_resume", "game_stop"}


def make_plugin(enabled):
    cfg = {
        "section_jev": {"backend": "laya", "auto_decisions": False},
        "section_bridge": {"enabled_games": list(enabled), "tool_granularity": "merged"},
        "section_ygo": {}, "section_notify": {"notify_enabled": False},
    }
    return KiraGameAgentPlugin(Ctx(), cfg)


async def main():
    print("== consolidated special tools ==")
    p = make_plugin(["ygo_engine", "pokemon_pyboy"])
    check("pokemon has no special tools", game_tools.build_tools_for("pokemon_pyboy", p) == [])
    check("mgba has no special tools", game_tools.build_tools_for("mgba_http", p) == [])
    check("removed pokemon tools unregistered",
          "game_pkm_use_item" not in game_tools.ALL_GAME_TOOLS
          and "game_pkm_team" not in game_tools.ALL_GAME_TOOLS)
    tb_tools = game_tools.build_tools_for("terrablind_http", p)
    check("terrablind merged into one tool", [t.name for t in tb_tools] == ["game_tb"],
          [t.name for t in tb_tools])
    tb_schema = json.dumps(tb_tools[0].get_schema(), ensure_ascii=False)
    check("game_tb schema has start/stop",
          tb_tools[0].get_schema()["parameters"]["properties"]["action"]["enum"] == ["start", "stop"])
    check("game_tb schema compact", len(tb_schema) < 260, len(tb_schema))

    class TbPlugin:
        def __init__(self): self.calls = []
        async def _tb_start(self, event):
            self.calls.append("start"); return "TB_STARTED"
        async def _tb_stop(self, event):
            self.calls.append("stop"); return "TB_STOPPED"

    fp = TbPlugin()
    tb = game_tools.GameTb(plugin=fp)
    tb._plugin = fp
    ev = SimpleNamespace(sid="s")
    check("game_tb start routes", await tb.execute(ev, action="start") == "TB_STARTED")
    check("game_tb stop routes", await tb.execute(ev, action="stop") == "TB_STOPPED")
    check("game_tb invalid action handled", "action=start" in await tb.execute(ev, action="x"))

    print("== merged injection / lazy game tools ==")
    plugin = make_plugin(["ygo_engine", "pokemon_pyboy", "terrablind_http"])
    req = SimpleNamespace(system_prompt=[FakePrompt("ENV")], tool_set=DummyToolSet(GENERIC))
    ev = SimpleNamespace(sid="s1")
    await plugin.hitchhike(ev, req, None)
    names = [t.name for t in req.tool_set.tools]
    check("default merged tool count 7", len(names) == 7, names)
    check("fine generic tools removed", not (FINE & set(names)), names)
    check("YGO tools eager when enabled", {"game_ygo", "game_ygo_duel"} <= set(names), names)
    check("no pokemon special tools injected", not any(n.startswith("game_pkm") for n in names))
    check("TerraBlind tool lazy (not injected before start)", "game_tb" not in names, names)

    plugin.engines["e-tb"] = SimpleNamespace(game="terrablind_http", adapter=None,
                                            cached_snapshot={})
    plugin.sessions.bind("s1", "e-tb")
    req2 = SimpleNamespace(system_prompt=[FakePrompt("ENV")], tool_set=DummyToolSet(GENERIC))
    await plugin.hitchhike(ev, req2, None)
    names2 = [t.name for t in req2.tool_set.tools]
    check("running TerraBlind injects game_tb", "game_tb" in names2, names2)
    check("running TerraBlind adds exactly one tool", len(names2) == 8, names2)
    check("terrablind schema has no pkm tools", not any(n.startswith("game_pkm") for n in names2))

    p2 = make_plugin(["pokemon_pyboy"])
    req3 = SimpleNamespace(system_prompt=[FakePrompt("ENV")], tool_set=DummyToolSet(GENERIC))
    await p2.hitchhike(ev, req3, None)
    names3 = [t.name for t in req3.tool_set.tools]
    check("pokemon-only idle leaves 5 generic tools", len(names3) == 5, names3)

    print(f"\n== {PASS} passed, {FAIL} failed ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
