"""Game screenshots + YGO board renderer (pure Pillow, no network).

Used by:
- the main-LLM tools (`game_inspect(scope="screenshot")`,
  `game_ygo_duel(..., screenshot=true)`) so the bot can attach a picture when
  reporting progress to the user;
- the notify router (optional screenshot attached to need_input events);
- the WebUI live view (streams the GBA framebuffer / YGO board to the page).

The renderer works offline from a bridge snapshot dict, so it is unit-testable
without a real YGO bridge. Fonts are discovered at runtime; when no CJK font is
installed the renderer falls back to English labels (and default bitmap font).
"""
from __future__ import annotations

import io
import logging
import os
import threading
from functools import lru_cache
from typing import Any, Optional

log = logging.getLogger("kira_game_agent.shots")

# Pillow/FreeType font objects are shared across threads (live view polls and
# tool screenshots can overlap). Serialize rendering/encoding; it is cheap.
_PIL_LOCK = threading.RLock()

FONT_CANDIDATES = [
    # Linux
    "/usr/share/fonts/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/wqy-microhei/wqy-microhei.ttc",
    "/usr/share/fonts/wqy-zenhei/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    # Windows
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc",
    # macOS
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    # Android
    "/system/fonts/NotoSansCJK-Regular.ttc",
    "/system/fonts/NotoSansSC-Regular.otf",
    "/system/fonts/NotoSansCJKsc-Regular.otf",
    "/system/fonts/DroidSansFallback.ttf",
    "/system/fonts/DroidSansFallbackFull.ttf",
]


def _font_has_cjk(font) -> bool:
    """True when the font really has a glyph for a CJK ideograph."""
    try:
        a = bytes(font.getmask("王", mode="L"))
        b = bytes(font.getmask("\ue000", mode="L"))
        return bool(a) and a != b
    except Exception:  # noqa: BLE001
        return False


@lru_cache(maxsize=1)
def _font_source() -> tuple[Optional[str], bool]:
    """Locate a usable font: env override, then candidates; returns (path, cjk)."""
    candidates: list[str] = []
    env_font = os.environ.get("KIRA_SHOT_FONT", "").strip()
    if env_font:
        candidates.append(env_font)
    candidates.extend(FONT_CANDIDATES)
    from PIL import ImageFont
    first_ok: Optional[str] = None
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            f = ImageFont.truetype(path, 18)
        except Exception:  # noqa: BLE001
            continue
        if _font_has_cjk(f):
            return path, True
        if first_ok is None:
            first_ok = path
    # No CJK font: try a plain Latin font for readable English fallback.
    for path in (
        "/usr/share/fonts/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ):
        if os.path.isfile(path):
            return path, False
    return first_ok, False


@lru_cache(maxsize=32)
def get_font(size: int):
    from PIL import ImageFont
    path, _ = _font_source()
    if path:
        try:
            return ImageFont.truetype(path, size)
        except Exception:  # noqa: BLE001
            pass
    return ImageFont.load_default()


def has_cjk_font() -> bool:
    return bool(_font_source()[1])


def _t(zh: str, en: str) -> str:
    return zh if has_cjk_font() else en


# ---- framebuffer -> PNG ----------------------------------------------------


def encode_rgb_png(rgb: bytes, width: int, height: int, scale: int = 2) -> bytes:
    """Encode raw RGB bytes as PNG, nearest-neighbour upscaled by `scale`."""
    from PIL import Image
    with _PIL_LOCK:
        im = Image.frombytes("RGB", (int(width), int(height)), rgb)
        scale = max(1, int(scale or 1))
        if scale > 1:
            im = im.resize((im.width * scale, im.height * scale), Image.NEAREST)
        buf = io.BytesIO()
        # optimize=True is ~3x slower on Pillow; compress_level=3 is a good
        # latency/size trade-off for 4 fps live frames and chat images.
        im.save(buf, format="PNG", compress_level=3)
        return buf.getvalue()


def frame_to_png(frame: dict, scale: int = 2) -> Optional[bytes]:
    if not isinstance(frame, dict):
        return None
    rgb = frame.get("rgb")
    w = int(frame.get("width") or 0)
    h = int(frame.get("height") or 0)
    if (not isinstance(rgb, (bytes, bytearray)) or w <= 0 or h <= 0 or w > 1024 or h > 1024
            or len(rgb) < w * h * 3):
        return None
    try:
        return encode_rgb_png(bytes(rgb[: w * h * 3]), w, h, scale)
    except Exception as e:  # noqa: BLE001
        log.warning("frame_to_png failed: %s", e)
        return None


# ---- YGO board renderer ----------------------------------------------------

BOARD_W = 860
PANEL_W = 340
CANVAS_W = BOARD_W + PANEL_W
CANVAS_H = 900

SLOT_W = 150
SLOT_H = 104
SLOT_GAP = 8
SLOT_X0 = 20

ROW_OPP_BACK = 104
ROW_OPP_MON = 242
CENTER_Y = 358
ROW_MY_MON = 438
ROW_MY_BACK = 576
ROW_MY_HAND = 714

COL_BG = (15, 19, 24)
COL_BOARD = (21, 27, 35)
COL_PANEL = (18, 23, 30)
COL_SLOT = (26, 34, 44)
COL_BORDER = (58, 72, 90)
COL_TEXT = (230, 236, 244)
COL_DIM = (140, 152, 168)
COL_ACC = (79, 156, 249)
COL_OK = (63, 184, 107)
COL_WARN = (229, 161, 60)
COL_ERR = (224, 85, 85)

TYPE_FILL = {
    "monster": (116, 76, 42),
    "spell": (40, 94, 70),
    "trap": (104, 52, 96),
}
TYPE_EDGE = {
    "monster": (206, 150, 76),
    "spell": (80, 168, 126),
    "trap": (176, 100, 166),
}


def _card_dict(card: Any) -> dict:
    if isinstance(card, dict):
        return card
    if isinstance(card, str):
        return {"name": card}
    return {}


def _card_name(card: Any) -> str:
    c = _card_dict(card)
    return str(c.get("name") or c.get("card") or "?")


def _card_type(card: dict) -> str:
    t = str(card.get("type") or "").lower()
    if t in ("monster", "spell", "trap"):
        return t
    name = str(card.get("name") or "")
    if any(card.get(k) is not None for k in ("atk", "def", "level", "rank", "link_rating")):
        return "monster"
    if "魔" in name or "spell" in name.lower():
        return "spell"
    if "罠" in name or "陷阱" in name or "trap" in name.lower():
        return "trap"
    return "monster"


def _pos_short(pos: str) -> str:
    p = str(pos or "").lower()
    if "face-down" in p or p == "set":
        if "def" in p:
            return _t("里侧守备", "Set DEF")
        if "atk" in p or "attack" in p:
            return _t("里侧攻击", "Set ATK")
        return _t("里侧", "Set")
    if "def" in p:
        return _t("守", "DEF")
    if "atk" in p or "attack" in p:
        return _t("攻", "ATK")
    return ""


def _wrap_lines(draw, text: str, font, max_width: int, max_lines: int = 2) -> list[str]:
    """Greedy wrap that works for CJK (char-level) and Latin (word-level)."""
    text = str(text or "").strip()
    if not text:
        return []
    lines: list[str] = []
    cur = ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            if len(lines) >= max_lines:
                break
            continue
        test = cur + ch
        try:
            w = draw.textlength(test, font=font)
        except Exception:  # noqa: BLE001
            w = len(test) * 10
        if w > max_width and cur:
            lines.append(cur)
            cur = ch
            if len(lines) >= max_lines:
                break
        else:
            cur = test
    if cur and len(lines) < max_lines:
        lines.append(cur)
    if lines and len(lines) == max_lines:
        last = lines[-1]
        joined_len = sum(len(x) for x in lines)
        if joined_len < len(text.replace("\n", "")):
            while last and draw.textlength(last + "…", font=font) > max_width:
                last = last[:-1]
            lines[-1] = last + "…"
    return lines


def _draw_card(draw, x: int, y: int, card: Any, w: int = SLOT_W, h: int = SLOT_H,
               highlight: bool = False) -> None:
    c = _card_dict(card)
    hidden = bool(c.get("hidden")) or str(c.get("position", "")).startswith("face-down") \
        or c.get("name") == "里侧卡"
    ctype = _card_type(c)
    if hidden:
        fill = (38, 50, 66)
        edge = COL_ACC if highlight else (78, 96, 120)
    else:
        fill = TYPE_FILL.get(ctype, (70, 70, 78))
        edge = COL_ACC if highlight else TYPE_EDGE.get(ctype, COL_BORDER)
    draw.rounded_rectangle([x, y, x + w, y + h], radius=8, fill=fill, outline=edge,
                           width=3 if highlight else 2)
    name_font = get_font(13)
    small = get_font(11)
    if hidden:
        pos = _pos_short(c.get("position", "face-down")) or _t("里侧", "Set")
        draw.text((x + 10, y + 12), _t("里侧卡", "Face-down"), font=name_font, fill=COL_TEXT)
        draw.text((x + 10, y + 34), pos, font=small, fill=COL_DIM)
        z = str(c.get("zone") or "").lower()
        if z in ("monster", "spell"):
            draw.text((x + 10, y + h - 22),
                      _t("怪兽区" if z == "monster" else "魔陷区",
                         "Monster" if z == "monster" else "S/T"),
                      font=small, fill=(180, 196, 214))
        return
    name = str(c.get("name") or "?")
    lines = _wrap_lines(draw, name, name_font, w - 18, max_lines=3)
    ty = y + 8
    for ln in lines:
        draw.text((x + 9, ty), ln, font=name_font, fill=COL_TEXT)
        ty += 16
    badge = []
    if c.get("level"):
        badge.append(f"Lv{c['level']}")
    elif c.get("rank"):
        badge.append(f"Rk{c['rank']}")
    if c.get("link_rating"):
        badge.append(f"L{c['link_rating']}")
    pos = _pos_short(c.get("position", ""))
    if pos:
        badge.append(pos)
    if badge:
        btxt = " ".join(str(b) for b in badge)
        try:
            bw = draw.textlength(btxt, font=small)
        except Exception:  # noqa: BLE001
            bw = len(btxt) * 6
        draw.text((x + w - bw - 8, y + 6), btxt, font=small, fill=(255, 236, 190))
    if ctype == "monster":
        atk = c.get("atk")
        df = c.get("def")
        if atk is not None or df is not None:
            stat = f"{atk if atk is not None else '?'}/{df if df is not None else '?'}"
            draw.text((x + 9, y + h - 22), stat, font=small, fill=(255, 244, 214))
    else:
        label = _t("魔法", "Spell") if ctype == "spell" else _t("陷阱", "Trap")
        draw.text((x + 9, y + h - 22), label, font=small, fill=(220, 240, 228))


def _draw_row(draw, y: int, cards: list, title: str = "", count_hint: str = "") -> None:
    cards = list(cards or [])
    extra = len(cards) - 5
    if title:
        f = get_font(12)
        hint = count_hint or (f"(+{extra})" if extra > 0 else "")
        draw.text((SLOT_X0, y - 20), title + (f"  {hint}" if hint else ""),
                  font=f, fill=COL_DIM)
    cards = cards[:5]
    for i in range(5):
        sx = SLOT_X0 + i * (SLOT_W + SLOT_GAP)
        if i < len(cards):
            _draw_card(draw, sx, y, cards[i])
        else:
            draw.rounded_rectangle([sx, y, sx + SLOT_W, y + SLOT_H], radius=8,
                                   fill=COL_SLOT, outline=COL_BORDER, width=1)


def _draw_hand(draw, y: int, cards: list) -> None:
    f = get_font(12)
    draw.text((SLOT_X0, y - 20), _t("手牌", "Hand") + f"  {len(cards)}", font=f, fill=COL_DIM)
    n = min(len(cards), 6)
    if n == 0:
        draw.rounded_rectangle([SLOT_X0, y, SLOT_X0 + SLOT_W, y + SLOT_H], radius=8,
                               fill=COL_SLOT, outline=COL_BORDER, width=1)
        return
    gap = 6
    w = min(SLOT_W, (BOARD_W - SLOT_X0 * 2 - gap * (n - 1)) // n)
    h = SLOT_H + 12
    for i in range(n):
        sx = SLOT_X0 + i * (w + gap)
        _draw_card(draw, sx, y, cards[i], w=w, h=h)


def _count_badge(draw, x: int, y: int, label: str, value: Any) -> int:
    f = get_font(12)
    txt = f"{label} {value}"
    try:
        tw = draw.textlength(txt, font=f)
    except Exception:  # noqa: BLE001
        tw = len(txt) * 7
    draw.rounded_rectangle([x, y, x + tw + 16, y + 24], radius=6, fill=(30, 38, 50),
                           outline=COL_BORDER)
    draw.text((x + 8, y + 4), txt, font=f, fill=COL_TEXT)
    return x + int(tw) + 24


def render_ygo_board(snapshot: Optional[dict], max_options: int = 16) -> bytes:
    """Render a YGO snapshot (room / duel) into a PNG image."""
    with _PIL_LOCK:
        return _render_ygo_board_locked(snapshot, max_options)


def _render_ygo_board_locked(snapshot: Optional[dict], max_options: int = 16) -> bytes:
    from PIL import Image, ImageDraw

    snap = snapshot if isinstance(snapshot, dict) else {}
    room = snap.get("room") if isinstance(snap.get("room"), dict) else {}
    g = snap.get("game") if isinstance(snap.get("game"), dict) else {}
    stage = str(snap.get("stage") or "")
    has_duel = g.get("has_duel")
    if has_duel is None:
        has_duel = bool(g.get("is_duel_active") or "turn" in g or "my_lp" in g)

    img = Image.new("RGB", (CANVAS_W, CANVAS_H), COL_BG)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, BOARD_W - 1, CANVAS_H], fill=COL_BOARD)
    d.rectangle([BOARD_W, 0, CANVAS_W - 1, CANVAS_H], fill=COL_PANEL)
    d.line([BOARD_W, 0, BOARD_W, CANVAS_H], fill=COL_BORDER, width=2)

    f_title = get_font(18)
    f_body = get_font(14)
    f_small = get_font(12)
    room_name = str(room.get("name") or "")
    players = room.get("players") or []
    opp_name = str(g.get("opponent") or "")
    if not opp_name and len(players) >= 2:
        opp_name = str(players[1] if room.get("is_host") else players[0])
    head_bits = [_t("游戏王", "YGO")]
    if room_name:
        head_bits.append(_t("房间", "Room") + f" {room_name}")
    if opp_name:
        head_bits.append(_t("对手", "Opp") + f" {opp_name}")
    d.text((SLOT_X0, 12), "  ·  ".join(head_bits), font=f_title, fill=COL_TEXT)
    if stage:
        st = _t("阶段", "Stage") + f" {stage}"
        tw = d.textlength(st, font=f_small)
        d.text((BOARD_W - tw - 18, 18), st, font=f_small, fill=COL_DIM)

    if not has_duel or "my_lp" not in g:
        y = 90
        d.text((SLOT_X0, y), _t("等待对局", "Waiting for duel"), font=get_font(26), fill=COL_ACC)
        y += 50
        d.text((SLOT_X0, y), _t("房间", "Room") + f": {room_name or '-'}", font=f_body, fill=COL_TEXT)
        y += 28
        if players:
            d.text((SLOT_X0, y), _t("玩家", "Players") + ": " + ", ".join(str(p) for p in players),
                   font=f_body, fill=COL_TEXT)
            y += 28
        ready = room.get("ready")
        if isinstance(ready, dict) and ready:
            txt = _t("准备", "Ready") + ": " + ", ".join(
                f"{k} {'✓' if v else '✗'}" for k, v in ready.items())
            d.text((SLOT_X0, y), txt, font=f_body, fill=COL_OK)
            y += 28
        if room.get("is_host") is not None:
            d.text((SLOT_X0, y), _t("我方", "Side") + ": " +
                   (_t("房主", "Host") if room.get("is_host") else _t("参与者", "Guest")),
                   font=f_body, fill=COL_DIM)
            y += 28
        if g.get("winner"):
            d.text((SLOT_X0, y), _t("胜者", "Winner") + f": {g.get('winner')}",
                   font=f_body, fill=COL_WARN)
        opts = g.get("legal_actions") or []
        _draw_options_panel(d, g, opts, max_options, preduel=True)
    else:
        my_lp = g.get("my_lp", "?")
        op_lp = g.get("op_lp", "?")
        turn = g.get("turn", "?")
        phase_raw = str(g.get("phase") or "?")
        phase_zh = {
            "draw": "抽卡阶段", "standby": "准备阶段", "main1": "主要阶段1",
            "battle": "战斗阶段", "main2": "主要阶段2", "end": "结束阶段",
        }.get(phase_raw, phase_raw)
        phase_txt = _t(phase_zh, phase_raw)
        my_turn = bool(g.get("is_my_turn"))

        x = SLOT_X0
        x = _count_badge(d, x, 46, _t("对手手牌", "Opp hand"),
                         g.get("opponent_hand_count", "?"))
        x = _count_badge(d, x, 46, _t("对手卡组", "Opp deck"), g.get("op_deck_count", "?"))
        lp_txt = f"LP {op_lp}"
        d.rounded_rectangle([BOARD_W - 140, 44, BOARD_W - 18, 72], radius=6,
                            fill=(40, 30, 34), outline=COL_ERR, width=2)
        d.text((BOARD_W - 128, 50), lp_txt, font=get_font(16), fill=(255, 200, 200))

        _draw_row(d, ROW_OPP_BACK, g.get("field_op_spell") or _split_field(g.get("field_op"), "spell"),
                  _t("对方 魔法·陷阱区", "Opp S/T"))
        _draw_row(d, ROW_OPP_MON, g.get("field_op_monster") or _split_field(g.get("field_op"), "monster"),
                  _t("对方 怪兽区", "Opp Monsters"))

        d.rectangle([0, CENTER_Y - 4, BOARD_W, CENTER_Y + 40], fill=(26, 34, 46))
        turn_txt = _t("回合", "Turn") + f" {turn}  ·  {phase_txt}  ·  " + (
            _t("我方行动", "Your turn") if my_turn else _t("对手行动", "Opponent turn"))
        d.text((SLOT_X0, CENTER_Y + 8), turn_txt, font=get_font(16),
               fill=COL_OK if my_turn else COL_WARN)
        if g.get("response_window"):
            rt = _t("⚠ 等待响应（连锁/跳过）", "! Response window")
            tw = d.textlength(rt, font=f_small)
            d.text((BOARD_W - tw - 18, CENTER_Y + 12), rt, font=f_small, fill=COL_WARN)
        if g.get("is_duel_active") is False and g.get("winner"):
            wt = _t("对局结束 胜者", "Duel over, winner") + f" {g.get('winner')}"
            tw = d.textlength(wt, font=f_body)
            d.text(((BOARD_W - tw) / 2, CENTER_Y + 12), wt, font=f_body, fill=COL_ACC)

        _draw_row(d, ROW_MY_MON, g.get("field_my_monster") or _split_field(g.get("field_my"), "monster"),
                  _t("我方 怪兽区", "My Monsters"))
        _draw_row(d, ROW_MY_BACK, g.get("field_my_spell") or _split_field(g.get("field_my"), "spell"),
                  _t("我方 魔法·陷阱区", "My S/T"))
        _draw_hand(d, ROW_MY_HAND, g.get("hand") or [])

        x = SLOT_X0
        x = _count_badge(d, x, CANVAS_H - 32, _t("卡组", "Deck"), g.get("deck_count", "?"))
        x = _count_badge(d, x, CANVAS_H - 32, _t("额外", "Extra"), len(g.get("extra_deck") or []))
        x = _count_badge(d, x, CANVAS_H - 32, _t("墓地", "GY"), len(g.get("grave_my") or []))
        x = _count_badge(d, x, CANVAS_H - 32, _t("除外", "Ban"), len(g.get("banished_my") or []))
        d.rounded_rectangle([BOARD_W - 140, CANVAS_H - 36, BOARD_W - 18, CANVAS_H - 8],
                            radius=6, fill=(28, 46, 34), outline=COL_OK, width=2)
        d.text((BOARD_W - 128, CANVAS_H - 30), f"LP {my_lp}", font=get_font(16),
               fill=(200, 255, 214))

        opts = g.get("legal_actions") or []
        _draw_options_panel(d, g, opts, max_options)

    d.text((BOARD_W + 16, 14), _t("对局状态", "Duel info"), font=f_title, fill=COL_ACC)
    if has_duel and "my_lp" in g:
        lines = [
            _t("对手", "Opponent") + f": {opp_name or '-'}",
            _t("我方 LP", "My LP") + f": {g.get('my_lp', '?')}",
            _t("对方 LP", "Opp LP") + f": {g.get('op_lp', '?')}",
            _t("手牌", "Hand") + f": {len(g.get('hand') or [])}  " +
            _t("卡组", "Deck") + f": {g.get('deck_count', '?')}",
        ]
        logs = g.get("public_log") or []
        y = 44
        for ln in lines:
            d.text((BOARD_W + 16, y), ln, font=f_small, fill=COL_DIM)
            y += 18
        if logs:
            y += 6
            d.text((BOARD_W + 16, y), _t("最近日志", "Recent log"), font=f_small, fill=COL_ACC)
            y += 18
            for raw in logs[-3:]:
                for ln in _wrap_lines(d, str(raw), f_small, PANEL_W - 32, max_lines=2):
                    d.text((BOARD_W + 16, y), ln, font=f_small, fill=COL_DIM)
                    y += 15
                y += 2

    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=3)
    return buf.getvalue()


def _split_field(field: Any, kind: str) -> list:
    """Split a flat field list into monster / spell-trap rows when the bridge
    does not provide separate arrays.

    The bridge tags every field card with `zone` (monster | spell) — that is
    the only reliable source for face-down cards, whose identity/type is
    hidden from the opponent. Fall back to card type for older bridges/mocks
    that only send the flat list.
    """
    out = []
    cards = list(field or [])
    has_zone = any(isinstance(c, dict) and str(c.get("zone") or "").lower() in ("monster", "spell")
                   for c in cards)
    for c in cards:
        cd = _card_dict(c)
        z = str(cd.get("zone") or "").lower()
        if has_zone:
            t = z if z in ("monster", "spell") else _card_type(cd)
        else:
            t = _card_type(cd)
        if kind == "monster" and t == "monster":
            out.append(c)
        elif kind == "spell" and t != "monster":
            out.append(c)
    return out


def _draw_options_panel(draw, g: dict, opts: list, max_options: int, preduel: bool = False) -> None:
    f_head = get_font(16)
    f_opt = get_font(13)
    f_small = get_font(12)
    x = BOARD_W + 16
    w = PANEL_W - 32
    # Non-preduel: right-panel lines + up to 3 two-line logs end around y≈236.
    y = 248 if not preduel else 64
    decision = g.get("decision") if isinstance(g.get("decision"), dict) else {}
    hint = str(decision.get("hint") or "")
    if preduel:
        hint = hint or _t("等待房主开始对局", "Waiting for the host to start")
    title = _t("合法选项", "Legal options") + f" ({len(opts)})"
    draw.text((x, y), title, font=f_head, fill=COL_ACC)
    y += 28
    if hint:
        for ln in _wrap_lines(draw, hint, f_small, w, max_lines=2):
            draw.text((x, y), ln, font=f_small, fill=COL_DIM)
            y += 16
        y += 4
    multi = g.get("multi_select") if isinstance(g.get("multi_select"), dict) else None
    if multi:
        mt = _t("多选", "Multi") + f": {multi.get('min')}~{multi.get('max')}"
        draw.text((x, y), mt, font=f_small, fill=COL_WARN)
        y += 18
    from .ygo_ops import describe_option, option_id
    shown = 0
    for i, action in enumerate(opts):
        if shown >= max_options:
            draw.text((x, y), f"… +{len(opts) - shown}", font=f_small, fill=COL_DIM)
            break
        if not isinstance(action, dict):
            continue
        oid = option_id(action, i)
        try:
            line = describe_option(oid, action, with_effect=False)
        except Exception:  # noqa: BLE001
            line = f"#{oid} {action.get('action', '?')} {action.get('card', '')}"
        lines = _wrap_lines(draw, line, f_opt, w - 14, max_lines=2)
        row_h = 20 * len(lines) + 6
        draw.rounded_rectangle([x, y, x + w, y + row_h], radius=5, fill=(28, 36, 48),
                               outline=(48, 60, 78))
        yy = y + 4
        for ln in lines:
            draw.text((x + 8, yy), ln, font=f_opt, fill=COL_TEXT)
            yy += 19
        y += row_h + 4
        shown += 1
        if y > CANVAS_H - 60:
            break
