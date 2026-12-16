"""Adapter registry: pick the right adapter for the configured game.

Adapter contract (all adapters implement these):
    name: str
    start() -> bool
    stop() -> None
    health() -> bool
    get_state() -> dict      # compact snapshot (may be {} if not ready)
    act(steps: list[dict]) -> bool

Plus optional: command(path, payload), get(path), on_event(callback)
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from .connector import GameBridge

log = logging.getLogger("kira_game_agent.bridge.registry")

def create_adapter(game: str, cfg: dict) -> Optional[Any]:
    """Build the active adapter from config. Returns None for 'none'."""
    if game == "none":
        return None
    if game in ("terrablind_http", "generic_http"):
        # HTTP-family: reuse GameBridge (TerraBlind and generic share the
        # /health + /state + /act protocol).
        host = cfg.get("host", "127.0.0.1")
        port = int(cfg.get("port", 17878))
        bridge = GameBridge(host=host, port=port, auto_reconnect=bool(cfg.get("auto_reconnect", True)))
        return _HttpAdapter(game, bridge)

    if game == "mgba_http":
        try:
            from .adapters.mgba_socket import MgbaSocketAdapter
        except ImportError as e:
            log.error("adapter import failed: %s", e)
            return None
        return MgbaSocketAdapter(
            host=cfg.get("host", "127.0.0.1"),
            port=int(cfg.get("mgba_port", 9999) or 9999),
            game_version=cfg.get("game_version", "emerald") or "emerald",
            rom=cfg.get("rom", "") or "",
            data_dir=cfg.get("data_dir") or None,
            window=bool(cfg.get("mgba_window", False)),
            window_scale=int(cfg.get("mgba_window_scale", 2) or 2),
        )

    if game == "ygo_engine":
        try:
            from .adapters.ygo_engine import YgoEngineAdapter
        except ImportError as e:
            log.error("adapter import failed: %s", e)
            return None
        return YgoEngineAdapter(
            host=cfg.get("ygo_host") or cfg.get("host", "127.0.0.1"),
            # Dedicated YGO bridge port; the generic bridge port (17878) is a
            # different service and must never be reused for duels.
            port=int(cfg.get("ygo_port", 5274) or 5274),
            game_mode=cfg.get("ygo_mode", "network") or "network",
            server_url=cfg.get("ygo_server", "") or "",
            deck=cfg.get("ygo_deck", "") or "",
            password=cfg.get("ygo_password", "") or "",
            timeout=float(cfg.get("ygo_timeout", 5.0) or 5.0),
        )

    if game == "pokemon_pyboy":
        try:
            from .adapters.pokemon_pyboy import PokemonPyBoyAdapter
        except ImportError as e:
            log.error("adapter import failed: %s", e)
            return None
        return PokemonPyBoyAdapter(
            rom=cfg.get("rom", ""),
            data_dir=cfg.get("data_dir") or None,
        )

    log.warning("unknown game adapter: %s", game)
    return None


class _HttpAdapter:
    """Thin wrapper exposing the adapter contract over GameBridge."""

    def __init__(self, game: str, bridge: GameBridge) -> None:
        self.name = game
        self.bridge = bridge

    def start(self) -> bool:
        return self.bridge.connect()

    def stop(self) -> None:
        self.bridge.connected = False

    def health(self) -> bool:
        return self.bridge.tick()

    def get_state(self) -> dict:
        try:
            return self.bridge.get_state()
        except Exception:  # noqa: BLE001
            self.bridge.connected = False
            return {}

    def act(self, steps: list[dict]) -> bool:
        try:
            res = self.bridge.act(steps)
            if isinstance(res, dict) and res.get("ok") is False:
                return False
            return True
        except Exception:  # noqa: BLE001
            self.bridge.connected = False
            return False

    def command(self, path: str, payload: Optional[dict] = None) -> dict:
        return self.bridge.command(path, payload)

    def get(self, path: str) -> dict:
        return self.bridge.get(path)
