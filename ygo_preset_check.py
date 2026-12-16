"""Periodic legality check of upstream WindBot preset decks against 233.

233 does not publish a machine-readable banlist, so we probe each upstream
preset the same way the game client does: open a private room, submit the
deck, and read the server's deck-check verdict. Results are cached in
``<install_dir>/preset_check.json`` (weekly by default, 6h retry after a
failed attempt) and keep the installed ``out/Decks`` in sync:

- newly illegal presets are removed from ``out/Decks``;
- newly legal presets are restored from ``windbot-src/Decks``;
- user-created decks are never touched.
"""
from __future__ import annotations

import json
import os
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse

CHECK_INTERVAL = 7 * 24 * 3600
RETRY_INTERVAL = 6 * 3600
DEFAULT_SERVER = "s1.ygo233.com:233"
CACHE_NAME = "preset_check.json"
PROTOCOL_VERSION = 0x1362

_room_lock = threading.Lock()
_room_counter = 0


# ---- transport (direct or HTTP CONNECT proxy from env) --------------------

def _proxy_from_env() -> str:
    return (
        os.environ.get("YGO_PRESET_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("http_proxy")
        or ""
    ).strip()


def _parse_proxy(url: str):
    u = urlparse(url if "://" in url else "http://" + url)
    return u.hostname or "127.0.0.1", int(u.port or 8080)


def _open_direct(host: str, port: int, timeout: float):
    s = socket.create_connection((host, port), timeout=timeout)
    s.settimeout(timeout)
    return s


def _open_proxy(proxy_url: str, host: str, port: int, timeout: float):
    ph, pp = _parse_proxy(proxy_url)
    s = socket.create_connection((ph, pp), timeout=timeout)
    s.settimeout(timeout)
    req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n"
    s.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        d = s.recv(4096)
        if not d:
            s.close()
            raise OSError("proxy closed during CONNECT")
        buf += d
    if b" 200 " not in buf.split(b"\r\n", 1)[0] + b" ":
        s.close()
        raise OSError("proxy CONNECT failed: " + buf.split(b"\r\n", 1)[0][:80].decode("latin1", "ignore"))
    return s


def _parse_server(server: str):
    text = (server or DEFAULT_SERVER).strip()
    host, sep, port_s = text.rpartition(":")
    if not sep:
        return text or "s1.ygo233.com", 233
    try:
        port = int(port_s)
    except ValueError:
        port = 233
    return host or "s1.ygo233.com", port


def choose_transport(host: str, port: int, timeout: float = 6.0):
    """Pick proxy (when configured and reachable) or direct TCP."""
    proxy = _proxy_from_env()
    if proxy:
        try:
            s = _open_proxy(proxy, host, port, timeout)
            s.close()
            return ("proxy", proxy)
        except Exception:  # noqa: BLE001
            pass
    try:
        s = _open_direct(host, port, timeout)
        s.close()
        return ("direct", "")
    except Exception as e:  # noqa: BLE001
        return ("error", str(e))


# ---- YGOPro deck-check probe ---------------------------------------------

def _pkt(msg: int, body: bytes = b"") -> bytes:
    payload = bytes([msg]) + body
    return struct.pack("<H", len(payload)) + payload


def _uni20(text: str) -> bytes:
    b = str(text).encode("utf-16le")[:40]
    return b + b"\x00" * (40 - len(b))


def _read_deck(path: Path) -> dict:
    zones = {"main": [], "extra": [], "side": []}
    zone = "main"
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("#main"):
            zone = "main"
        elif line.startswith("#extra"):
            zone = "extra"
        elif line.startswith("!side"):
            zone = "side"
        elif line.isdigit():
            zones[zone].append(int(line))
    return zones


def _deck_body(zones: dict) -> bytes:
    main = zones["main"] + zones["extra"]
    side = zones["side"]
    return (struct.pack("<II", len(main), len(side))
            + b"".join(struct.pack("<i", c) for c in main + side))


def _next_room() -> str:
    global _room_counter
    with _room_lock:
        _room_counter += 1
        n = _room_counter
    return ("KP%02d%04d" % (n % 100, int(time.time() * 10) % 10000))[:18]


def _probe_zones(zones: dict, host: str, port: int, transport, timeout: float = 6.0):
    """Return ('legal'|'banned'|'error', detail) for raw main/extra/side ids."""
    if not zones.get("main"):
        return ("error", "empty deck")
    try:
        kind, value = transport
        if kind == "proxy":
            s = _open_proxy(value, host, port, timeout)
        else:
            s = _open_direct(host, port, timeout)
        s.settimeout(timeout)
        try:
            s.sendall(_pkt(0x10, _uni20("DeckCheck")))
            room = _next_room()
            join = (struct.pack("<H", PROTOCOL_VERSION) + b"\xAA\xBB" + struct.pack("<I", 0)
                    + _uni20(room) + struct.pack("<I", 0x000B0029))
            s.sendall(_pkt(0x12, join))
            buf = b""
            joined = False
            deadline = time.time() + 4.0
            while time.time() < deadline and not joined:
                try:
                    data = s.recv(65536)
                except socket.timeout:
                    break
                if not data:
                    return ("error", "closed before join")
                buf += data
                off = 0
                while off + 2 <= len(buf):
                    ln = int.from_bytes(buf[off:off + 2], "little")
                    if off + 2 + ln > len(buf):
                        break
                    pl = buf[off + 2:off + 2 + ln]
                    off += 2 + ln
                    if pl and pl[0] == 0x13:
                        joined = True
                buf = buf[off:]
            if not joined:
                return ("error", "join timeout")
            s.sendall(_pkt(0x02, _deck_body(zones)))
            buf = b""
            deadline = time.time() + 3.0
            while time.time() < deadline:
                try:
                    data = s.recv(65536)
                except socket.timeout:
                    break
                if not data:
                    break
                buf += data
                off = 0
                while off + 2 <= len(buf):
                    ln = int.from_bytes(buf[off:off + 2], "little")
                    if off + 2 + ln > len(buf):
                        break
                    pl = buf[off + 2:off + 2 + ln]
                    off += 2 + ln
                    if not pl:
                        continue
                    if pl[0] == 0x21 and len(pl) > 1 and (pl[1] & 0x0F) == 9:
                        return ("legal", "")
                    if pl[0] == 0x02:
                        code = int.from_bytes(pl[5:9], "little") if len(pl) >= 9 else 0
                        return ("banned", f"type={code >> 28} card={code & 0x0FFFFFFF}")
                buf = buf[off:]
            return ("error", "no verdict")
        finally:
            try:
                s.sendall(_pkt(0x13))
            except Exception:  # noqa: BLE001
                pass
            try:
                s.close()
            except Exception:  # noqa: BLE001
                pass
    except Exception as e:  # noqa: BLE001
        return ("error", f"{type(e).__name__}: {str(e)[:120]}")


def probe_deck(path: Path, host: str, port: int, transport, timeout: float = 6.0):
    """Return ('legal'|'banned'|'error', detail)."""
    try:
        zones = _read_deck(path)
    except Exception as e:  # noqa: BLE001
        return ("error", f"{type(e).__name__}: {str(e)[:120]}")
    return _probe_zones(zones, host, port, transport, timeout)


def _int_zones(zones: dict) -> dict:
    out = {}
    for zone in ("main", "extra", "side"):
        vals = []
        for raw in (zones.get(zone) or []):
            try:
                vals.append(int(raw))
            except (TypeError, ValueError):
                continue
        out[zone] = vals
    return out


def check_deck_zones(zones: dict, server: str = DEFAULT_SERVER, timeout: float = 6.0):
    """Validate a user/bot-built deck against the live server banlist.

    Returns {ok, status: legal|banned|error, card_id, error_type, detail, server}.
    """
    z = _int_zones(zones)
    host, port = _parse_server(server)
    transport = choose_transport(host, port, timeout=min(4.0, timeout))
    if transport[0] == "error":
        return {"ok": False, "status": "error", "error": f"无法连接 {server}：{transport[1]}",
                "server": server}
    status, detail = _probe_zones(z, host, port, transport, timeout)
    if status == "error" and transport[0] == "proxy":
        try:
            s = _open_direct(host, port, timeout)
            s.close()
            status, detail = _probe_zones(z, host, port, ("direct", ""), timeout)
        except Exception:  # noqa: BLE001
            pass
    if status == "legal":
        return {"ok": True, "status": "legal", "server": server, "detail": ""}
    if status == "banned":
        import re
        m = re.match(r"type=(\d+) card=(\d+)", detail)
        return {"ok": True, "status": "banned", "server": server,
                "error_type": int(m.group(1)) if m else 0,
                "card_id": int(m.group(2)) if m else 0, "detail": detail}
    return {"ok": False, "status": "error", "error": detail, "server": server}


# ---- cache + reconciliation ----------------------------------------------

def cache_path(install_dir) -> Path:
    return Path(install_dir) / CACHE_NAME


def load_cache(install_dir):
    p = cache_path(install_dir)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _write_cache(install_dir, data: dict) -> None:
    p = cache_path(install_dir)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
    except Exception:  # noqa: BLE001
        pass


def is_due(install_dir, now: float | None = None) -> bool:
    cache = load_cache(install_dir)
    if not cache:
        return True
    try:
        ts = float(cache.get("checked_at") or 0)
    except (TypeError, ValueError):
        return True
    if ts <= 0:
        return True
    now = time.time() if now is None else float(now)
    interval = CHECK_INTERVAL if cache.get("ok") else RETRY_INTERVAL
    return (now - ts) >= interval


def _shipped_names(filename: str) -> set[str]:
    p = Path(__file__).resolve().parent / "ygo_bridge" / filename
    try:
        return {line.strip() for line in p.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.strip().startswith("#")}
    except Exception:  # noqa: BLE001
        return set()


def check_presets(install_dir, server: str = DEFAULT_SERVER, probe_fn=None,
                  now: float | None = None, max_workers: int = 4) -> dict:
    """Probe upstream presets and reconcile installed preset files + cache."""
    install_dir = Path(install_dir)
    now = time.time() if now is None else float(now)
    server = (server or DEFAULT_SERVER).strip() or DEFAULT_SERVER
    src = install_dir / "windbot-src" / "Decks"
    if not src.is_dir():
        return {"ok": False, "error": f"未找到 windbot-src/Decks：{src}", "checked_at": now}
    candidates = sorted(p.name for p in src.glob("*.ydk") if p.is_file())
    if not candidates:
        return {"ok": False, "error": "上游预设目录为空", "checked_at": now}

    prev = load_cache(install_dir) or {}
    prev_legal = set(prev.get("legal") or []) or _shipped_names("preset_decks.txt")
    prev_removed = set(prev.get("removed") or []) or _shipped_names("removed_presets.txt")

    results: dict[str, tuple[str, str]] = {}
    if probe_fn is not None:
        for name in candidates:
            try:
                results[name] = probe_fn(name, src / name)
            except Exception as e:  # noqa: BLE001
                results[name] = ("error", str(e)[:120])
    else:
        host, port = _parse_server(server)
        transport = choose_transport(host, port)
        if transport[0] == "error":
            err = f"无法连接 {server}：{transport[1]}"
            cache = {"ok": False, "error": err, "checked_at": now, "server": server,
                     "legal": sorted(prev_legal), "removed": sorted(prev_removed),
                     "errors": {}, "restored": [], "deleted": [], "total": len(candidates)}
            _write_cache(install_dir, cache)
            return cache
        workers = max(1, min(6, int(max_workers or 4)))

        def run_batch(tr):
            out = {}
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = {pool.submit(probe_deck, src / name, host, port, tr): name
                        for name in candidates}
                for fut in as_completed(futs):
                    name = futs[fut]
                    try:
                        out[name] = fut.result()
                    except Exception as e:  # noqa: BLE001
                        out[name] = ("error", str(e)[:120])
            return out

        results = run_batch(transport)
        if transport[0] == "proxy" and all(
                results.get(n, ("error", ""))[0] == "error" for n in candidates):
            # Env proxy exists but cannot carry YGO traffic: retry direct once.
            try:
                s = _open_direct(host, port, 6.0)
                s.close()
                direct = run_batch(("direct", ""))
                if any(direct.get(n, ("error", ""))[0] != "error" for n in candidates):
                    results = direct
            except Exception:  # noqa: BLE001
                pass

    errors: dict[str, str] = {}
    new_legal: set[str] = set()
    for name in candidates:
        status, detail = results.get(name, ("error", "no result"))
        if status == "legal":
            new_legal.add(name)
        elif status == "banned":
            pass
        else:
            errors[name] = detail
            if name in prev_legal:
                new_legal.add(name)
    new_removed = set(candidates) - new_legal

    if all(results.get(n, ("error", ""))[0] == "error" for n in candidates):
        cache = {"ok": False, "error": "全部预设探测失败（网络/服务器不可达）",
                 "checked_at": now, "server": server, "legal": sorted(prev_legal),
                 "removed": sorted(prev_removed), "errors": errors,
                 "restored": [], "deleted": [], "total": len(candidates)}
        _write_cache(install_dir, cache)
        return cache

    out_decks = install_dir / "out" / "Decks"
    default_bytes = b""
    try:
        default_bytes = (Path(__file__).resolve().parent / "ygo_bridge" / "default_deck.ydk").read_bytes()
    except Exception:  # noqa: BLE001
        pass
    restored: list[str] = []
    deleted: list[str] = []
    for name in candidates:
        srcp = src / name
        dstp = out_decks / name
        if name in new_legal:
            if not dstp.exists():
                try:
                    out_decks.mkdir(parents=True, exist_ok=True)
                    dstp.write_bytes(srcp.read_bytes())
                    restored.append(name)
                except OSError:
                    pass
        else:
            if dstp.exists():
                try:
                    if default_bytes and dstp.read_bytes() == default_bytes:
                        continue
                    dstp.unlink()
                    deleted.append(name)
                except OSError:
                    pass

    cache = {
        "ok": True,
        "checked_at": now,
        "server": server,
        "legal": sorted(new_legal),
        "removed": sorted(new_removed),
        "errors": errors,
        "restored": sorted(restored),
        "deleted": sorted(deleted),
        "total": len(candidates),
    }
    _write_cache(install_dir, cache)
    return cache
