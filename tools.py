"""Per-game special tools (BaseTool instances), injected on demand.

The plugin's @on.llm_request hook injects these into req.tool_set only for
games the user enabled in the WebUI (enabled_games). Unused game tools never
clutter the LLM's tool table.

Each tool is a BaseTool subclass (KiraAI v2.33.1 spec).
"""
from __future__ import annotations

import json
from typing import Any, Optional

from core.agent.tool import ToolResult
from core.utils.tool_utils import BaseTool

# Games that have special tools beyond the generic surface.
GAME_TOOL_TAGS = {
    # Two merged YGO tools cover the whole loop (deck/room/duel). Fewer tool
    # schemas = fewer prompt tokens per turn; legacy tools stay registered
    # below for backwards compatibility but are not injected by default.
    "ygo_engine": ("game_ygo", "game_ygo_duel"),
    "pokemon_pyboy": ("game_pkm_use_item", "game_pkm_team"),
    "mgba_http": ("game_pkm_use_item", "game_pkm_team"),
    "terrablind_http": ("game_tb_start", "game_tb_stop"),
    "generic_http": (),
}

ALL_GAME_TOOLS: dict[str, type["BaseTool"]] = {}


def register_game_tool(cls: type["BaseTool"]) -> type["BaseTool"]:
    ALL_GAME_TOOLS[cls.name] = cls
    return cls


def tool_names_for(game: str) -> tuple[str, ...]:
    return GAME_TOOL_TAGS.get(game, ())


def build_tools_for(game: str, plugin) -> list[BaseTool]:
    """Instantiate the tool objects for one enabled game."""
    out: list[BaseTool] = []
    for name in tool_names_for(game):
        cls = ALL_GAME_TOOLS.get(name)
        if cls is not None:
            try:
                tool = cls(plugin=plugin)
                # BaseTool stores kwargs but has no `_plugin` attribute; set it
                # explicitly so every game tool can reach the plugin instance.
                tool._plugin = plugin
                out.append(tool)
            except Exception:  # noqa: BLE001
                continue
    return out


# ---- YGO tools (merged, network-play first) ----------------------------


@register_game_tool
class GameYgo(BaseTool):
    name = "game_ygo"
    description = (
        "游戏王真实联机（默认公共服 s1.ygo233.com:233，无需 Jev/EDOPro）。"
        "【聊天收到房间号】用户发来房间号/房名（如「1234」「M#竞技」）时：立刻 op=join room=<原样> → op=ready → 房主 op=start，并告知用户对手名。"
        "桥未装先 op=install_bridge（bridge_status 查进度）；check_presets 手动检测 233 卡表（每 7 天自动检测）。"
        "流程：decks 看自己的卡组(默认;all=true 含合法预设) / show_deck / check_deck / find_cards(简中名或卡密) → "
        "build_deck(ydk/ydk_url/ydk_path/卡名xN/卡密，自动做禁卡表检测并保存设为当前) → host(空room自动命名) 或 join(空room随机匹配) → ready → 房主 start；对局用 game_ygo_duel。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "op": {
                "type": "string",
                "enum": ["install_bridge", "bridge_status", "check_presets", "decks", "show_deck", "check_deck", "find_cards", "build_deck", "rooms",
                         "host", "join", "set_deck", "ready", "start", "leave", "surrender", "chat"],
                "description": "decks 默认只看自己卡组(all=true 含合法预设)/show_deck/check_deck(检查任意卡组禁卡表)/find_cards/build_deck/rooms；host/join/set_deck/ready/start/leave/surrender/chat；install_bridge/bridge_status/check_presets",
            },
            "all": {"type": "boolean", "description": "decks:true 时连同全部合法预设列出"},
            "room": {"type": "string", "description": "host/join 房间名；用户发来的房间号/房名请原样填入；host 留空自动命名，join 留空随机匹配"},
            "deck": {"type": "string", "description": "卡组 .ydk 文件名（host/join/set_deck/show_deck/check_deck）"},
            "name": {"type": "string", "description": "build_deck 卡组名；find_cards 兼容关键词"},
            "server": {"type": "string", "description": "YGOPro host:port（留空用配置/默认 s1.ygo233.com:233）"},
            "password": {"type": "string", "description": "房间密码；233 房名代码写在 room（如 M#房名）"},
            "mode": {"type": "string", "enum": ["network"], "description": "network 联机真人（唯一）"},
            "main": {"type": "string", "description": "build_deck 主卡组（卡密或卡名，逗号/换行，支持 黑魔术师x3，40-60 张）"},
            "extra": {"type": "string", "description": "build_deck 额外卡组（卡密或卡名，≤15）"},
            "side": {"type": "string", "description": "build_deck 副卡组（卡密或卡名，≤15）"},
            "ydk": {"type": "string", "description": "build_deck .ydk 文本（#main/#extra/!side，或纯卡密/卡名列表）"},
            "ydk_url": {"type": "string", "description": "build_deck 在线 .ydk 直链（http/https）"},
            "ydk_path": {"type": "string", "description": "build_deck 本机 .ydk 文件路径"},
            "q": {"type": "string", "description": "find_cards 简中卡名关键词（可部分）或卡密"},
            "exact": {"type": "boolean", "description": "find_cards 精确匹配卡名（默认 false）"},
            "limit": {"type": "integer", "description": "find_cards 返回条数（默认 10）"},
            "message": {"type": "string", "description": "op=chat 的消息"},
        },
        "required": ["op"],
    }

    async def execute(self, event, **kwargs) -> str:
        from . import ygo_agent
        kw = dict(kwargs)
        op = kw.pop("op", "")
        return await ygo_agent.lifecycle(self._plugin, event, op, **kw)


@register_game_tool
class GameYgoDuel(BaseTool):
    name = "game_ygo_duel"
    description = (
        "游戏王对局（主 LLM 直接打）：op=state 看局面/合法选项；op=act option=编号 执行一项（多选 option=0,1）；"
        "op=chain options=编号序列 连续执行（局面变化即停）；op=log 公开日志/聊天。对手回合响应窗口同样用 act 选连锁或跳过。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": ["state", "act", "chain", "log"], "description": "默认 state"},
            "option": {"type": "string", "description": "act：合法选项编号（如 0 或 3）"},
            "options": {"type": "string", "description": "chain：逗号分隔选项编号序列"},
            "refresh": {"type": "boolean", "description": "state：默认 true 实时；false 用 5 秒缓存"},
            "full": {"type": "boolean", "description": "state：true 显示最多 30 项/长效果（默认 15 项/90 字）"},
            "n": {"type": "integer", "description": "log 条数（默认 12）"},
            "action": {"type": "string", "description": "兼容：动作名（优先用 option 编号）"},
            "card": {"type": "string", "description": "兼容：配合 action 的卡名"},
            "phase": {"type": "string", "description": "兼容：switch 目标阶段"},
            "target": {"type": "string", "description": "兼容：攻击/效果目标"},
            "position": {"type": "string", "description": "兼容：表示形式"},
        },
        "required": [],
    }

    async def execute(self, event, **kwargs) -> str:
        from . import ygo_agent
        kw = dict(kwargs)
        op = kw.pop("op", "state")
        return await ygo_agent.duel(self._plugin, event, op, **kw)


# ---- YGO legacy tools (kept for compatibility; not injected by default) --


@register_game_tool
class GameYgoJoin(BaseTool):
    name = "game_ygo_join"
    description = "游戏王：加入对局房间（兼容旧工具，建议用 game_ygo op=join）。"
    parameters = {
        "type": "object",
        "properties": {
            "room": {"type": "string", "description": "房间号"},
            "deck": {"type": "string", "description": "可选：卡组名"},
        },
        "required": ["room"],
    }

    async def execute(self, event, **kwargs) -> str:
        from . import ygo_agent
        return await ygo_agent.lifecycle(self._plugin, event, "join",
                                         room=kwargs.get("room", ""), deck=kwargs.get("deck", ""))


@register_game_tool
class GameYgoReady(BaseTool):
    name = "game_ygo_ready"
    description = "游戏王：确认准备（兼容旧工具，建议用 game_ygo op=ready）。"
    parameters = {"type": "object", "properties": {}, "required": []}

    async def execute(self, event, **kwargs) -> str:
        from . import ygo_agent
        return await ygo_agent.lifecycle(self._plugin, event, "ready")


@register_game_tool
class GameYgoSetDeck(BaseTool):
    name = "game_ygo_set_deck"
    description = "游戏王：选择卡组（兼容旧工具，建议用 game_ygo op=set_deck）。"
    parameters = {
        "type": "object",
        "properties": {"deck": {"type": "string", "description": "卡组文件名，如 dragon.ydk"}},
        "required": ["deck"],
    }

    async def execute(self, event, **kwargs) -> str:
        from . import ygo_agent
        return await ygo_agent.lifecycle(self._plugin, event, "set_deck", deck=kwargs.get("deck", ""))


@register_game_tool
class GameYgoDuelInfo(BaseTool):
    name = "game_ygo_duel_info"
    description = "游戏王：对局详情（兼容旧工具，建议用 game_ygo_duel op=state）。"
    parameters = {"type": "object", "properties": {}, "required": []}

    async def execute(self, event, **kwargs) -> str:
        from . import ygo_agent
        return await ygo_agent.duel(self._plugin, event, "state")


# ---- Pokemon tools ---------------------------------------------------


@register_game_tool
class GamePkmUseItem(BaseTool):
    name = "game_pkm_use_item"
    description = "宝可梦：使用道具（PyBoy 暂只给背包+手动按键指引；也可用 game_direct 手动操作菜单）。"
    parameters = {
        "type": "object",
        "properties": {"item": {"type": "string", "description": "道具名，如 Potion"}},
        "required": ["item"],
    }

    async def execute(self, event, **kwargs) -> str:
        return await self._plugin._pkm_use_item(event, kwargs.get("item", ""))


@register_game_tool
class GamePkmTeam(BaseTool):
    name = "game_pkm_team"
    description = "宝可梦：查看当前队伍（宝可梦/等级/HP）。"
    parameters = {"type": "object", "properties": {}, "required": []}

    async def execute(self, event, **kwargs) -> str:
        return await self._plugin._pkm_team(event)


# ---- TerraBlind tools -------------------------------------------------


@register_game_tool
class GameTbStart(BaseTool):
    name = "game_tb_start"
    description = "泰拉瑞亚：触发 TerraBlind 主线流程（/start_run）。"
    parameters = {"type": "object", "properties": {}, "required": []}

    async def execute(self, event, **kwargs) -> str:
        return await self._plugin._tb_start(event)


@register_game_tool
class GameTbStop(BaseTool):
    name = "game_tb_stop"
    description = "泰拉瑞亚：停止 TerraBlind 主线流程。"
    parameters = {"type": "object", "properties": {}, "required": []}

    async def execute(self, event, **kwargs) -> str:
        return await self._plugin._tb_stop(event)
