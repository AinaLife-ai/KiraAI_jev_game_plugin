"""One-click install / launch of the real YGO bridge (ProjectIgnis/windbot).

The heavy lifting lives in the two shell scripts shipped at the repo root
(`scripts/install_ygo_bridge.{sh,ps1}`): clone upstream, apply the patch set,
build with .NET 8, download cards.cdb. This class only runs them in the
background, captures logs, and starts/stops the resulting bridge — nothing
is downloaded or built until the user explicitly asks.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Optional

log = logging.getLogger("kira_game_agent.ygo_installer")


class YgoBridgeInstaller:
    def __init__(self, plugin) -> None:
        self.plugin = plugin
        self.root = Path(__file__).resolve().parent
        self.dir = Path.home() / "KiraYgoBridge"
        self.state = "idle"           # idle | installing | ready | error
        self.error = ""
        self.logs: deque[str] = deque(maxlen=120)
        self._install_thread: Optional[threading.Thread] = None
        self._bridge_proc: Optional[subprocess.Popen] = None
        self._auto_start = False
        self._sid = ""
        self._loop = None
        self._lock = threading.Lock()
        self._prune_legacy_presets()

    # ---- helpers -----------------------------------------------------------

    def _prune_legacy_presets(self) -> int:
        """Delete illegal upstream preset decks from an already-installed bridge.

        New installs are pruned by the installer script. Existing installs get
        cleaned here too; we keep a file only if it is byte-identical to our
        default starter deck (old builds use that filename as their empty-deck
        fallback until the bridge is rebuilt).
        """
        decks = self.dir / "out" / "Decks"
        names_file = self.root / "ygo_bridge" / "removed_presets.txt"
        if not decks.is_dir() or not names_file.exists():
            return 0
        try:
            names = [line.strip() for line in names_file.read_text(encoding="utf-8").splitlines()
                     if line.strip() and not line.strip().startswith("#")]
        except Exception:  # noqa: BLE001
            return 0
        default_bytes = b""
        try:
            default_bytes = (self.root / "ygo_bridge" / "default_deck.ydk").read_bytes()
        except Exception:  # noqa: BLE001
            pass
        removed = 0
        dynamic_legal: set[str] = set()
        try:
            import json
            cache = json.loads((self.dir / "preset_check.json").read_text(encoding="utf-8"))
            dynamic_legal = set(cache.get("legal") or [])
        except Exception:  # noqa: BLE001
            pass
        for name in names:
            if name in dynamic_legal:
                continue
            p = decks / name
            if not p.is_file():
                continue
            try:
                if default_bytes and p.read_bytes() == default_bytes:
                    continue
                p.unlink()
                removed += 1
            except OSError:
                continue
        if removed:
            self._log(f"已清理 {removed} 套不合 233 禁卡表的旧预设卡组")
        return removed

    def _log(self, line: str) -> None:
        line = line.rstrip()
        if line:
            self.logs.append(line)
            log.info("[ygo-install] %s", line)

    @property
    def _script(self) -> Path:
        return self.root / "scripts" / ("install_ygo_bridge.ps1" if os.name == "nt" else "install_ygo_bridge.sh")

    def _run_script_path(self) -> Path:
        return self.dir / ("run_bridge.ps1" if os.name == "nt" else "run_bridge.sh")

    def _command(self, script: Path, *args: str) -> list[str]:
        if os.name == "nt":
            return ["powershell", "-ExecutionPolicy", "Bypass", "-File", str(script), *args]
        return ["sh", str(script), *args]

    def _port(self) -> int:
        return int(self.plugin.ygo_cfg.get("ygo_port", 5274) or 5274)

    def _health(self) -> bool:
        try:
            import requests
            port = self._port()
            host = self.plugin.ygo_cfg.get("ygo_host", "127.0.0.1") or "127.0.0.1"
            r = requests.get(f"http://{host}:{port}/health", timeout=2)
            return r.status_code == 200
        except Exception:  # noqa: BLE001
            return False

    def status(self) -> dict:
        proc_running = self._bridge_proc is not None and self._bridge_proc.poll() is None
        health = self._health()
        return {
            "state": self.state,
            "error": self.error,
            "log": list(self.logs)[-25:],
            "dir": str(self.dir),
            "installed": self._run_script_path().exists(),
            "bridge_running": proc_running or health,
            "bridge_ok": health,
            "port": self._port(),
            "script_present": self._script.exists(),
        }

    # ---- install -----------------------------------------------------------

    def install(self, auto_start: bool = False, sid: str = "") -> tuple[bool, str]:
        with self._lock:
            if self._install_thread and self._install_thread.is_alive():
                return False, "正在安装中，请稍候"
            if not self._script.exists():
                return False, f"安装脚本缺失：{self._script}"
            # Updating a running bridge: stop the child first so the build can
            # replace its binaries (Windows locks running executables).
            if self._bridge_proc is not None and self._bridge_proc.poll() is None:
                try:
                    self.stop_bridge()
                except Exception as e:  # noqa: BLE001
                    log.warning("stop bridge before install failed: %s", e)
            self.state = "installing"
            self.error = ""
            self.logs.clear()
            self._auto_start = auto_start
            self._sid = sid
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                self._loop = None
            self._install_thread = threading.Thread(target=self._run_install, daemon=True)
            self._install_thread.start()
        return True, "开始安装（克隆 windbot → 打补丁 → .NET 8 编译 → 卡库），日志见下方"

    def _run_install(self) -> None:
        try:
            self._log(f"安装目录：{self.dir}")
            cmd = self._command(self._script, str(self.dir))
            env = dict(os.environ)
            env["YGO_BRIDGE_PORT"] = str(self._port())
            # .NET 8's default GC can fail to initialize on memory-constrained
            # Android/PRoot devices (E_OUTOFMEMORY at startup); a 1 GB build
            # cap and 512 MB runtime cap are plenty for this small bridge.
            env.setdefault("DOTNET_GCHeapHardLimit", "0x40000000")
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                cwd=str(self.root), env=env,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                self._log(line)
            code = proc.wait()
            if code != 0:
                raise RuntimeError(f"安装脚本退出码 {code}")
            if not self._run_script_path().exists():
                raise RuntimeError("安装脚本结束但未找到启动脚本")
            # Static install lists may be older than the live checker cache;
            # invalidate it and let the weekly checker reconcile when due.
            try:
                (self.dir / "preset_check.json").unlink()
            except OSError:
                pass
            self.state = "ready"
            self._log("安装完成，可以启动桥")
            try:
                if getattr(self, "_loop", None):
                    cb = getattr(self.plugin, "_ensure_preset_check_task", None)
                    if callable(cb):
                        self._loop.call_soon_threadsafe(cb)
            except Exception:  # noqa: BLE001
                pass
            if self._auto_start:
                self._log("正在自动启动桥…")
                started = self._launch_bridge()
                healthy = self._wait_healthy(45.0) if started else False
                if healthy:
                    self._notify("✅ YGO 真实引擎桥已安装并启动（127.0.0.1:5274）。"
                                 "现在可以：game_ygo op=decks 选卡/组卡 → host 建房或 join 进房 → ready → start。")
                else:
                    self._notify("⚠️ YGO 桥已安装，但启动健康检查未通过。请查看配置页日志或 bridge.log。")
            else:
                self._notify("✅ YGO 桥安装完成，可在配置页点「▶ 启动」。")
        except Exception as e:  # noqa: BLE001
            self.state = "error"
            self.error = str(e)
            self._log(f"安装失败：{e}")
            self._notify(f"⚠️ YGO 桥自动安装失败：{e}（详见配置页日志）")

    def _notify(self, text: str) -> None:
        """Tell the requesting session the install finished (never blocks)."""
        if not getattr(self, "_sid", "") or not getattr(self, "_loop", None):
            return
        try:
            asyncio.run_coroutine_threadsafe(self.plugin._send_notice(self._sid, text), self._loop)
        except Exception as e:  # noqa: BLE001
            log.warning("install notify failed: %s", e)

    # ---- bridge process ----------------------------------------------------

    def _launch_bridge(self) -> bool:
        """Spawn the bridge process (sync; shared by install and start)."""
        try:
            logfile = self.dir / "bridge.log"
            self.dir.mkdir(parents=True, exist_ok=True)
            env = dict(os.environ)
            env["YGO_BRIDGE_PORT"] = str(self._port())
            env.setdefault("DOTNET_GCHeapHardLimit", "0x20000000")
            with logfile.open("a", encoding="utf-8") as out:
                self._bridge_proc = subprocess.Popen(
                    self._command(self._run_script_path()),
                    stdout=out, stderr=subprocess.STDOUT,
                    cwd=str(self.dir), env=env,
                )
            self._log("桥进程已启动，等待健康检查…")
            return True
        except Exception as e:  # noqa: BLE001
            self._log(f"启动失败：{e}")
            return False

    async def start_bridge(self) -> dict:
        if await asyncio.to_thread(self._health):
            return {"ok": True, "message": "桥已在运行且健康", "healthy": True}
        if self._bridge_proc and self._bridge_proc.poll() is None:
            return {"ok": True, "message": "桥进程已启动，等待健康检查", "healthy": False}
        if not self._run_script_path().exists():
            return {"ok": False, "message": "尚未安装桥，请先一键安装", "healthy": False}
        if not self._launch_bridge():
            return {"ok": False, "message": "启动失败，请查看安装日志", "healthy": False}
        healthy = await asyncio.to_thread(self._wait_healthy, 45.0)
        logfile = self.dir / "bridge.log"
        return {
            "ok": healthy,
            "message": (f"桥已就绪（端口 {self._port()}）" if healthy
                        else f"桥未通过健康检查，请查看 {logfile}（可能是 .NET/卡库/端口占用）"),
            "healthy": healthy,
        }

    def _wait_healthy(self, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self._bridge_proc and self._bridge_proc.poll() is not None:
                return False
            if self._health():
                return True
            time.sleep(1.0)
        return self._health()

    def stop_bridge(self) -> dict:
        proc = self._bridge_proc
        self._bridge_proc = None
        if proc is None:
            return {"ok": True, "message": "桥未在运行（若是手动启动的进程，请自行关闭）"}
        try:
            if os.name == "nt":
                # PowerShell launcher spawns dotnet as a child; terminate the
                # whole tree so the bridge does not keep running in the background.
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=10, check=False)
            else:
                proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
            return {"ok": True, "message": "桥已停止"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": f"停止失败：{e}"}
