"""KiraAI plugin entry: KiraAI_jev_game_plugin (multi-engine).

- Multi-engine: each (session, game) can run its own Jev decision loop in
  parallel; one session may run several games at once.
- Session-aware notifications: the session that issued the command gets
  the broadcasts by default; extra sids are optional additions.
- Never blocks: notify router is a bounded async queue with per-sid rate
  limit and per-sid send timeout.
- Tools: game_play / game_state / game_command / game_set_goal /
         game_jev_ask / game_logs / game_diag / game_pause / game_resume /
         game_stop (+ merged game_control / game_inspect / game_direct /
         game_chain)
- YGO (network duels vs real players): two merged tools game_ygo +
  game_ygo_duel cover decks/find_cards/build_deck(ydk|names)/host/join/ready/
  start and state/act/chain/log. The main LLM plays a whole duel with NO
  Jev/laya backend by default; auto decisions are an explicit opt-in
  (auto_decisions, default off; no automatic laya download).
- Hooks/API/Page: WebUI sidebar config page (hot-reload settings).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

from core.plugin import BasePlugin, logger, on, register, Priority
from core.plugin import PluginPage, PageMenu
from core.chat.message_utils import KiraMessageBatchEvent, KiraCustomEvent
from core.chat.message_elements import Text
from core.chat import MessageChain
from core.prompt_manager import Prompt

from .bridge.registry import create_adapter
from .engine import DecisionEngine
from .escalate import Escalator
from .jev.client import JevClient
from .jev.gate import DecisionGate
from .jev.laya_backend import LayaBackend
from .notify import NotifyRouter
from .session_mgr import SessionBindings
from . import shots
from .tools import build_tools_for
from .ygo_bridge_installer import YgoBridgeInstaller
from . import ygo_preset_check

log = logging.getLogger("kira_game_agent")


def _engine_id(sid: str, game: str) -> str:
    return f"{sid}::{game}"


# Stage names that warrant a main-LLM strategic consult (key decision nodes).
STRATEGY_STAGES = {
    "ygo_engine": {"dueling"},                 # duel start ...
    "pokemon_pyboy": {"battle"},               # every new battle
    "mgba_http": {"battle"},
    "terrablind_http": {"boss", "crafting"},
    "generic_http": {"running"},
}

# Game-specific tools that must be injected as soon as the game is enabled
# (YGO needs install/deck/room tools before an engine exists). Other games
# only get their extra tools while their engine is actually running, saving
# tool-schema tokens in unrelated chats.
EAGER_GAME_TOOLS = {"ygo_engine"}


class KiraGameAgentPlugin(BasePlugin):
    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)
        self._cfg = dict(cfg)
        self._read_cfg()
        # one backend (Jev or local Laya) + one gate shared by all engines
        self.client: Optional[Any] = None
        self.backend_name = "laya"
        self.gate: Optional[DecisionGate] = None
        # engine_id -> DecisionEngine
        self.engines: dict[str, DecisionEngine] = {}
        self.sessions = SessionBindings()
        self.notify: Optional[NotifyRouter] = None
        self.escalator: Optional[Escalator] = None
        self.ygo_installer = YgoBridgeInstaller(self)
        self._game_tool_cache: dict[str, list] = {}
        self._engine_adapter_sigs: dict[str, str] = {}
        self._events: list[dict] = []
        # Recent chat sessions seen by the plugin (bounded). Used only when
        # "只发给开启游戏的会话" is turned off (broadcast to every known session).
        self._known_sids: dict[str, float] = {}
        self._preset_task = None
        self._preset_lock = None
        # WebUI live board render cache: {"sig": str, "png": bytes}
        self._live_ygo_cache: dict[str, Any] = {}
        try:
            from .ygo_ops import set_preset_state_path
            set_preset_state_path(ygo_preset_check.cache_path(self.ygo_installer.dir))
        except Exception:  # noqa: BLE001
            pass

    # ---- config ------------------------------------------------------

    def _read_cfg(self) -> None:
        j = self._cfg.get("section_jev", {}) or {}
        b = self._cfg.get("section_bridge", {}) or {}
        p = self._cfg.get("section_playbook", {}) or {}
        n = self._cfg.get("section_notify", {}) or {}
        def num(val, default, cast=float):
            try:
                if val is None or val == "":
                    return default
                return cast(val)
            except Exception:  # noqa: BLE001
                return default
        self.jev_cfg = {
            "backend": j.get("backend", "laya") or "laya",
            "kira_provider_id": j.get("kira_provider_id", "") or "",
            "api_key": j.get("api_key", "") or "",
            "model": j.get("model", "jev-latest") or "jev-latest",
            "base_url": j.get("base_url", "") or "",
            # Main LLM is the default driver; auto backend decisions opt-in.
            "auto_decisions": bool(j.get("auto_decisions", False)),
            "decision_hz": num(j.get("decision_hz"), 2.0),
            "request_timeout": num(j.get("request_timeout"), 5.0),
            "intent_ttl": num(j.get("intent_ttl"), 1.5),
            "low_risk_threshold": num(j.get("low_risk_threshold"), 0.55),
            "high_risk_threshold": num(j.get("high_risk_threshold"), 0.85),
            "use_baseline": bool(j.get("use_baseline", True)),
            "temperature": num(j.get("temperature"), 2.0),
            "goal_floor": num(j.get("goal_floor"), 0.1),
            "strategy_advisory": bool(j.get("strategy_advisory", True)),
            "consult_ask_jev": bool(j.get("consult_ask_jev", True)),
            "consult_threshold": num(j.get("consult_threshold"), 0.6),
            "strategy_interval_rounds": max(0, num(j.get("strategy_interval_rounds"), 8, int)),
        }
        self.bridge_cfg = {
            "enabled_games": b.get("enabled_games", []) or [],
            "stop_keywords": b.get("stop_keywords", ["停止玩宝可梦"]) or ["停止玩宝可梦"],
            "stop_whitelist": b.get("stop_whitelist", []) or [],
            "tool_granularity": b.get("tool_granularity", "merged") or "merged",
            "host": b.get("host", "127.0.0.1") or "127.0.0.1",
            "port": int(num(b.get("port"), 17878, int) or 17878),
            "auto_reconnect": bool(b.get("auto_reconnect", True)),
            "rom": b.get("rom", "") or "",
            "manual_prompt_interval": num(b.get("manual_prompt_interval"), 3.0),
            "mgba_port": int(num(b.get("mgba_port"), 9999, int) or 9999),
            "game_version": b.get("game_version", "emerald") or "emerald",
            # Visible emulator window (SDL2) + live view for WebUI.
            "mgba_window": bool(b.get("mgba_window", False)),
            "mgba_window_scale": max(1, min(8, int(num(b.get("mgba_window_scale"), 2, int) or 2))),
            "live_view": bool(b.get("live_view", True)),
            "live_fps": max(0.5, min(15.0, num(b.get("live_fps"), 4.0))),
        }
        y = self._cfg.get("section_ygo", {}) or {}
        self.ygo_cfg = {
            "ygo_mode": "network",
            "ygo_host": y.get("ygo_host", "127.0.0.1") or "127.0.0.1",
            "ygo_port": int(num(y.get("ygo_port"), 5274, int) or 5274),
            # 公共 233 服是配置页默认值；空配置也应落到同一默认，避免误连本机 127.0.0.1:7911
            "ygo_server": str(y.get("ygo_server", "") or "").strip() or "s1.ygo233.com:233",
            "ygo_password": y.get("ygo_password", "") or "",
            "ygo_deck": y.get("ygo_deck", "") or "",
            "ygo_timeout": num(y.get("ygo_timeout"), 5.0),
            # Legacy per-game switch; the new switch is auto_decisions.
            "ygo_auto": bool(y.get("ygo_auto", False)),
        }
        self.playbook_cfg = {
            "game_instructions": p.get("game_instructions", "") or "",
            "per_game_playbook": p.get("per_game_playbook", {}) or {},
        }
        self.notify_cfg = {
            "enabled": bool(n.get("notify_enabled", True)),
            # True (default): state summary / notices / ride-along pictures go
            # only to the session(s) that started the game (+ extra list).
            # False: inject/broadcast to every session the plugin has seen.
            "origin_only": bool(n.get("notify_origin_only", True)),
            "extra_sids": [str(x).strip() for x in (n.get("notify_sids", []) or []) if str(x).strip()],
            "min_interval": num(n.get("notify_min_interval"), 30.0),
            "notify_screenshot": bool(n.get("notify_screenshot", False)),
        }
        s = self._cfg.get("section_strategy", {}) or {}
        self.strategy_cfg = {
            "enabled_stages": s.get("enabled_stages", {}) or {},
            "ask_templates": s.get("ask_templates", "") or "",
        }
        self.backend_name = self.jev_cfg.get("backend", "laya") or "laya"
        l = self._cfg.get("section_laya", {}) or {}
        self.laya_cfg = {
            "model": l.get("laya_model", l.get("model", "convaiinnovations/laya")) or "convaiinnovations/laya",
            "subfolder": l.get("laya_subfolder", l.get("subfolder", "multilingual")) or "multilingual",
            "device": l.get("laya_device", l.get("device", "")) or "",
            "hf_mirror": l.get("laya_hf_mirror", l.get("hf_mirror", "")) or "",
            "local_model_path": l.get("laya_local_model_path", l.get("local_model_path", "")) or "",
        }

    def _auto_enabled(self, game: str) -> bool:
        if self.jev_cfg.get("auto_decisions", False):
            return True
        return game == "ygo_engine" and bool(self.ygo_cfg.get("ygo_auto", False))

    def _write_config_file(self, merged: dict) -> bool:
        """Persist the full plugin config without reinstantiate the plugin.

        The WebUI's own /config API and deck-selection persistence need the
        same write path: update the manager's in-memory map *and* the JSON
        file, then let callers hot-apply runtime knobs."""
        mgr = getattr(self.ctx, "plugin_mgr", None)
        if mgr is None:
            return False
        try:
            from core.plugin.manager import PLUGIN_CONFIG_DIR
            import json as _json
            PLUGIN_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            (PLUGIN_CONFIG_DIR / "KiraAI_jev_game_plugin.json").write_text(
                _json.dumps(merged, indent=4, ensure_ascii=False), encoding="utf-8"
            )
            mgr.plugin_configs["KiraAI_jev_game_plugin"] = merged
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("persist config failed: %s", e)
            return False

    def remember_ygo_deck(self, deck_name: str) -> bool:
        """Make a deck the default in runtime + persisted config (if available)."""
        deck_name = str(deck_name or "").strip()
        if not deck_name:
            return False
        merged = dict(self._cfg)
        sec = dict(merged.get("section_ygo") or {})
        sec["ygo_deck"] = deck_name
        merged["section_ygo"] = sec
        mgr = getattr(self.ctx, "plugin_mgr", None)
        if mgr is not None:
            try:
                current = mgr.get_plugin_config("KiraAI_jev_game_plugin")
                if isinstance(current, dict) and current:
                    merged = dict(current)
                    sec = dict(merged.get("section_ygo") or {})
                    sec["ygo_deck"] = deck_name
                    merged["section_ygo"] = sec
            except Exception as e:  # noqa: BLE001
                log.warning("read config before deck persist failed: %s", e)
        self._cfg = merged
        self.ygo_cfg["ygo_deck"] = deck_name
        persisted = self._write_config_file(merged) if mgr is not None else False
        for eid, eng in list(self.engines.items()):
            if getattr(eng, "game", "") == "ygo_engine":
                adapter = getattr(eng, "adapter", None)
                if adapter is not None and hasattr(adapter, "_deck"):
                    try:
                        adapter._deck = deck_name
                    except Exception:  # noqa: BLE001
                        pass
                self._engine_adapter_sigs[eid] = self._adapter_sig("ygo_engine")
        return persisted

    def _plugin_data_dir(self) -> str:
        try:
            getter = getattr(self.ctx, "get_plugin_data_dir", None)
            if callable(getter):
                d = getter()
                if d:
                    return str(d)
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _adapter_cfg(self, game: str) -> dict:
        cfg = dict(self.bridge_cfg)
        if game == "ygo_engine":
            cfg.update(self.ygo_cfg)
        if game in ("pokemon_pyboy", "mgba_http"):
            data_dir = self._plugin_data_dir()
            if data_dir:
                cfg["data_dir"] = data_dir
        return cfg

    def _adapter_sig(self, game: str) -> str:
        cfg = self._adapter_cfg(game)
        keys = {
            "ygo_engine": ("ygo_host", "ygo_port", "ygo_mode", "ygo_server", "ygo_deck", "ygo_password", "ygo_timeout"),
            "pokemon_pyboy": ("rom",),
            "mgba_http": ("host", "port", "mgba_port", "game_version", "rom", "mgba_window", "mgba_window_scale"),
            "terrablind_http": ("host", "port", "auto_reconnect"),
            "generic_http": ("host", "port", "auto_reconnect"),
        }.get(game, ("host", "port"))
        return repr([(k, cfg.get(k)) for k in keys])

    def _make_backend(self):
        """Build the decision backend per config.

        Backends are optional and only used when auto_decisions is enabled.
        `laya` loads in a background thread (the plugin never downloads/
        installs it; run scripts/install_laya.py manually). `jev` uses the
        cloud client. Default main-LLM mode never touches a backend.
        `kira_provider` reuses a provider the user already registered in
        KiraAI's WebUI (e.g. a newapi relay like futureppo.top): we read its
        provider_config.base_url + api_key and build a systemone JevClient.
        """
        self.backend_name = self.jev_cfg.get("backend", "laya") or "laya"
        if self.backend_name == "laya":
            self.client = LayaBackend(
                model_id=self.laya_cfg["model"],
                subfolder=self.laya_cfg["subfolder"],
                device=self.laya_cfg["device"],
                hf_mirror=self.laya_cfg["hf_mirror"],
                local_model_path=self.laya_cfg["local_model_path"],
            )
            return self.client
        if self.backend_name == "kira_provider":
            self.client = self._make_kira_provider_client()
            return self.client
        self.client = JevClient(
            api_key=self.jev_cfg["api_key"],
            model=self.jev_cfg["model"],
            timeout=self.jev_cfg["request_timeout"],
            base_url=self.jev_cfg.get("base_url", ""),
        )
        return self.client

    def _make_kira_provider_client(self):
        """Build a JevClient that reuses an already-registered KiraAI provider's
        base_url + api_key (e.g. a newapi relay hosting jev-latest as a
        typesafe-systemone model). Falls back to a bare JevClient if the
        provider id is missing or unknown."""
        pid = self.jev_cfg.get("kira_provider_id", "") or ""
        cfg = {}
        if pid:
            try:
                providers = self.ctx.config.get("providers", {}) or {}
                cfg = (providers.get(pid) or {}).get("provider_config", {}) or {}
            except Exception as e:  # noqa: BLE001
                log.warning("read provider %s config failed: %s", pid, e)
        base_url = (cfg.get("base_url") or "").rstrip("/")
        api_key = cfg.get("api_key") or ""
        # JevClient normalises to the full /v1/systemone endpoint itself.
        if not api_key:
            api_key = self.jev_cfg.get("api_key") or os.environ.get("TYPESAFE_API_KEY", "") or ""
        log.info("[kira_game_agent] kira_provider backend: %s -> %s", pid or "(none)", base_url or "(official)")
        return JevClient(
            api_key=api_key,
            model=self.jev_cfg["model"],
            timeout=self.jev_cfg["request_timeout"],
            base_url=base_url or self.jev_cfg.get("base_url", ""),
        )

    def _ready_backend(self):
        """Resolve the decision backend without ever blocking the loop.

        Default main-LLM mode never calls this (engine skips backend work when
        auto decisions are off). When auto mode is on and laya is selected,
        model loading runs in a background thread; if it is not ready the
        engine simply falls back to main-LLM manual play.
        """
        if self.client is None:
            return None
        if self.backend_name == "laya" and isinstance(self.client, LayaBackend):
            if not self.client.is_ready:
                self.client.request_load()
                if self.client.load_error and (
                    self.jev_cfg.get("api_key") or self._env_has_typesafe_key()
                ):
                    log.info("laya 未就绪，回退 Jev")
                    self.client = JevClient(
                        api_key=self.jev_cfg["api_key"],
                        model=self.jev_cfg["model"],
                        timeout=self.jev_cfg["request_timeout"],
                        base_url=self.jev_cfg.get("base_url", ""),
                    )
                    self.backend_name = "jev"
        return self.client

    @staticmethod
    def _env_has_typesafe_key() -> bool:
        import os as _os
        return bool(_os.environ.get("TYPESAFE_API_KEY", "").strip())

    def apply_cfg(self, cfg: dict) -> None:
        """Hot-reload: swap runtime config and re-apply knobs live."""
        old_backend = self.backend_name
        old_laya = dict(getattr(self, "laya_cfg", {}))
        self._cfg = dict(cfg)
        self._read_cfg()
        new_backend = self.jev_cfg.get("backend", "laya") or "laya"
        if new_backend != old_backend or self.client is None:
            self._make_backend()
        elif isinstance(self.client, JevClient):
            if new_backend == "kira_provider" and self.jev_cfg.get("kira_provider_id"):
                self.client = self._make_kira_provider_client()
            else:
                self.client.api_key = self.jev_cfg["api_key"]
                self.client.model = self.jev_cfg["model"]
                self.client.timeout = self.jev_cfg["request_timeout"]
                self.client.base_url = JevClient._normalise_base_url(self.jev_cfg.get("base_url", ""))
        elif hasattr(self.client, "set_model"):
            if old_laya != self.laya_cfg:
                self.client.set_model(
                    model_id=self.laya_cfg["model"],
                    subfolder=self.laya_cfg["subfolder"],
                    device=self.laya_cfg["device"],
                    local_model_path=self.laya_cfg["local_model_path"],
                    hf_mirror=self.laya_cfg["hf_mirror"],
                )
        if self.notify:
            self.notify.min_interval = self.notify_cfg["min_interval"]
            # Wake notices + ride-along pictures only ever go to the playing
            # session; the extra list is for summary injection (hitchhike) only.
            self.notify.extra_sids = []
        merged = dict(self.jev_cfg)
        merged["game_instructions"] = self.playbook_cfg["game_instructions"]
        merged["manual_prompt_interval"] = self.bridge_cfg["manual_prompt_interval"]
        for eid, eng in list(self.engines.items()):
            eng.client = self.client
            eng._backend_checked_at = 0.0
            eng.apply_cfg({**merged, "auto_decision": self._auto_enabled(eng.game)})
            eng.strategy_stages = self._strategy_stages_for(eng.game)
            eng.advisory = self._advisory_emit if self.jev_cfg.get("strategy_advisory", True) else None
            eng.set_playbook(self._playbook_for(eng.game))
            sig = self._adapter_sig(eng.game)
            if self._engine_adapter_sigs.get(eid) != sig:
                new_adapter = create_adapter(eng.game, self._adapter_cfg(eng.game))
                if new_adapter is not None:
                    eng.swap_adapter(new_adapter)
                    self._engine_adapter_sigs[eid] = sig

    def _playbook_for(self, game: str) -> str:
        return str(self.playbook_cfg["per_game_playbook"].get(game, ""))

    def _tools_for(self, game: str) -> list:
        """Cached per-game tool instances (identical schemas, no rebuild)."""
        if game not in self._game_tool_cache:
            self._game_tool_cache[game] = build_tools_for(game, self)
        return self._game_tool_cache[game]

    # ---- lifecycle ----------------------------------------------------

    # ---- 233 preset legality auto-check ---------------------------------

    def _ensure_preset_check_task(self) -> None:
        if self._preset_task is not None and not self._preset_task.done():
            return
        try:
            if not self.ygo_installer._run_script_path().exists():
                return
            loop = asyncio.get_running_loop()
        except Exception:  # noqa: BLE001
            return
        self._preset_task = loop.create_task(self._preset_check_loop())

    async def _preset_check_loop(self) -> None:
        while True:
            try:
                await self._maybe_auto_preset_check()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("preset check loop error: %s", e)
            await asyncio.sleep(6 * 3600)

    async def _maybe_auto_preset_check(self):
        if not self.ygo_installer._run_script_path().exists():
            return None
        if not (self.ygo_installer.dir / "windbot-src" / "Decks").is_dir():
            return None
        return await self.run_preset_check(only_if_due=True)

    async def run_preset_check(self, server: str = "", only_if_due: bool = False):
        if not self.ygo_installer._run_script_path().exists():
            return {"ok": False, "error": "YGO 桥尚未安装（先 op=install_bridge）"}
        if self._preset_lock is None:
            self._preset_lock = asyncio.Lock()
        async with self._preset_lock:
            if only_if_due and not ygo_preset_check.is_due(self.ygo_installer.dir):
                return None
            res = await asyncio.to_thread(
                ygo_preset_check.check_presets,
                self.ygo_installer.dir,
                server or self.ygo_cfg.get("ygo_server") or ygo_preset_check.DEFAULT_SERVER,
            )
        try:
            from .ygo_ops import set_preset_state_path
            set_preset_state_path(ygo_preset_check.cache_path(self.ygo_installer.dir))
        except Exception:  # noqa: BLE001
            pass
        if res.get("ok"):
            logger.info("[preset-check] legal=%d removed=%d restored=%s deleted=%s",
                        len(res.get("legal") or []), len(res.get("removed") or []),
                        res.get("restored") or [], res.get("deleted") or [])
        else:
            logger.warning("[preset-check] failed: %s", res.get("error"))
        return res

    async def initialize(self) -> None:
        self.client = self._make_backend()
        self.gate = DecisionGate(
            low_risk_threshold=self.jev_cfg["low_risk_threshold"],
            high_risk_threshold=self.jev_cfg["high_risk_threshold"],
            use_baseline=self.jev_cfg["use_baseline"],
        )
        self.notify = NotifyRouter(
            send=self._send_notice,          # wake channel: notice -> main LLM
            chat_send=self._send_chat,       # chat channel: direct to user (no LLM wake)
            min_interval=self.notify_cfg["min_interval"],
            extra_sids=[],                   # wake/ride-along: playing session only
            default_session=True,
        )
        self.notify.start()
        # Escalation: low-confidence auto decisions -> wake the main LLM.
        self.escalator = Escalator(
            emit=self._escalate_emit,
            high_risk_threshold=self.jev_cfg["high_risk_threshold"],
            cooldown=120.0,
        )
        # NOTE: no automatic laya install/download. Users who want the
        # optional auto backend install it explicitly via scripts/install_laya.py.
        logger.info("[kira_game_agent] ready (default mode: main LLM manual)")
        self._ensure_preset_check_task()

    async def terminate(self) -> None:
        if self._preset_task is not None:
            self._preset_task.cancel()
            try:
                await self._preset_task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                pass
            self._preset_task = None
        for eng in list(self.engines.values()):
            await eng.stop()
        self.engines.clear()
        self._engine_adapter_sigs.clear()
        try:
            self.ygo_installer.stop_bridge()
        except Exception as e:  # noqa: BLE001
            log.warning("stop ygo bridge failed: %s", e)
        if self.notify:
            await self.notify.stop()
        logger.info("[kira_game_agent] terminated")

    # ---- engine lifecycle ------------------------------------------------

    def _strategy_stages_for(self, game: str) -> set:
        """Configured stage set for the game, falling back to the defaults."""
        custom = (self.strategy_cfg.get("enabled_stages") or {}).get(game)
        if isinstance(custom, list) and custom:
            return set(custom)
        return STRATEGY_STAGES.get(game, set())

    def _get_or_create_engine(self, sid: str, game: str) -> Optional[DecisionEngine]:
        eid = _engine_id(sid, game)
        if eid in self.engines:
            return self.engines[eid]
        if self.client is None or self.gate is None:
            return None
        adapter = create_adapter(game, self._adapter_cfg(game))
        if adapter is None:
            return None
        eng = DecisionEngine(
            adapter=adapter,
            client=self.client,
            gate=self.gate,
            decision_hz=self.jev_cfg["decision_hz"],
            intent_ttl=self.jev_cfg["intent_ttl"],
            game_instructions=self.playbook_cfg["game_instructions"],
            temperature=self.jev_cfg["temperature"],
            goal_floor=self.jev_cfg["goal_floor"],
            on_event=lambda kind, payload, _eid=eid: self._on_engine_event(_eid, kind, payload),
            game=game,
            sid=sid,
            escalator=self.escalator,
            backend_resolver=self._ready_backend,
            strategy_advisory=self.jev_cfg.get("strategy_advisory", True),
            advisory=self._advisory_emit if self.jev_cfg.get("strategy_advisory", True) else None,
            consult_ask_jev=self.jev_cfg.get("consult_ask_jev", True),
            consult_threshold=self.jev_cfg.get("consult_threshold", 0.6),
            strategy_stages=self._strategy_stages_for(game),
            strategy_interval_rounds=int(self.jev_cfg.get("strategy_interval_rounds", 8) or 0),
            auto_decision=self._auto_enabled(game),
            manual_prompt_interval=self.bridge_cfg.get("manual_prompt_interval", 3.0),
        )
        eng.game = game
        eng.sid = sid
        self.engines[eid] = eng
        self._engine_adapter_sigs[eid] = self._adapter_sig(game)
        self.sessions.bind(sid, eid)
        return eng

    def _default_engine(self, sid: str, game: str = "") -> Optional[DecisionEngine]:
        if game:
            return self.engines.get(_engine_id(sid, game))
        eid = self.sessions.default_engine(sid)
        return self.engines.get(eid) if eid else None

    @staticmethod
    def _engine_active(eng) -> bool:
        """True while a game is actually in progress (not idle / ended / stopped).

        When no game is active the whole game-state machine disappears: no
        summary injection anywhere, no wake notices, no ride-along pictures.
        """
        if eng is None:
            return False
        try:
            stage = str(eng.stage() or "").strip().lower()
        except Exception:  # noqa: BLE001
            return False
        return stage not in ("", "idle", "ended", "stopped")

    def _summary_sessions(self, eid: str) -> list[str]:
        """Sessions that get this engine's state *summary* injected (env info).

        The switch (default on) keeps the summary in the playing session only;
        the extra list adds other sessions that should also be able to 'see'
        the game context. Wake notices and ride-along pictures are NOT routed
        by this list — they always stay in the playing session.
        """
        targets: list[str] = []
        if self.notify_cfg.get("origin_only", True):
            targets.extend(self.sessions.sids_for(eid))
        else:
            targets.extend(self._known_sids.keys())
            targets.extend(self.sessions.sids_for(eid))
        for sid in self.notify_cfg.get("extra_sids", []) or []:
            if sid not in targets:
                targets.append(sid)
        out: list[str] = []
        for sid in targets:
            if sid and sid not in out:
                out.append(sid)
        return out

    def _engines_for_summary(self, sid: str) -> list[tuple[str, DecisionEngine]]:
        """Active engines whose summary should be injected into this session."""
        out: list[tuple[str, DecisionEngine]] = []
        seen: set[str] = set()
        for eid in self.sessions.engines_for(sid):
            eng = self.engines.get(eid)
            if eng is not None and eid not in seen and self._engine_active(eng):
                out.append((eid, eng))
                seen.add(eid)
        for eid, eng in self.engines.items():
            if eid in seen or not self._engine_active(eng):
                continue
            if sid in self._summary_sessions(eid):
                out.append((eid, eng))
                seen.add(eid)
        return out

    async def _stop_engine(self, eid: str) -> None:
        eng = self.engines.pop(eid, None)
        if eng is None:
            return
        await eng.stop()
        self.sessions.unbind_engine(eid)

    # ---- notifications -------------------------------------------------

    def _on_engine_event(self, eid: str, kind: str, payload: dict) -> None:
        eng = self.engines.get(eid)
        payload = dict(payload or {})
        if eng is not None and eng.game:
            payload.setdefault("game", eng.game)
        self._events.append({"engine": eid, "kind": kind, "payload": payload, "at": time.time()})
        if len(self._events) > 500:
            self._events = self._events[-500:]
        if not self.notify_cfg["enabled"] or self.notify is None:
            return
        text = self._event_text(kind, payload, eid)
        if not text:
            return
        bound = self.sessions.sids_for(eid)
        dedupe = ""
        if kind == "need_input":
            dedupe = str(payload.get("fingerprint", ""))[:120]
        elif kind == "room_update":
            dedupe = str(payload.get("text", ""))[:80]
        # Wake channel: notice to the main LLM (drives the manual play loop).
        self.notify.enqueue(eid, kind, text, bound, dedupe_key=dedupe)
        # Chat channel: user-facing ride-along picture. When notify_screenshot
        # is on, the current picture is sent straight to chat as a BARE image
        # (no text) — the LLM is NOT woken for it (no extra notice/turn).
        # Throttled per (sid, kind) by min_interval (dedupe_key empty).
        if self.notify_cfg.get("notify_screenshot") and kind in ("need_input", "goal_done"):
            game = str(payload.get("game") or (getattr(eng, "game", "") if eng else ""))
            image = lambda _eid=eid, _game=game: self._capture_screenshot_sync(_eid, _game, 2)
            self.notify.enqueue(eid, kind, "", bound, dedupe_key="",
                                image=image, channel="chat")

    def _event_text(self, kind: str, payload: dict, eid: str = "") -> str:
        if kind == "room_update":
            return str(payload.get("text", ""))
        if kind == "need_input":
            eng = self.engines.get(eid)
            game = str(payload.get("game") or (getattr(eng, "game", "") if eng else ""))
            snap = getattr(eng, "cached_snapshot", None) if eng is not None else None
            summary = ""
            if eng is not None and snap:
                try:
                    summary = self._compact_summary(eng, snap, with_hint=(game != "ygo_engine"))
                except Exception:  # noqa: BLE001
                    summary = ""
            if game == "ygo_engine":
                opt_text = ""
                if eng is not None and snap:
                    try:
                        from .ygo_ops import describe_option, options_map
                        opts = options_map(snap.get("game") or {})
                        lines = [describe_option(str(oid), a, with_effect=False)
                                 for oid, a in list(opts.items())[:10]]
                        if lines:
                            more = f" …共{len(opts)}项" if len(opts) > len(lines) else ""
                            opt_text = "\n合法选项：" + "；".join(lines) + more
                    except Exception:  # noqa: BLE001
                        opt_text = ""
                if summary:
                    head = f"🎮 游戏王轮到你决策：{payload.get('reason', '轮到你')}。{summary}{opt_text}\n"
                else:
                    head = (f"🎮 游戏王轮到你决策：{payload.get('reason', '轮到你')}，"
                            f"当前 {payload.get('options', '?')} 个合法选项。{opt_text}\n")
                return (head +
                        "可直接 op=act option=编号；同一回合可连续 op=act，或 op=chain options=编号1,编号2 连打"
                        "（返回新状态+新选项，不必等下一次提醒）。详情 op=state（可加 screenshot=true 发当前画面）。")
            label = "宝可梦 绿宝石" if game == "mgba_http" else (
                "宝可梦" if game == "pokemon_pyboy" else (game or "游戏"))
            return (f"🎮 {label} 需要你的操作。{summary}\n"
                    "用 game_inspect(scope=state) 查看完整状态（可加 screenshot=true 发当前画面），"
                    "game_direct(kind=command, action=...) 或 game_command 执行动作（返回最新状态，可连续操作），"
                    "或 game_chain 连招。")
        if kind == "action":
            if payload.get("ok") is False:
                game = str(payload.get("game") or "")
                hint = ("请用 game_ygo_duel op=state 查看最新合法选项后再操作。"
                        if game == "ygo_engine" else "请用 game_inspect(scope=state) 查看最新状态后再操作。")
                return (f"⚠️ 游戏操作被引擎拒绝：{payload.get('action', '?')}。{hint}")
            if payload.get("quiet"):
                return ""  # duel actions stay in the tool transcript, not chat
            return f"🎮 游戏 Agent：执行了 {payload.get('action', '?')}"
        if kind == "danger":
            return f"⚠️ 游戏 Agent：危险等级上升（{payload.get('level', '?')}）"
        if kind == "goal_done":
            return f"✅ 游戏 Agent：目标完成 —— {payload.get('goal', '?')}"
        if kind == "stuck":
            return "🔄 游戏 Agent：检测到卡住，正在调整策略"
        if kind in ("strategy_consult", "strategy_gate", "strategy_skipped",
                    "stage", "stage_change"):
            return ""
        return ""

    async def _send_chat(self, sid: str, text: str = "", image: Optional[str] = None) -> None:
        """Chat-channel broadcast: a bare picture sent straight to the chat
        adapter via send_message_chain (no text — the bot says what it wants
        in its own reply). The main LLM is NOT woken by this path."""
        elems: list[Any] = []
        if image:
            img = self._image_element(image)
            if img is not None:
                elems.append(img)
        if not elems:
            return
        sender = getattr(self.ctx, "send_message_chain", None)
        if not callable(sender):
            log.warning("send_message_chain unavailable; cannot deliver chat broadcast")
            return
        try:
            res = sender(sid, MessageChain(elems))
            if asyncio.iscoroutine(res):
                res = await res
            if getattr(res, "ok", True) is False:
                log.warning("chat broadcast not ok: %s", getattr(res, "err", ""))
        except Exception as e:  # noqa: BLE001
            log.warning("chat broadcast failed: %s", e)

    async def _send_notice(self, sid: str, text: str, image: Optional[str] = None) -> None:
        """Wake-channel: publish a notice so the main LLM takes a turn.

        KiraAI notice events are LLM-facing (they trigger a turn but are not
        echoed to the IM adapter), so user-facing pictures go through the
        chat channel (`_send_chat` / send_message_chain) instead. When an
        image is passed here (e.g. a direct caller) it is sent to chat first.
        """
        elems: list[Any] = [Text(text)]
        if image:
            await self._send_chat(sid, "", image=image)
        await self.ctx.publish_notice(sid, MessageChain(elems), is_mentioned=True)

    # ---- screenshots (chat + WebUI live view) ---------------------------

    @staticmethod
    def _image_element(path: str):
        """Build a KiraAI Image element for a local PNG (None when unavailable)."""
        try:
            from core.chat.message_elements import Image
            return Image(image=str(path), mime="image/png", name=Path(path).name)
        except Exception:  # noqa: BLE001
            return None

    def _shot_dir(self) -> Path:
        base = self._plugin_data_dir()
        root = Path(base) if base else (Path.home() / ".kira_game_agent")
        d = root / "shots"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:  # noqa: BLE001
            pass
        return d

    def _shot_path(self, game: str, prefix: str = "shot") -> Path:
        import uuid
        stamp = time.strftime("%Y%m%d-%H%M%S")
        safe = "".join(ch for ch in (game or "game") if ch.isalnum() or ch in "-_") or "game"
        return self._shot_dir() / f"{prefix}_{safe}_{stamp}-{uuid.uuid4().hex[:8]}.png"

    def _prune_shots(self, keep: int = 40) -> None:
        try:
            files = sorted(self._shot_dir().glob("shot_*.png"), key=lambda p: p.stat().st_mtime)
            for p in files[:-keep] if len(files) > keep else []:
                try:
                    p.unlink()
                except OSError:
                    pass
        except Exception:  # noqa: BLE001
            pass

    def _capture_screenshot_sync(self, eid: str, game: str = "", scale: int = 2) -> Optional[str]:
        """Grab one picture of the engine's current game (PNG path or None)."""
        eng = self.engines.get(eid)
        if eng is None:
            return None
        g = game or getattr(eng, "game", "") or ""
        try:
            if g == "mgba_http":
                adapter = eng.adapter
                path = self._shot_path(g, "shot")
                if adapter is not None and hasattr(adapter, "screenshot_png"):
                    ok = adapter.screenshot_png(str(path), scale=scale)
                    if ok and path.exists():
                        self._prune_shots()
                        return str(path)
                return None
            if g == "ygo_engine":
                adapter = eng.adapter
                snap = getattr(eng, "cached_snapshot", None) or {}
                if adapter is not None:
                    try:
                        if hasattr(adapter, "get_cached_state"):
                            snap = adapter.get_cached_state(1.5) or snap
                        elif not snap:
                            snap = adapter.get_state() or {}
                    except Exception:  # noqa: BLE001
                        pass
                if isinstance(snap, dict) and snap:
                    eng.cached_snapshot = snap
                if not isinstance(snap, dict) or not snap:
                    return None
                png = shots.render_ygo_board(snap)
                path = self._shot_path(g, "shot")
                path.write_bytes(png)
                self._prune_shots()
                return str(path)
        except Exception as e:  # noqa: BLE001
            log.warning("capture screenshot failed (%s): %s", g, e)
        return None

    async def _send_screenshot(self, sid: str, path: str) -> bool:
        """Send a bare PNG to the chat session as a real Image message.

        Uses `ctx.send_message_chain` (direct adapter delivery). A notice event
        cannot be used as a fallback: it only wakes the LLM, the user would
        never see the image. No caption is attached — the bot says whatever it
        wants in its own reply.
        """
        img = self._image_element(path)
        if img is None:
            return False
        chain = MessageChain([img])
        sender = getattr(self.ctx, "send_message_chain", None)
        if not callable(sender):
            log.warning("send_message_chain unavailable; cannot deliver screenshot to chat")
            return False
        try:
            res = sender(sid, chain)
            if asyncio.iscoroutine(res):
                res = await res
            if getattr(res, "ok", True) is False:
                log.warning("send_message_chain returned not ok: %s", getattr(res, "err", ""))
                return False
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("send_message_chain failed: %s", e)
            return False

    def _escalate_emit(self, sid: str, game: str, reason: str) -> None:
        """Auto backend hesitated -> wake the main LLM for a decision."""
        if game == "ygo_engine":
            text = (f"（系统提示）当前对局需要你决策：{reason}。"
                    "你可以用 game_ygo_duel op=state 看局面、op=act option=编号 直接操作，"
                    "或 game_direct(kind=goal) 定打法；也可以直接回复用户。")
        else:
            text = (f"（系统提示）当前游戏需要你决策：{reason}。"
                    "你可以用 game_inspect(scope=state) 看状态、"
                    "game_direct(kind=goal) 定打法，或 game_direct(kind=command) 直接操作。")
        try:
            asyncio.create_task(self._send_notice(sid, text))
        except Exception as e:  # noqa: BLE001
            log.warning("escalate emit task failed: %s", e)

    def _advisory_emit(self, sid: str, stage: str, snapshot: dict) -> None:
        """Main-LLM strategic consult on a key stage entry. Sends a synthetic
        message that (a) IS mentioned -> triggers a real LLM decision round,
        and (b) carries the current game situation so the LLM can decide &
        set a goal (game_set_goal) / act (game_command) with real knowledge,
        and the user can weigh in. This is the 'key decisions -> main LLM +
        real user interaction' hook."""
        summary = self._compact_summary_from_snapshot(stage, snapshot)
        template = self.strategy_cfg.get("ask_templates") or (
            "（系统提示）游戏进入关键阶段【{stage}】。当前局面：{summary}\n"
            "请制定本次战术目标（可回应如『主打进攻/先防守拉资源/优先躲』），或直接用 game_set_goal 设定目标。"
        )
        text = template.replace("{stage}", stage).replace("{summary}", summary)
        try:
            self._events.append({
                "kind": "strategy_consult", "engine": "any",
                "payload": {"stage": stage, "summary": summary},
                "at": time.time(),
            })
            if len(self._events) > 500:
                self._events = self._events[-500:]
            asyncio.create_task(self._send_notice(sid, text))
        except Exception as e:  # noqa: BLE001
            log.warning("advisory emit task failed: %s", e)

    def _compact_summary_from_snapshot(self, stage: str, snap: dict) -> str:
        if isinstance(snap.get("game"), dict) and (
            "legal_actions" in snap["game"] or "my_lp" in snap["game"]
        ):
            from .ygo_ops import PHASE_ZH, game_of, options_map
            g = game_of(snap)
            phase = PHASE_ZH.get(str(g.get("phase")), str(g.get("phase", "?")))
            return (f"阶段={stage} LP我{g.get('my_lp', '?')}/敌{g.get('op_lp', '?')} "
                    f"回合{g.get('turn', '?')} {phase} "
                    f"{'我方行动' if g.get('is_my_turn') else '对手行动'} "
                    f"手牌{len(g.get('hand', []))} 场上{len(g.get('field_my', []))}/{len(g.get('field_op', []))} "
                    f"合法选项{len(options_map(g))}个")
        parts = [f"阶段={stage}"]
        player = snap.get("player")
        if isinstance(player, dict):
            hp = player.get("hp_percent")
            if hp is not None:
                parts.append(f"血={hp}%")
            else:
                bits = []
                if player.get("cell"):
                    bits.append(f"位置{player['cell'][0]},{player['cell'][1]}")
                if player.get("facing"):
                    bits.append(f"朝{player['facing']}")
                if player.get("money") is not None:
                    bits.append(f"钱{player['money']}")
                party = player.get("party")
                if isinstance(party, list) and party:
                    bits.append(f"队伍{len(party)}只")
                if bits:
                    parts.append(" ".join(bits))
        world = snap.get("world")
        if isinstance(world, dict):
            m = world.get("map")
            if m:
                parts.append(f"地图={m}")
        dialog = (snap.get("dialog") or "").strip()
        if dialog and (snap.get("dialog_active") or snap.get("battle_active")):
            parts.append(f"文本=\"{dialog[:50]}\"")
        battle = snap.get("battle")
        if isinstance(battle, dict) and battle.get("active"):
            me = battle.get("player") or {}
            en = battle.get("enemy") or {}
            parts.append(f"战斗我{me.get('species','?')} {me.get('hp','?')}/{me.get('max_hp','?')} 敌{en.get('species','?')} {en.get('hp','?')}/{en.get('max_hp','?')}")
        game = snap.get("game")
        if isinstance(game, dict):
            if game.get("opponent"):
                parts.append(f"对手={game['opponent']}")
            if game.get("turn") is not None:
                parts.append(f"回合={game['turn']}")
            lp = game.get("my_lp")
            if lp is not None:
                parts.append(f"LP={lp}")
            ph = game.get("phase")
            if ph:
                parts.append(f"阶段={ph}")
            legal = game.get("legal_actions")
            if legal:
                parts.append(f"合法动作({len(legal)}): " + ", ".join(str(a) for a in legal[:8]))
        return " ".join(parts)

    # ---- tools ------------------------------------------------------------

    @register.tool(
        name="game_play",
        description="开始自己玩指定游戏（本会话独立实例，可多游戏并行；也可和用户一起玩/对战）。",
        params={
            "type": "object",
            "properties": {
                "game": {
                    "type": "string",
                    "description": "游戏标识：pokemon_pyboy / mgba_http / ygo_engine / terrablind_http / generic_http",
                },
                "goal": {"type": "string", "description": "目标，如 'beat the first gym' / 'win the duel'"},
            },
            "required": ["game"],
        },
    )
    async def game_play(self, event: KiraMessageBatchEvent, game: str, goal: str = "") -> str:
        sid = event.sid
        if game == "none":
            return "请指定游戏（pokemon_pyboy / mgba_http / ygo_engine / terrablind_http / generic_http）"
        eng = self._get_or_create_engine(sid, game)
        if eng is None:
            return f"无法创建引擎：{game}（检查适配器/配置）"
        ok = await asyncio.to_thread(eng.adapter.start)
        if not ok:
            detail = str(getattr(eng.adapter, "last_error", "") or "")
            await self._stop_engine(_engine_id(sid, game))
            if game == "ygo_engine":
                return ("YGO 桥未连接。你可以用 game_ygo op=install_bridge 自动下载安装并启动"
                        "真实引擎桥（ProjectIgnis/windbot + .NET 8，首次约几分钟），"
                        "或手动启动桥后再试。（默认公共服为 s1.ygo233.com:233，可在配置页改）")
            if game == "pokemon_pyboy":
                return ("宝可梦 PyBoy 启动失败：" + (detail or "未知原因")
                        + "\n请检查：1) 配置页『PyBoy ROM 路径』指向合法 .gb 红/蓝/黄 ROM；"
                        "2) 已安装 pyboy 2.x（pip install pyboy）；3) ROM 可读且完整。")
            if game == "mgba_http":
                return ("宝可梦绿宝石（mGBA）启动失败：" + (detail or "未知原因")
                        + "\n请检查：1) 配置页『GBA ROM 路径』指向合法绿宝石 .gba；"
                        "2) libmgba-dev 与 gcc 可用（Alpine 可运行 scripts/install_mgba_bridge.sh 自动安装/编译 helper）；"
                        "3) 端口（默认 9999）未被占用。")
            return f"游戏桥连接失败（{game}）：{detail or '目标不可达'}。请检查模拟器/引擎/mod 是否运行。"
        eng.set_playbook(self._playbook_for(game))
        if goal:
            eng.set_goal(goal)
        await eng.start()
        auto = self._auto_enabled(game) and eng._decision_enabled()
        mode_text = "自动决策（Jev/laya）" if auto else "主 LLM 手动模式"
        if game == "ygo_engine":
            return ("YGO 引擎已就绪（" + mode_text + "）。完整流程："
                    "game_ygo op=decks 看卡组 / op=find_cards 查卡 / op=build_deck 组卡（支持 .ydk、卡密、卡名）→ "
                    "host 建房（指定 room，留空自动命名；默认服务器 s1.ygo233.com:233）或 join 进房（留空随机匹配）→ "
                    "ready → 房主 start；对局用 game_ygo_duel op=state 看局面、op=act option=编号 操作、op=chain 连打。"
                    "想发当前棋盘时用 game_ygo_duel op=state screenshot=true。"
                    + (f" 当前目标：{goal}" if goal else ""))
        if game == "mgba_http":
            return ("宝可梦绿宝石（mGBA 模拟器）已就绪（" + mode_text + "）。"
                    "先 game_inspect(scope=state) 看当前对话文本/位置/局部地图/可走方向/队伍/招式/战斗状态；"
                    "game_direct(kind=command, action=confirm|cancel|menu|move_up|move_down|move_left|move_right|wait) 操作，"
                    "或 game_chain 连招。想发当前画面时用 game_inspect(scope=state, screenshot=true)。"
                    "每步动作后会有需要操作的提示。"
                    + (f" 当前目标：{goal}" if goal else ""))
        if game == "pokemon_pyboy":
            return ("宝可梦 Gen1（旧 PyBoy 适配器）已就绪（" + mode_text + "）。"
                    "推荐改用 mgba_http + 绿宝石 GBA ROM；用 game_inspect(scope=state) 查看状态。"
                    + (f" 当前目标：{goal}" if goal else ""))
        return f"已开始游玩 {game}（{mode_text}）" + (f"，目标：{goal}" if goal else "") + "。可用 game_state 查看实时情况。"

    @register.tool(
        name="game_state",
        description="查询指定游戏（默认本会话最近启动的）的实时状态摘要。想知道局面/进度时调用。",
        params={
            "type": "object",
            "properties": {
                "game": {"type": "string", "description": "可选：游戏标识，不传用本会话默认引擎"},
            },
            "required": [],
        },
    )
    async def game_state(self, event: KiraMessageBatchEvent, game: str = "") -> str:
        eng = self._default_engine(event.sid, game)
        if eng is None or eng.adapter is None:
            return "本会话还没有运行中的游戏。先 game_play 开始一个。"
        if eng.game == "ygo_engine":
            snap = (
                getattr(eng, "cached_snapshot", None)
                or getattr(eng.adapter, "cached_snapshot", None)
                or {}
            )
            if not snap:
                snap = await asyncio.to_thread(eng.adapter.get_state)
            if not snap or not snap.get("game"):
                return ("YGO 尚未进入对局。完整流程：game_ygo op=decks → host/join → ready → start；"
                        "对局内用 game_ygo_duel op=state/act。")
            if eng is not None:
                eng.note_seen(snap)
            from .ygo_ops import format_duel_state
            return format_duel_state(snap, stage=eng.stage(), goal=eng.goal,
                                     max_options=30, with_effects=True, effect_limit=90)
        snap = await self._settle_state(eng)
        if not snap:
            return "暂时拿不到游戏状态（桥可能未连接/模拟器未运行）。"
        eng.note_seen(snap)
        parts = [
            f"游戏: {eng.game}",
            f"运行: {'是' if eng.running else '否'}",
            f"模式: {'自动决策' if eng.auto_decision else '主 LLM 手动'}",
            f"目标: {eng.goal or '未设置'}",
        ]
        if eng.game == "mgba_http":
            parts.append("操作: confirm=A 确认/对话，cancel=B 返回，menu=START 菜单，方向键移动/选菜单；战斗文本结束后按 confirm 进入 FIGHT，方向键选招式后 confirm。")
        player = snap.get("player")
        if isinstance(player, dict):
            bits = []
            if player.get("cell") is not None:
                bits.append(f"位置={player.get('cell')}")
            if player.get("facing"):
                bits.append(f"朝向={player.get('facing')}")
            if player.get("badges") is not None:
                bits.append(f"徽章={player.get('badges')}")
            if player.get("money") is not None:
                bits.append(f"金钱={player.get('money')}")
            if bits:
                parts.append("玩家: " + " ".join(bits))
            party = player.get("party")
            if isinstance(party, list) and party:
                lines = []
                for i, mon in enumerate(party[:6], 1):
                    if isinstance(mon, dict):
                        move_bits = []
                        for mv in (mon.get("moves") or [])[:4]:
                            if isinstance(mv, dict):
                                move_bits.append(f"{mv.get('name', '?')} {mv.get('pp', '?')}")
                        lines.append(
                            f"#{i} {mon.get('species')} Lv{mon.get('level')} "
                            f"HP {mon.get('hp')}/{mon.get('max_hp')} 状态{mon.get('status', 0)}"
                            + (f" 招式[{', '.join(move_bits)}]" if move_bits else "")
                        )
                if lines:
                    parts.append("队伍:\n" + "\n".join(lines))
        world = snap.get("world")
        if isinstance(world, dict):
            bits = []
            for k in ("location", "name"):
                if world.get(k):
                    bits.append(f"{k}={world[k]}")
            if world.get("map"):
                bits.append(f"map={world['map']}")
            if world.get("layout_id") is not None:
                bits.append(f"layout={world['layout_id']}")
            if world.get("region") is not None:
                bits.append(f"region={world['region']}")
            if world.get("walkable"):
                bits.append("可走=" + ",".join(k for k, v in world["walkable"].items() if v))
            if bits:
                parts.append("世界: " + " ".join(bits))
            if world.get("local_map"):
                parts.append("局部地图(5x5, @=我 .=可走 #=阻挡):\n" + "\n".join(world["local_map"]))
            if world.get("warps"):
                ws = [f"({w.get('x')},{w.get('y')})->{w.get('map_group')}-{w.get('map_num')}"
                      for w in world["warps"][:6] if isinstance(w, dict)]
                if ws:
                    parts.append("传送点: " + ", ".join(ws))
        battle = snap.get("battle")
        if isinstance(battle, dict) and battle.get("active"):
            me = battle.get("player") or {}
            en = battle.get("enemy") or {}
            parts.append(
                "战斗: " + json.dumps({
                    "我方": {k: me.get(k) for k in ("species", "level", "hp", "max_hp", "status", "moves", "pp")},
                    "敌方": {k: en.get(k) for k in ("species", "level", "hp", "max_hp", "status", "moves")},
                    "move_cursor": battle.get("move_cursor", 0),
                    "is_trainer": bool(battle.get("is_trainer")),
                }, ensure_ascii=False)[:700]
            )
        elif snap.get("battle_active"):
            parts.append("战斗: 进行中")
        menu = snap.get("menu")
        if isinstance(menu, dict) and menu:
            if menu.get("open") and menu.get("cursor") is None and menu.get("move_index") is None:
                parts.append("菜单: 开（START 菜单）")
            else:
                parts.append("菜单: " + json.dumps(menu, ensure_ascii=False))
        dialog = (snap.get("dialog") or "").strip()
        if dialog and (snap.get("dialog_active") or snap.get("battle_active")):
            parts.append(f"当前文本: {dialog[:350]}")
        if snap.get("dialog_active") is not None:
            parts.append(f"对话框: {'开' if snap.get('dialog_active') else '关'}")
        bag = (player or {}).get("bag") if isinstance(player, dict) else None
        if bag:
            parts.append("背包: " + ", ".join(f"{b.get('name')}x{b.get('qty')}" for b in bag[:12]))
        if snap.get("entities"):
            ents = []
            for e in snap["entities"][:5]:
                if isinstance(e, dict):
                    cell = e.get("cell") or [0, 0]
                    ents.append(f"#{e.get('local_id', '?')}@({cell[0]},{cell[1]})"
                                + (f"朝{e.get('facing')}" if e.get("facing") else ""))
            parts.append(f"附近实体: {len(snap['entities'])} 个" + (" [" + ", ".join(ents) + "]" if ents else ""))
        recent = eng.recent_decisions[-3:]
        if recent:
            parts.append("最近决策: " + "; ".join(str(d.get("action") or d.get("goal")) for d in recent))
        return "\n".join(parts)

    @register.tool(
        name="game_command",
        description="手动执行一个游戏操作原语（confirm/cancel/menu/move_up/move_down/move_left/move_right/wait 或游戏特有动作）。想直接改操作时调用；执行后返回新状态摘要，可在同一回合继续操作。",
        params={
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "要执行的动作"},
                "frames": {"type": "integer", "description": "按住帧数（不传则方向键 16、其它 8）"},
                "game": {"type": "string", "description": "可选：游戏标识，不传用本会话默认引擎"},
            },
            "required": ["action"],
        },
    )
    async def game_command(self, event: KiraMessageBatchEvent, action: str, frames: int = 0, game: str = "") -> str:
        eng = self._default_engine(event.sid, game)
        if eng is None or eng.adapter is None:
            return "本会话没有运行中的游戏。"
        if eng.game == "ygo_engine":
            return await self._ygo_duel_op(event, "act", option=action, action=action)
        use_frames = int(frames or self._default_frames(action))
        ok = await asyncio.to_thread(eng.adapter.act, [{"action": action, "frames": use_frames}])
        if ok:
            eng.record_manual(f"{action}x{use_frames}")
            eng.wake()
        snap = await self._settle_state(eng)
        if snap:
            eng.note_seen(snap)
            summary = self._compact_summary(eng, snap)
            if ok:
                return f"已执行 {action}（{use_frames} 帧）。当前状态：{summary}"
            return f"执行 {action} 失败。当前状态：{summary}"
        return f"已执行 {action}（{use_frames} 帧）" if ok else f"执行 {action} 失败"

    @staticmethod
    def _default_frames(action: str) -> int:
        """Gen3: a direction press may first turn (4-8 frames) and then walk
        one tile (~16 frames), so direction keys get a longer default hold
        than confirm/cancel (8 frames)."""
        return 16 if str(action) in ("move_up", "move_down", "move_left", "move_right") else 8

    async def _settle_state(self, eng, timeout: float = 1.5, quiet: float = 0.2):
        """Poll the adapter until the input fingerprint stops changing.

        Dialog text prints character by character and HP bars animate; reading
        the state immediately after an action would return a transient frame
        that differs from what the engine later sees as "stable" (causing a
        spurious extra wake). Waiting for the fingerprint to hold still also
        gives the main LLM a complete, useful state summary in the tool
        result. Only the Pokémon adapters have such transient frames; other
        games just return one fresh snapshot.
        """
        if getattr(eng, "game", "") not in ("mgba_http", "pokemon_pyboy"):
            try:
                return await asyncio.to_thread(eng.adapter.get_state) or None
            except Exception:  # noqa: BLE001
                return None
        deadline = time.monotonic() + max(0.05, timeout)
        prev = ""
        same_since = 0.0
        snap = None
        none_count = 0
        while True:
            try:
                snap = await asyncio.to_thread(eng.adapter.get_state) or None
            except Exception:  # noqa: BLE001
                snap = None
            now = time.monotonic()
            if snap:
                none_count = 0
                try:
                    fp = eng._input_fingerprint(snap)
                except Exception:  # noqa: BLE001
                    fp = ""
                if fp and fp == prev:
                    if now - same_since >= quiet:
                        return snap
                else:
                    prev = fp
                    same_since = now
            else:
                none_count += 1
                if none_count >= 3:
                    return None
            if now >= deadline:
                return snap
            await asyncio.sleep(0.06)

    @register.tool(
        name="game_set_goal",
        description="热修改当前游戏目标（下一决策周期生效）。想改变打法/目标时调用。",
        params={
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "新目标描述"},
                "game": {"type": "string", "description": "可选：游戏标识，不传用本会话默认引擎"},
            },
            "required": ["goal"],
        },
    )
    async def game_set_goal(self, event: KiraMessageBatchEvent, goal: str, game: str = "") -> str:
        eng = self._default_engine(event.sid, game)
        if eng is None:
            return "本会话没有运行中的游戏。"
        eng.set_goal(goal)
        return f"目标已更新为：{goal}（下个决策周期生效）"

    @register.tool(
        name="game_jev_ask",
        description="临时问 Jev 一个自定义类型化问题（noul/score/choice）。需要 Jev 对当前局面做特定判断时用。",
        params={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "问题文本（英文精度最高）"},
                "question_type": {"type": "string", "description": "noul/score/choice", "default": "noul"},
                "options": {"type": "string", "description": "choice 时的选项，JSON 对象"},
                "game": {"type": "string", "description": "可选：游戏标识，不传用本会话默认引擎"},
            },
            "required": ["question"],
        },
    )
    async def game_jev_ask(self, event: KiraMessageBatchEvent, question: str, question_type: str = "noul", options: str = "", game: str = "") -> str:
        eng = self._default_engine(event.sid, game)
        if eng is None or eng.adapter is None or self.client is None:
            return "本会话没有运行中的游戏。"
        snap = await asyncio.to_thread(eng.adapter.get_state) or {}
        q = {"type": question_type, "instructions": question}
        if question_type == "choice" and options:
            try:
                q["criteria"] = json.loads(options)
            except json.JSONDecodeError:
                return "options 必须是 JSON 对象"
        if question_type == "score":
            q["criteria"] = ["low", "medium", "high"]
        try:
            resp = await asyncio.to_thread(self.client.ask_sync, snap, {"custom": q})
            answers = resp.get("answers", resp) if isinstance(resp, dict) else resp
            return json.dumps(answers, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            return f"Jev 调用失败: {e}"

    @register.tool(
        name="game_pause",
        description="暂停本会话指定游戏（或默认引擎）的自动决策，保留状态。",
        params={
            "type": "object",
            "properties": {"game": {"type": "string", "description": "可选：游戏标识"}},
            "required": [],
        },
    )
    async def game_pause(self, event: KiraMessageBatchEvent, game: str = "") -> str:
        eng = self._default_engine(event.sid, game)
        if eng is None:
            return "本会话没有运行中的游戏。"
        await eng.pause()
        return "已暂停（保留模拟器/桥和状态）。game_resume 继续。"

    @register.tool(
        name="game_resume",
        description="恢复本会话指定游戏（或默认引擎）的自动决策。",
        params={
            "type": "object",
            "properties": {"game": {"type": "string", "description": "可选：游戏标识"}},
            "required": [],
        },
    )
    async def game_resume(self, event: KiraMessageBatchEvent, game: str = "") -> str:
        eng = self._default_engine(event.sid, game)
        if eng is None:
            return "本会话没有运行中的游戏。"
        await eng.start()
        return "已恢复。"

    @register.tool(
        name="game_stop",
        description="停止本会话指定游戏（或默认引擎）：退出决策循环，释放模拟器。",
        params={
            "type": "object",
            "properties": {"game": {"type": "string", "description": "可选：游戏标识"}},
            "required": [],
        },
    )
    async def game_stop(self, event: KiraMessageBatchEvent, game: str = "") -> str:
        sid = event.sid
        if game:
            eid = _engine_id(sid, game)
        else:
            eid = self.sessions.default_engine(sid)
        if eid is None or eid not in self.engines:
            return "本会话没有运行中的游戏。"
        await self._stop_engine(eid)
        return f"游戏 Agent 已停止（{eid}）。"

    @register.tool(
        name="game_logs",
        description="查看本会话指定游戏（或默认引擎）的最近决策日志。",
        params={
            "type": "object",
            "properties": {
                "n": {"type": "integer", "description": "条数"},
                "game": {"type": "string", "description": "可选：游戏标识"},
            },
            "required": [],
        },
    )
    async def game_logs(self, event: KiraMessageBatchEvent, n: int = 5, game: str = "") -> str:
        eng = self._default_engine(event.sid, game)
        if eng is None:
            return "本会话没有运行中的游戏。"
        try:
            n = max(1, min(50, int(n or 5)))
        except (TypeError, ValueError):
            n = 5
        decs = eng.recent_decisions[-n:]
        if not decs:
            return "暂无决策记录。"
        return "\n".join(json.dumps(d, ensure_ascii=False) for d in decs)

    @register.tool(
        name="game_diag",
        description="诊断游戏 Agent：本会话引擎、桥连接、Jev key、统计。",
        params={
            "type": "object",
            "properties": {"game": {"type": "string", "description": "可选：游戏标识"}},
            "required": [],
        },
    )
    async def game_diag(self, event: KiraMessageBatchEvent, game: str = "") -> str:
        sid = event.sid
        eng = self._default_engine(sid, game)
        if self.client is None:
            backend_line = "决策后端: 未初始化"
        elif isinstance(self.client, LayaBackend):
            state = "已加载" if self.client.is_ready else ("加载中" if self.client.is_loading else "未就绪")
            backend_line = (f"决策后端: laya（{state}）"
                            + (f" 错误: {self.client.load_error}" if self.client.load_error else ""))
        else:
            backend_line = (f"决策后端: {self.backend_name}（"
                            f"{'已配置 key' if self.client.has_key else '未配置 key'}）")
        parts = [backend_line, f"自动决策: {'开' if self.jev_cfg.get('auto_decisions') else '关（主 LLM 手动）'}"]
        my = self.sessions.engines_for(sid)
        parts.append(f"本会话引擎: {my or '无'}")
        if eng is not None:
            s = eng.summary()
            adapter = eng.adapter
            conn = getattr(adapter, "_connected", getattr(adapter, "running", None))
            parts.append(
                f"游戏: {eng.game}  运行: {s['running']}  循环: {s['loop_count']}  "
                f"自动: {eng.auto_decision}  连接: {conn}  "
                f"错误: {getattr(adapter, 'last_error', '') or '无'}"
            )
            parts.append(f"后端统计: {json.dumps(s['jev_stats'], ensure_ascii=False)}")
            inp = s.get("input") or {}
            age = inp.get("last_prompt_age")
            parts.append(
                f"输入提醒: 指纹={inp.get('fingerprint') or '无'}  "
                f"上次提醒={('%.1fs前' % age) if age is not None else '无'}  "
                f"稳定保持={inp.get('stable_for', 0)}s  "
                f"原因={inp.get('last_reason') or '无'}"
            )
        inst = self.ygo_installer
        parts.append(
            f"YGO 桥: 已安装={inst._run_script_path().exists()} 状态={inst.state} "
            f"端口={self.ygo_cfg.get('ygo_port')} 默认服={self.ygo_cfg.get('ygo_server') or '(空)'} "
            f"错误={inst.error or '无'}"
        )
        if self.notify:
            parts.append(f"播报: {self.notify.stats()}")
        return "\n".join(parts)

    # ---- stop keywords (whitelist-gated) ------------------------------

    @on.im_message(priority=Priority.HIGH)
    async def stop_keywords(self, event, *_):
        """Stop the current game when a whitelisted user says a stop keyword.
        Default keyword is only "停止玩宝可梦". Whitelist: only these user IDs
        can trigger it; empty whitelist = anyone can stop."""
        if not self.engines:
            return
        # Only group messages (bot's normal chat context)
        text = ""
        for elem in event.message.chain:
            if isinstance(elem, Text):
                text += elem.text
        if not text.strip():
            return
        # Check stop keywords
        keywords = self.bridge_cfg.get("stop_keywords", []) or []
        if not any(kw in text for kw in keywords):
            return
        # Whitelist check
        whitelist = self.bridge_cfg.get("stop_whitelist", []) or []
        sender = str(event.message.sender.user_id) if event.message.sender else ""
        if whitelist and sender not in [str(u) for u in whitelist]:
            return
        # Stop all engines in this session
        sid = event.session.sid
        stopped = []
        for eid in list(self.sessions.engines_for(sid)):
            await self._stop_engine(eid)
            stopped.append(eid)
        if stopped:
            try:
                await self.ctx.publish_notice(
                    sid, MessageChain([Text("已停止游戏。")]), is_mentioned=True
                )
            except Exception:  # noqa: BLE001
                pass
            # Only swallow the message when we actually stopped something;
            # otherwise the keyword may be ordinary conversation.
            event.discard()

    @on.im_message(priority=Priority.LOW)
    async def track_session(self, event, *_):
        """Remember recent chat sessions (bounded).

        Only used when "只发给开启游戏的会话" is off: the state summary is then
        injected into every known session. Wake notices / ride-along pictures
        never use this list.
        """
        try:
            if getattr(event, "is_notice", False):
                return
            sid = getattr(event, "sid", "")
            if not sid:
                return
            self._known_sids.pop(sid, None)
            self._known_sids[sid] = time.time()
            while len(self._known_sids) > 200:
                self._known_sids.pop(next(iter(self._known_sids)))
        except Exception:  # noqa: BLE001
            pass

    # ---- hitchhiking + per-game tool injection ---------------------------

    @on.llm_request()
    async def hitchhike(self, event, req, tag_set, *_):
        """Two things every user turn:
        1. Inject per-game special tools for games enabled in WebUI plus any
           game currently running in this session.
        2. Inject a one-line game-state summary into this turn's context
           (persist=False) so the main LLM 'knows' the situation."""
        sid = getattr(event, "sid", "")
        # 1. tools
        tool_set = getattr(req, "tool_set", None)
        if tool_set is not None:
            running_games = []
            for eid in self.sessions.engines_for(sid):
                eng = self.engines.get(eid)
                if eng is not None and eng.game and eng.game not in running_games:
                    running_games.append(eng.game)
            games = [
                g for g in self.bridge_cfg["enabled_games"]
                if g in EAGER_GAME_TOOLS or g in running_games
            ]
            for g in running_games:
                if g not in games:
                    games.append(g)
            for game in games:
                for t in self._tools_for(game):
                    if tool_set.get(t.name) is None:
                        tool_set.add(t)
        # Tool granularity: merged mode keeps only the merged tools
        # (game_play/control/inspect/direct) + per-game specials; fine mode
        # keeps everything. This keeps the LLM tool table compact by default.
        if tool_set is not None and self.bridge_cfg.get("tool_granularity", "merged") == "merged":
            fine_tools = {
                "game_state", "game_logs", "game_diag",
                "game_command", "game_set_goal", "game_jev_ask",
                "game_pause", "game_resume", "game_stop",
            }
            tool_set.remove(*fine_tools)
        # 2. hitchhike summary (env info only — never wake/screenshot here)
        if not sid:
            return
        summaries: list[str] = []
        for eid, eng in self._engines_for_summary(sid):
            if eng.adapter is None:
                continue
            # Cache only: a bridge HTTP call here would stall every user turn.
            snap = (
                getattr(eng, "cached_snapshot", None)
                or getattr(eng.adapter, "cached_snapshot", None)
                or {}
            )
            if not snap:
                continue
            owners = self.sessions.sids_for(eid)
            is_owner = (not owners) or (sid in owners)
            try:
                # Other sessions only get environment info (no "op=act" hints,
                # so they neither misread it as their turn nor grab the keys).
                summary = self._compact_summary(eng, snap, with_hint=is_owner)
            except Exception:  # noqa: BLE001
                summary = ""
            if not summary:
                continue
            if not is_owner:
                # Another session's game: label the owner so the LLM here does
                # not confuse it with its own game or try to grab the keyboard.
                summary = f"（这是会话 {', '.join(owners)} 正在玩的游戏）{summary}"
            summaries.append(summary)
        if not summaries:
            return
        summary = "\n".join(summaries)
        # The game summary changes almost every turn, so it must NOT live in
        # the system prompt (that would break prompt-cache hits). Inject it
        # into the *user* prompt instead — same pattern as the QQ增强2 plugin
        # (`req.user_prompt.insert(0, Prompt(..., persist=False))`): the system
        # prefix stays byte-stable, the dynamic block rides along with the
        # current user message and never enters chat history.
        prompt = Prompt(f"[游戏 Agent] {summary}", name="game_env",
                        source="kira_game_agent", persist=False)
        user_prompt = getattr(req, "user_prompt", None)
        if isinstance(user_prompt, list):
            user_prompt.insert(0, prompt)
        else:
            req.system_prompt.append(prompt)

    def _ygo_summary_line(self, eng, snap: dict, with_hint: bool = True) -> str:
        """One compact line of duel context for the LLM turn (cache-friendly)."""
        from .ygo_ops import PHASE_ZH, game_of, options_map
        g = game_of(snap)
        stage = eng.stage()
        room = snap.get("room") if isinstance(snap, dict) and isinstance(snap.get("room"), dict) else {}
        room_name = room.get("name") or ""
        plist = room.get("players") if isinstance(room.get("players"), list) else []
        players = ",".join(str(p) for p in plist)
        has_duel = g.get("has_duel")
        if has_duel is None:
            has_duel = bool(g.get("is_duel_active") or "my_lp" in g or "turn" in g)
        opts = options_map(g)
        if not g or not has_duel or "my_lp" not in g:
            bits = [f"游戏=游戏王 阶段={stage}"]
            if room_name:
                bits.append(f"房间={room_name}")
            if players:
                bits.append(f"玩家[{players}]")
            if g.get("opponent"):
                bits.append(f"对手={g['opponent']}")
            if room.get("is_host") is not None:
                bits.append("我方=" + ("房主" if room.get("is_host") else "参与者"))
            if opts:
                # RPS / first-hand decisions happen before the duel becomes active.
                dec = g.get("decision") if isinstance(g.get("decision"), dict) else {}
                kind = dec.get("kind") or "?"
                hint = "（game_ygo_duel op=act option=编号）" if with_hint else ""
                bits.append(f"待决策[{kind}] {len(opts)}个合法选项{hint}")
            elif with_hint:
                bits.append("尚未进入对局（流程：game_ygo ready→房主 start；对局操作 game_ygo_duel）")
            return " ".join(bits)
        parts = [f"游戏=游戏王 阶段={stage}"]
        parts.append(f"LP我{g.get('my_lp', '?')}/敌{g.get('op_lp', '?')}")
        phase = PHASE_ZH.get(str(g.get('phase')), str(g.get('phase', '?')))
        parts.append(f"回合{g.get('turn', '?')} {phase} {'我方行动' if g.get('is_my_turn') else '对手行动'}")
        parts.append(f"手牌{len(g.get('hand') or [])} 场上{len(g.get('field_my') or [])}/{len(g.get('field_op') or [])}")
        if opts:
            parts.append(f"合法选项{len(opts)}个")
        if g.get("response_window"):
            parts.append("⚠对手动作等待你响应（连锁或跳过）")
        if g.get("is_duel_active") is False:
            parts.append(f"对局已结束 胜者={g.get('winner') or '?'}")
        recent = eng.recent_decisions[-1:] if eng is not None else []
        if recent:
            parts.append(f"最近动作={recent[-1].get('action') or recent[-1].get('option') or '?'}")
        if with_hint:
            parts.append("详情 game_ygo_duel op=state，操作 op=act option=编号")
        return " ".join(parts)

    def _compact_summary(self, eng, snap: dict, with_hint: bool = True) -> str:
        if eng.game == "ygo_engine":
            return self._ygo_summary_line(eng, snap, with_hint)
        parts = [f"游戏={eng.game} 阶段={eng.stage()}"]
        player = snap.get("player")
        if isinstance(player, dict):
            bits = []
            cell = player.get("cell")
            if isinstance(cell, (list, tuple)) and len(cell) >= 2:
                bits.append(f"位置{cell[0]},{cell[1]}")
            if player.get("facing"):
                bits.append(f"朝{player['facing']}")
            if player.get("hp_percent") is not None:
                bits.append(f"血{player['hp_percent']}%")
            if player.get("badges") is not None:
                bits.append(f"徽章{player['badges']}")
            if player.get("money") is not None:
                bits.append(f"钱{player['money']}")
            party = player.get("party")
            if isinstance(party, list) and party:
                first = party[0]
                if isinstance(first, dict) and first.get("species"):
                    bits.append(
                        f"首发{first.get('species')} Lv{first.get('level')} "
                        f"{first.get('hp')}/{first.get('max_hp')}"
                    )
                bits.append(f"队伍{len(party)}只")
            if bits:
                parts.append(" ".join(bits))
        world = snap.get("world")
        if isinstance(world, dict):
            loc = world.get("location") or world.get("map")
            if loc:
                parts.append(f"地点={loc}")
            walk = world.get("walkable")
            if isinstance(walk, dict):
                dirs = [k for k, v in walk.items() if v]
                if dirs:
                    parts.append("可走=" + ",".join(dirs))
        battle = snap.get("battle")
        if isinstance(battle, dict) and battle.get("active"):
            me = battle.get("player") if isinstance(battle.get("player"), dict) else {}
            en = battle.get("enemy") if isinstance(battle.get("enemy"), dict) else {}
            moves_list = me.get("moves") if isinstance(me.get("moves"), list) else []
            moves = ",".join(str(m.get("name")) for m in moves_list[:4] if isinstance(m, dict))
            parts.append(
                f"战斗 我{me.get('species', '?')} {me.get('hp', '?')}/{me.get('max_hp', '?')} "
                f"敌{en.get('species', '?')} {en.get('hp', '?')}/{en.get('max_hp', '?')}"
                + (f" 招式[{moves}]" if moves else "")
            )
        elif snap.get("battle_active"):
            parts.append("战斗中")
        menu = snap.get("menu")
        if isinstance(menu, dict) and menu:
            if menu.get("open") and menu.get("cursor") is None and menu.get("move_index") is None:
                parts.append("菜单=开")
            else:
                parts.append(f"光标={menu.get('cursor', '?')}/{menu.get('max', '?')} 招式index={menu.get('move_index', '?')}")
        dialog = str(snap.get("dialog") or "").strip()
        if dialog and (snap.get("dialog_active") or snap.get("battle_active")):
            parts.append(f"文本=\"{dialog[:120]}\"")
        game = snap.get("game")
        if isinstance(game, dict):
            if game.get("opponent"):
                parts.append(f"对手={game['opponent']}")
            if game.get("turn") is not None:
                parts.append(f"回合={game['turn']}")
            lp = game.get("my_lp")
            if lp is not None:
                parts.append(f"LP={lp}")
        recent = eng.recent_decisions[-2:]
        if recent:
            acts = "; ".join(str(d.get("action") or d.get("goal")) for d in recent if isinstance(d, dict))
            if acts:
                parts.append(f"最近=[{acts}]")
        adv = (game.get("adventure_log") if isinstance(game, dict) else None)
        if adv and isinstance(adv, list):
            latest = adv[-1]
            if isinstance(latest, dict):
                parts.append(f"日志=[{latest.get('event', '?')}: {latest.get('details', '')}]")
        return " ".join(parts)

    # ---- per-game special tool handlers ------------------------------

    def _ygo_engine(self, sid: str):
        """Get or create the ygo engine for this session."""
        eng = self._default_engine(sid, "ygo_engine")
        if eng is not None:
            return eng
        return self._get_or_create_engine(sid, "ygo_engine")

    async def _ygo_op(self, event, op: str, **kwargs) -> str:
        """Deck/room lifecycle for YGO (see ygo_agent.lifecycle)."""
        from . import ygo_agent
        return await ygo_agent.lifecycle(self, event, op, **kwargs)

    async def _ygo_duel_op(self, event, op: str = "state", **kwargs) -> str:
        """In-duel state/actions for YGO (see ygo_agent.duel)."""
        from . import ygo_agent
        return await ygo_agent.duel(self, event, op, **kwargs)

    async def _ygo_join(self, event, room: str, deck: str = "") -> str:
        return await self._ygo_op(event, "join", room=room, deck=deck)

    async def _ygo_host(self, event, room: str = "", deck: str = "") -> str:
        return await self._ygo_op(event, "host", room=room, deck=deck)

    async def _ygo_ready(self, event) -> str:
        return await self._ygo_op(event, "ready")

    async def _ygo_set_deck(self, event, deck: str) -> str:
        return await self._ygo_op(event, "set_deck", deck=deck)

    async def _ygo_duel_info(self, event) -> str:
        return await self._ygo_duel_op(event, "state")

    async def _tb_start(self, event) -> str:
        eng = self._default_engine(event.sid, "terrablind_http")
        if eng is None or eng.adapter is None:
            return "泰拉瑞亚引擎未运行。"
        try:
            res = await asyncio.to_thread(eng.adapter.command, "/start_run", {})
            eng.set_stage("exploring")
            return f"TerraBlind 主线已触发: {res}"
        except Exception as e:  # noqa: BLE001
            return f"触发失败: {e}"

    async def _tb_stop(self, event) -> str:
        eng = self._default_engine(event.sid, "terrablind_http")
        if eng is None or eng.adapter is None:
            return "泰拉瑞亚引擎未运行。"
        try:
            await asyncio.to_thread(eng.adapter.command, "/start_run_stop", {})
            return "TerraBlind 主线已停止"
        except Exception as e:  # noqa: BLE001
            return f"停止失败: {e}"

    @register.tool(
        name="game_chain",
        description="预输入一串游戏动作，按顺序执行（可一次多步，如 'confirm,move_left,confirm'）。没被打断则一气呵成并返回最新状态摘要，被打断则停下汇报现场情况。主 LLM 可用它一次决定多个连续动作（如'召唤→发动效果→进战斗→攻击'）。",
        params={
            "type": "object",
            "properties": {
                "actions": {"type": "string", "description": "动作序列，逗号分隔，如 'summon:Mystic Tomato,activate,switch:battle,attack'"},
                "game": {"type": "string", "description": "可选：游戏标识，不传用本会话默认引擎"},
            },
            "required": ["actions"],
        },
    )
    async def game_chain(self, event: KiraMessageBatchEvent, actions: str, game: str = "") -> str:
        """Pre-input a chain of actions. Execute them in order; stop and report
        the live situation if interrupted (state changed unexpectedly)."""
        eng = self._default_engine(event.sid, game)
        if eng is None or eng.adapter is None:
            return "本会话没有运行中的游戏。"
        if eng.game == "ygo_engine":
            # Every option is re-validated against the live state before it
            # fires; our own moves changing the board is NOT an interruption.
            return await self._ygo_duel_op(event, "chain", options=actions)
        # Parse the action chain: "summon:X,activate,switch:battle,attack"
        chain = []
        for part in actions.split(","):
            part = part.strip()
            if not part:
                continue
            if ":" in part:
                act, arg = part.split(":", 1)
                chain.append({"action": act.strip(), "card": arg.strip()})
            else:
                chain.append({"action": part})
        if not chain:
            return "动作序列为空。"
        # Execute the chain step by step; check interruption between steps.
        executed = []
        last_state = None
        for step in chain:
            # Check if interrupted (state changed from what we expect)
            try:
                snap = await asyncio.to_thread(eng.adapter.get_state) or {}
            except Exception:  # noqa: BLE001
                snap = {}
            if last_state is not None and self._chain_interrupted(last_state, snap):
                # Interrupted — report the live situation so the main LLM can
                # re-decide from here.
                if snap:
                    eng.note_seen(snap)
                summary = self._compact_summary(eng, snap)
                return (f"已执行 {len(executed)} 步（{', '.join(executed)}）后被现场变化打断。"
                        f"当前状态：{summary}\n"
                        f"剩余未执行：{', '.join(s.get('action') for s in chain[len(executed):])}\n"
                        f"请根据现场继续判断。")
            # Execute this step (per-action default hold frames)
            step_frames = int(step.get("frames") or self._default_frames(step.get("action", "")))
            step = {**step, "frames": step_frames}
            ok = await asyncio.to_thread(eng.adapter.act, [step])
            if not ok:
                settle = await self._settle_state(eng)
                if settle:
                    eng.note_seen(settle)
                    return (f"第 {len(executed)+1} 步（{step.get('action')}）执行失败。"
                            f"当前状态：{self._compact_summary(eng, settle)}")
                return f"第 {len(executed)+1} 步（{step.get('action')}）执行失败。"
            executed.append(step.get("action"))
            eng.record_manual(f"{step.get('action')}x{step_frames}")
            eng.wake()
            # Re-baseline AFTER our own move: our own state change must not be
            # mistaken for an opponent interruption on the next step.
            settled = await self._settle_state(eng, timeout=0.8, quiet=0.12)
            last_state = settled or snap
            if last_state:
                eng.note_seen(last_state)
        final_snap = await self._settle_state(eng)
        if final_snap:
            eng.note_seen(final_snap)
            return (f"预输入链全部执行完成（{len(executed)} 步：{', '.join(executed)}）。"
                    f"当前状态：{self._compact_summary(eng, final_snap)}")
        return f"预输入链全部执行完成（{len(executed)} 步：{', '.join(executed)}）。"

    def _chain_interrupted(self, old_state: dict, new_state: dict) -> bool:
        """Detect if the game state changed unexpectedly between chain steps."""
        g_old = (old_state.get("game") or {}) if isinstance(old_state, dict) else {}
        g_new = (new_state.get("game") or {}) if isinstance(new_state, dict) else {}
        # YGO interruption signals: phase/turn/LP/field changed.
        if any(k in g_old or k in g_new for k in (
                "phase", "turn", "my_lp", "op_lp", "field_my", "field_op")):
            return (g_old.get("phase") != g_new.get("phase")
                    or g_old.get("turn") != g_new.get("turn")
                    or g_old.get("my_lp") != g_new.get("my_lp")
                    or g_old.get("op_lp") != g_new.get("op_lp")
                    or len(g_old.get("field_my", [])) != len(g_new.get("field_my", []))
                    or len(g_old.get("field_op", [])) != len(g_new.get("field_op", [])))
        # Generic / Emerald: battle start, map change, or party HP/status change.
        if isinstance(old_state, dict) and isinstance(new_state, dict):
            ob = bool((old_state.get("battle") if isinstance(old_state.get("battle"), dict) else {}).get("active"))
            nb = bool((new_state.get("battle") if isinstance(new_state.get("battle"), dict) else {}).get("active"))
            if ob != nb:
                return True
            ow = old_state.get("world") if isinstance(old_state.get("world"), dict) else {}
            nw = new_state.get("world") if isinstance(new_state.get("world"), dict) else {}
            if isinstance(ow, dict) and isinstance(nw, dict):
                if (ow.get("map_key"), ow.get("map")) != (nw.get("map_key"), nw.get("map")):
                    return True
            op = ((old_state.get("player") if isinstance(old_state.get("player"), dict) else {}).get("party") or [])
            np = ((new_state.get("player") if isinstance(new_state.get("player"), dict) else {}).get("party") or [])
            sig = lambda xs: [(m.get("species"), m.get("level"), m.get("hp"), m.get("status"))
                              for m in xs if isinstance(m, dict)]
            if sig(op) != sig(np):
                return True
        return False

    @register.tool(
        name="game_control",
        description="控制游戏决策循环：暂停/恢复/停止。",
        params={
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "pause / resume / stop", "enum": ["pause", "resume", "stop"]},
                "game": {"type": "string", "description": "可选：游戏标识，不传用本会话默认引擎"},
            },
            "required": ["action"],
        },
    )
    async def game_control(self, event: KiraMessageBatchEvent, action: str, game: str = "") -> str:
        if action == "pause":
            return await self.game_pause(event, game)
        if action == "resume":
            return await self.game_resume(event, game)
        return await self.game_stop(event, game)

    @register.tool(
        name="game_inspect",
        description="查看游戏信息：实时状态/决策日志/诊断，可选顺便截一张当前游戏画面发到聊天。看局面/查日志/出问题排查/发图时调用。",
        params={
            "type": "object",
            "properties": {
                "scope": {"type": "string", "description": "state / logs / diag", "enum": ["state", "logs", "diag"], "default": "state"},
                "game": {"type": "string", "description": "可选：游戏标识，不传用本会话默认引擎"},
                "n": {"type": "integer", "description": "logs 时的条数"},
                "screenshot": {"type": "boolean", "description": "true=顺便把当前游戏画面（GBA 截图/游戏王棋盘）发到聊天", "default": False},
            },
            "required": ["scope"],
        },
    )
    async def game_inspect(self, event: KiraMessageBatchEvent, scope: str = "state", game: str = "", n: int = 5, screenshot: bool = False) -> str:
        text = ""
        if scope == "logs":
            text = await self.game_logs(event, n, game)
        elif scope == "diag":
            text = await self.game_diag(event, game)
        else:
            text = await self.game_state(event, game)
        if screenshot:
            note = await self._attach_screenshot(event, game)
            if note:
                text = text + "\n" + note
        return text

    async def _attach_screenshot(self, event, game: str = "") -> str:
        """Capture and send a bare picture of the session's game to chat."""
        eng = self._default_engine(getattr(event, "sid", ""), game)
        if eng is None:
            return "（截图未发送：本会话没有运行中的游戏）"
        eid = next((k for k, v in self.engines.items() if v is eng), "")
        path = await asyncio.to_thread(self._capture_screenshot_sync, eid, getattr(eng, "game", ""), 2)
        if not path:
            return "（截图失败：拿不到当前游戏画面）"
        ok = await self._send_screenshot(getattr(event, "sid", ""), path)
        if ok:
            return f"（已截图发送给用户：{Path(path).name}）"
        return f"（截图已保存但发送失败：{path}）"

    @register.tool(
        name="game_direct",
        description="直接操作游戏：执行动作/改目标/问 Jev。想改操作/打法/目标时调用。",
        params={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "description": "command / goal / jev_ask", "enum": ["command", "goal", "jev_ask"]},
                "action": {"type": "string", "description": "kind=command 时的动作"},
                "goal": {"type": "string", "description": "kind=goal 时的新目标"},
                "question": {"type": "string", "description": "kind=jev_ask 时的自定义问题"},
                "game": {"type": "string", "description": "可选：游戏标识"},
            },
            "required": ["kind"],
        },
    )
    async def game_direct(self, event: KiraMessageBatchEvent, kind: str, action: str = "", goal: str = "", question: str = "", game: str = "") -> str:
        if kind == "command":
            return await self.game_command(event, action, game=game)
        if kind == "goal":
            return await self.game_set_goal(event, goal, game)
        return await self.game_jev_ask(event, question, game=game)

    # ---- custom events ----------------------------------------------------

    @on.custom_event(event_name="game_agent_set_goal")
    async def on_set_goal(self, custom_event, *_):
        goal = (custom_event.payload or {}).get("goal", "")
        sid = (custom_event.payload or {}).get("sid", "")
        if goal:
            eng = self._default_engine(sid) if sid else None
            if eng:
                eng.set_goal(goal)

    @on.custom_event(event_name="game_agent_apply_config")
    async def on_apply_config(self, custom_event, *_):
        cfg = (custom_event.payload or {}).get("config")
        if isinstance(cfg, dict):
            self.apply_cfg(cfg)

    # ---- WebUI page + API ------------------------------------------------

    @register.page(
        "/config",
        auth=True,
        menu=PageMenu(label={"zh": "游戏 Agent"}, icon="Monitor", order=100),
    )
    def config_page(self):
        return PluginPage.from_folder("./pages/web")

    # ---- WebUI live view API -------------------------------------------

    def _live_engine(self, game: str) -> Optional[DecisionEngine]:
        """Pick the engine shown in the WebUI live panel for a game.

        Prefer the most recently created engine of that game (a fresh session
        replaces an older one); engines dict preserves insertion order.
        """
        for eng in reversed(list(self.engines.values())):
            if getattr(eng, "game", "") == game:
                return eng
        return None

    @register.api(method="GET", path="/live/info", auth=True, summary="实时画面面板信息")
    async def api_live_info(self):
        gba = self._live_engine("mgba_http")
        ygo = self._live_engine("ygo_engine")
        gba_info = {}
        if gba is not None and gba.adapter is not None:
            adapter = gba.adapter
            gba_info = {
                "available": bool(getattr(adapter, "_connected", False)),
                "window": bool(getattr(adapter, "window", False)),
                "error": str(getattr(adapter, "last_error", "") or ""),
            }
        ygo_info = {}
        if ygo is not None and ygo.adapter is not None:
            adapter = ygo.adapter
            snap = getattr(ygo, "cached_snapshot", None) or {}
            ygo_info = {
                "available": bool(getattr(adapter, "_connected", getattr(adapter, "running", False))),
                "stage": str((snap or {}).get("stage") or ""),
                "error": str(getattr(adapter, "last_error", "") or ""),
            }
        return {
            "ok": True,
            "enabled": bool(self.bridge_cfg.get("live_view", True)),
            "fps": float(self.bridge_cfg.get("live_fps", 4.0) or 4.0),
            "gba": gba_info,
            "ygo": ygo_info,
        }

    @register.api(method="GET", path="/live/gba", auth=True, summary="GBA 实时画面帧")
    async def api_live_gba(self, scale: int = 2):
        if not self.bridge_cfg.get("live_view", True):
            return {"ok": False, "error": "实时画面已关闭"}
        eng = self._live_engine("mgba_http")
        if eng is None or eng.adapter is None:
            return {"ok": False, "error": "宝可梦绿宝石引擎尚未启动"}
        adapter = eng.adapter
        scale = max(1, min(4, int(scale or 2)))
        try:
            frame = await asyncio.to_thread(adapter.capture_frame)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"读取画面失败: {e}"}
        if not frame:
            return {"ok": False, "error": str(getattr(adapter, "last_error", "") or "mGBA helper 未连接")}
        png = await asyncio.to_thread(shots.frame_to_png, frame, scale)
        if not png:
            return {"ok": False, "error": "帧编码失败"}
        win = False
        try:
            info = await asyncio.to_thread(adapter.info)
            win = bool((info or {}).get("window"))
        except Exception:  # noqa: BLE001
            pass
        return {
            "ok": True,
            "image": base64.b64encode(png).decode("ascii"),
            "width": frame.get("width"),
            "height": frame.get("height"),
            "frame": frame.get("frame"),
            "scale": scale,
            "window": win,
            "engine": getattr(eng, "sid", ""),
        }

    @register.api(method="POST", path="/live/gba/key", auth=True, summary="向 GBA 发送按键")
    async def api_live_gba_key(self, body: dict = None):
        if not self.bridge_cfg.get("live_view", True):
            return {"ok": False, "error": "实时画面已关闭"}
        if not isinstance(body, dict):
            return {"ok": False, "error": "body 必须是 JSON 对象"}
        key = str(body.get("key") or "").strip().lower()
        try:
            hold = int(body.get("hold_ms") or 90)
        except (TypeError, ValueError):
            hold = 90
        hold = max(20, min(1500, hold))
        # l/r are the shoulder buttons (Left/Right shoulders); the D-pad uses
        # up/down/left/right. KEY_MAP maps l→L, r→R.
        valid = {"up", "down", "left", "right", "a", "b", "start", "select", "l", "r", "wait"}
        if key not in valid:
            return {"ok": False, "error": f"未知按键: {key}"}
        eng = self._live_engine("mgba_http")
        if eng is None or eng.adapter is None:
            return {"ok": False, "error": "宝可梦绿宝石引擎尚未启动"}
        try:
            ok = await asyncio.to_thread(
                eng.adapter.act, [{"type": "press", "key": key, "frames": max(1, hold // 16)}]
            )
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"按键失败: {e}"}
        eng.wake()
        return {"ok": bool(ok), "key": key, "hold_ms": hold}

    @register.api(method="POST", path="/live/gba/shot", auth=True, summary="保存 GBA 截图")
    async def api_live_gba_shot(self, body: dict = None):
        if not self.bridge_cfg.get("live_view", True):
            return {"ok": False, "error": "实时画面已关闭"}
        eng = self._live_engine("mgba_http")
        if eng is None:
            return {"ok": False, "error": "宝可梦绿宝石引擎尚未启动"}
        eid = next((k for k, v in self.engines.items() if v is eng), "")
        path = await asyncio.to_thread(self._capture_screenshot_sync, eid, "mgba_http", 2)
        return {"ok": bool(path), "path": path or "", "error": "" if path else "截图失败"}

    @register.api(method="GET", path="/live/ygo", auth=True, summary="游戏王实时棋盘")
    async def api_live_ygo(self):
        if not self.bridge_cfg.get("live_view", True):
            return {"ok": False, "error": "实时画面已关闭"}
        eng = self._live_engine("ygo_engine")
        if eng is None or eng.adapter is None:
            return {"ok": False, "error": "游戏王引擎尚未启动"}
        adapter = eng.adapter
        try:
            if hasattr(adapter, "get_cached_state"):
                snap = await asyncio.to_thread(adapter.get_cached_state, 0.8)
            else:
                snap = getattr(eng, "cached_snapshot", None) or await asyncio.to_thread(adapter.get_state)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"读取游戏王状态失败: {e}"}
        if not isinstance(snap, dict) or not snap or snap.get("ok") is False:
            return {"ok": False, "error": "游戏王桥未连接或未返回状态"}
        eng.cached_snapshot = snap
        # Cache the rendered PNG by snapshot signature: the board only changes
        # on state transitions, so polling is cheap (render ≈ 40-140 ms).
        try:
            import hashlib
            sig = hashlib.sha1(
                json.dumps(snap, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
            ).hexdigest()
        except Exception:  # noqa: BLE001
            sig = ""
        cached = self._live_ygo_cache
        if sig and cached.get("sig") == sig and cached.get("png"):
            png = cached["png"]
        else:
            try:
                png = await asyncio.to_thread(shots.render_ygo_board, snap)
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": f"棋盘渲染失败: {e}"}
            if sig:
                self._live_ygo_cache = {"sig": sig, "png": png}
        room = snap.get("room") if isinstance(snap.get("room"), dict) else {}
        g = snap.get("game") if isinstance(snap.get("game"), dict) else {}
        opts = g.get("legal_actions") or []
        actions = []
        try:
            from .ygo_ops import describe_option, option_id
            for i, a in enumerate(opts[:12]):
                if not isinstance(a, dict):
                    continue
                oid = option_id(a, i)
                try:
                    label = describe_option(oid, a, with_effect=False)
                except Exception:  # noqa: BLE001
                    label = f"#{oid} {a.get('action', '?')}"
                if len(label) > 34:
                    label = label[:33] + "…"
                actions.append({"option": oid, "label": label, "primary": i == 0})
        except Exception:  # noqa: BLE001
            pass
        return {
            "ok": True,
            "image": base64.b64encode(png).decode("ascii"),
            "stage": str(snap.get("stage") or ""),
            "room": str(room.get("name") or ""),
            "turn": g.get("turn"),
            "phase": str(g.get("phase") or ""),
            "my_lp": g.get("my_lp"),
            "op_lp": g.get("op_lp"),
            "options": len(opts),
            "actions": actions,
            "multi": g.get("multi_select") if isinstance(g.get("multi_select"), dict) else None,
            "engine": getattr(eng, "sid", ""),
        }

    @register.api(method="POST", path="/live/ygo/act", auth=True, summary="执行游戏王合法选项")
    async def api_live_ygo_act(self, body: dict = None):
        if not self.bridge_cfg.get("live_view", True):
            return {"ok": False, "error": "实时画面已关闭"}
        if not isinstance(body, dict):
            return {"ok": False, "error": "body 必须是 JSON 对象"}
        raw = body.get("option")
        if raw is None and body.get("options") is not None:
            raw = body.get("options")
        if isinstance(raw, (list, tuple)):
            opts = [str(x).strip() for x in raw if str(x).strip() != ""]
        else:
            text = "" if raw is None else str(raw)
            opts = [x.strip() for x in text.split(",") if x.strip() != ""]
        if not opts:
            return {"ok": False, "error": "缺少 option"}
        eng = self._live_engine("ygo_engine")
        if eng is None or eng.adapter is None:
            return {"ok": False, "error": "游戏王引擎尚未启动"}
        adapter = eng.adapter
        try:
            from .ygo_ops import act_payload, options_map
            # Always re-read the state before acting: option indices are only
            # valid against the bridge's current pending decision.
            try:
                snap = await asyncio.to_thread(adapter.get_state) or getattr(eng, "cached_snapshot", None) or {}
            except Exception:  # noqa: BLE001
                snap = getattr(eng, "cached_snapshot", None) or {}
            omap = options_map(snap)
            game = (snap or {}).get("game") or {}
            if game.get("multi_select"):
                # One submit carries the whole index list (bridge validates count/sum).
                refs = [x.strip().lstrip("#") for x in opts if x.strip()]
                if len(refs) == 1 and "," in refs[0]:
                    refs = [x.strip() for x in refs[0].split(",") if x.strip()]
                payloads = [{"option": ",".join(refs)}]
            else:
                payloads = []
                for ref in opts:
                    key = str(ref).strip().lstrip("#")
                    action = omap.get(key)
                    if action is None and key.isdigit():
                        legal = list(omap.values())
                        idx = int(key)
                        action = legal[idx] if 0 <= idx < len(legal) else None
                    if action is None:
                        return {"ok": False, "error": f"选项 {ref} 当前不合法"}
                    payloads.append(act_payload(action, key))
            for payload in payloads:
                res = await asyncio.to_thread(adapter.submit, payload)
                if not res.get("ok"):
                    return {"ok": False, "error": str(res.get("error") or "动作被引擎拒绝")}
                eng.wake()
            # Refresh the cached snapshot so the next board poll shows the new state.
            try:
                fresh = await asyncio.to_thread(adapter.get_state)
                if isinstance(fresh, dict) and fresh:
                    eng.cached_snapshot = fresh
            except Exception:  # noqa: BLE001
                pass
            return {"ok": True, "options": opts}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"执行失败: {e}"}

    @register.api(method="POST", path="/live/ygo/shot", auth=True, summary="保存游戏王棋盘截图")
    async def api_live_ygo_shot(self, body: dict = None):
        if not self.bridge_cfg.get("live_view", True):
            return {"ok": False, "error": "实时画面已关闭"}
        eng = self._live_engine("ygo_engine")
        if eng is None:
            return {"ok": False, "error": "游戏王引擎尚未启动"}
        eid = next((k for k, v in self.engines.items() if v is eng), "")
        path = await asyncio.to_thread(self._capture_screenshot_sync, eid, "ygo_engine", 2)
        return {"ok": bool(path), "path": path or "", "error": "" if path else "截图失败"}

    @register.api(method="GET", path="/status", auth=True, summary="游戏 Agent 状态")
    async def api_status(self):
        engines = {}
        for eid, eng in self.engines.items():
            s = eng.summary()
            adapter = eng.adapter
            engines[eid] = {
                "running": s["running"],
                "loop_count": s["loop_count"],
                "goal": s["goal"],
                "last_action": s["last_action"],
                "game": getattr(eng, "game", ""),
                "auto": bool(getattr(eng, "auto_decision", False)),
                "connected": bool(getattr(adapter, "_connected", getattr(adapter, "running", False))),
                "error": str(getattr(adapter, "last_error", "") or ""),
            }
        if self.client is None:
            backend_info = {"name": self.backend_name, "ready": False}
        elif isinstance(self.client, LayaBackend):
            backend_info = {
                "name": "laya",
                "ready": bool(self.client.is_ready),
                "loading": bool(self.client.is_loading),
                "laya_loaded": bool(self.client.is_ready),
                "laya_error": self.client.load_error,
            }
        else:
            backend_info = {
                "name": self.backend_name,
                "ready": bool(getattr(self.client, "has_key", False)),
                "key": bool(getattr(self.client, "has_key", False)),
            }
        return {
            "engines": engines,
            "backend": backend_info,
            "auto_decisions": bool(self.jev_cfg.get("auto_decisions", False)),
            "engine_key": bool(backend_info.get("ready", False)),
            "jev_stats": self.client.stats if self.client else {},
            "notify": self.notify.stats() if self.notify else {},
            "events": self._events[-20:],
            "ygo": {
                "port": self.ygo_cfg.get("ygo_port"),
                "server": self.ygo_cfg.get("ygo_server"),
                "deck": self.ygo_cfg.get("ygo_deck"),
            },
        }

    @register.api(method="GET", path="/ygo_bridge/status", auth=True, summary="YGO 桥安装/运行状态")
    async def api_ygo_bridge_status(self):
        return await asyncio.to_thread(self.ygo_installer.status)

    @register.api(method="POST", path="/ygo_bridge/install", auth=True, summary="一键安装/更新 YGO 桥")
    async def api_ygo_bridge_install(self, body: dict = None):
        ok, message = await asyncio.to_thread(self.ygo_installer.install, auto_start=True)
        return {"ok": ok, "message": message}

    @register.api(method="POST", path="/ygo_bridge/start", auth=True, summary="启动 YGO 桥")
    async def api_ygo_bridge_start(self, body: dict = None):
        return await self.ygo_installer.start_bridge()

    @register.api(method="POST", path="/ygo_bridge/stop", auth=True, summary="停止 YGO 桥")
    async def api_ygo_bridge_stop(self, body: dict = None):
        return await asyncio.to_thread(self.ygo_installer.stop_bridge)

    @register.api(method="POST", path="/reconnect", auth=True, summary="重连当前会话的游戏桥/模拟器")
    async def api_reconnect(self, body: dict = None):
        results = {}
        for eid, eng in list(self.engines.items()):
            adapter = eng.adapter
            if adapter is None:
                continue
            try:
                await asyncio.to_thread(adapter.stop)
                ok = await asyncio.to_thread(adapter.start)
                eng.cached_snapshot = {}
                results[eid] = bool(ok)
            except Exception as e:  # noqa: BLE001
                results[eid] = False
                log.warning("reconnect %s failed: %s", eid, e)
        return {"ok": True, "results": results}

    @register.api(method="GET", path="/ygo/decks", auth=True, summary="YGO 卡组列表")
    async def api_ygo_decks(self):
        adapter = create_adapter("ygo_engine", self._adapter_cfg("ygo_engine"))
        if adapter is None:
            return {"ok": False, "error": "无法创建 YGO 适配器"}
        res = await asyncio.to_thread(adapter.list_decks)
        return res

    @register.api(method="POST", path="/ygo/decks/import", auth=True, summary="导入/上传 YGO .ydk 卡组")
    async def api_ygo_deck_import(self, body: dict = None):
        if not isinstance(body, dict):
            return {"ok": False, "error": "body 必须是 JSON 对象"}
        name = str(body.get("name") or "import.ydk").strip()
        ydk_text = str(body.get("ydk") or "")
        ydk_path = str(body.get("ydk_path") or "").strip()
        ydk_url = str(body.get("ydk_url") or body.get("url") or "").strip()
        if ydk_path and not ydk_text:
            try:
                from pathlib import Path as _P
                ydk_text = await asyncio.to_thread(
                    lambda p: _P(p).expanduser().read_text(encoding="utf-8", errors="replace"),
                    ydk_path,
                )
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": f"读取 .ydk 文件失败: {e}"}
        from .ygo_agent import _check_deck_banlist, _deck_zones, _fetch_deck_text_from_url, _resolve_card_names
        if ydk_url and not ydk_text:
            try:
                ydk_text = await asyncio.to_thread(_fetch_deck_text_from_url, ydk_url)
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": f"下载在线卡组失败: {e}"}
        from .ygo_ops import validate_deck
        adapter = create_adapter("ygo_engine", self._adapter_cfg("ygo_engine"))
        if adapter is None:
            return {"ok": False, "error": "无法创建 YGO 适配器"}
        zones = _deck_zones(
            str(body.get("main") or ""), str(body.get("extra") or ""),
            str(body.get("side") or ""), ydk_text,
        )
        zones, err = await _resolve_card_names(adapter, zones)
        if err:
            return {"ok": False, "error": err}
        problem = validate_deck(zones)
        if problem:
            return {"ok": False, "error": problem}
        ban_status, ban_msg = await _check_deck_banlist(
            adapter, zones, str(self.ygo_cfg.get("ygo_server") or ""))
        if ban_status == "banned":
            return {"ok": False, "error": ban_msg + "；请删除/替换该卡后重新导入"}
        res = await asyncio.to_thread(adapter.build_deck, name, zones, "")
        if not res.get("ok") or res.get("error"):
            return {"ok": False, "error": str(res.get("error") or "组卡失败")}
        deck_name = str(res.get("name") or name)
        selected = await asyncio.to_thread(adapter.set_deck, deck_name)
        note = ""
        if ban_status == "legal":
            note = ban_msg
        elif ban_status == "unknown":
            note = ban_msg + "；对局时服务器仍会最终校验禁卡表"
        if selected:
            self.remember_ygo_deck(deck_name)
        else:
            err_detail = str(getattr(adapter, "last_error", "") or "桥拒绝")
            msg = f"卡组已保存，但设为当前卡组失败：{err_detail}"
            note = (note + "；" + msg) if note else msg
        return {"ok": True, "name": deck_name, "main": len(zones.get("main", [])),
                "extra": len(zones.get("extra", [])), "side": len(zones.get("side", [])),
                "selected": bool(selected), "note": note}

    @register.api(method="GET", path="/config", auth=True, summary="当前配置")
    async def api_get_config(self):
        """Return the merged, schema-complete config (not the partial runtime copy).

        The framework merges schema defaults into the plugin's stored config;
        returning `self._cfg` (a partial runtime object) would drop any keys
        not currently in it. Always read through the plugin manager so the
        frontend sees the real, complete config."""
        mgr = getattr(self.ctx, "plugin_mgr", None)
        if mgr is not None:
            try:
                return mgr.get_plugin_config("KiraAI_jev_game_plugin")
            except Exception:  # noqa: BLE001
                pass
        return self._cfg

    @register.api(method="GET", path="/providers", auth=True, summary="列出 KiraAI 已注册提供商")
    async def api_list_providers(self):
        """List the providers the user has already registered in KiraAI's
        WebUI, so the config page can offer them as a dropdown for the
        `kira_provider` decision backend."""
        out = []
        try:
            providers = self.ctx.config.get("providers", {}) or {}
            for pid, cfg in providers.items():
                pc = (cfg or {}).get("provider_config", {}) or {}
                out.append({
                    "id": pid,
                    "name": cfg.get("name") or pc.get("name") or pid,
                    "format": cfg.get("format", ""),
                    "base_url": pc.get("base_url", ""),
                    "has_key": bool(pc.get("api_key")),
                })
        except Exception as e:  # noqa: BLE001
            log.warning("list providers failed: %s", e)
        return {"providers": out}

    @register.api(method="POST", path="/config", auth=True, summary="热修改配置")
    async def api_set_config(self, body: dict = None):
        """Hot-reload config. FastAPI injects the JSON body into `body`.

        Deep-merges the posted patch onto the stored config so a partial
        `section_jev` patch does not wipe sibling fields, persists to
        data/config/plugins/KiraAI_jev_game_plugin.json, then hot-applies to the
        runtime without restarting the plugin."""
        if not isinstance(body, dict):
            return {"ok": False, "message": "body 必须是 JSON 对象"}
        mgr = getattr(self.ctx, "plugin_mgr", None)
        if mgr is None:
            return {"ok": False, "message": "plugin_mgr 不可用"}
        # Deep-merge at section level: section_* keys merge field-by-field.
        current = mgr.get_plugin_config("KiraAI_jev_game_plugin")
        merged = dict(current)
        for key, value in body.items():
            if isinstance(value, dict) and isinstance(current.get(key), dict):
                merged[key] = {**current[key], **value}
            else:
                merged[key] = value
        # Persist to the plugin config file (no framework restart — our
        # apply_cfg hot-applies to the running instance instead).
        self._write_config_file(merged)
        self.apply_cfg(merged)
        return {"ok": True, "message": "配置已热更新", "applied_backend": self.backend_name}


def register():
    return KiraGameAgentPlugin
