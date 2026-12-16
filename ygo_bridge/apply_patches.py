#!/usr/bin/env python3
"""Apply the KiraYgoBridge patch set to a ProjectIgnis/windbot checkout.

Idempotent, anchor-checked: every replacement must match exactly once or the
script aborts (so an upstream change can never silently produce a broken
build). Tested against ProjectIgnis/windbot @ bffe6b6 (2026-08).

Usage: python3 bridge/apply_patches.py /path/to/windbot
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(sys.argv[1]) if len(sys.argv) > 1 else None
if ROOT is None or not (ROOT / "Game" / "GameBehavior.cs").exists():
    print("usage: python3 bridge/apply_patches.py /path/to/windbot")
    sys.exit(2)

LOG = []


def replace(path: Path, old: str, new: str, count: int = 1) -> None:
    text = path.read_text(encoding="utf-8-sig")
    if new.strip() in text:
        LOG.append(f"skip (already patched): {path.name}: {old[:48]!r}")
        return
    occurrences = text.count(old)
    if occurrences != count:
        raise SystemExit(f"ANCHOR FAILED {path}: found {occurrences}x (want {count}): {old[:110]!r}")
    text = text.replace(old, new, count)
    path.write_text(text, encoding="utf-8")
    LOG.append(f"patched {path.name}: {old[:56]!r}")


def insert_before(path: Path, anchor: str, block: str) -> None:
    replace(path, anchor, block + anchor)

def migrate(path: Path, old: str, new: str) -> None:
    """One-way upgrade for a previously patched checkout.

    Unlike replace(), this does not skip when the new text is already present
    as a substring: it removes the leftover old block written by older plugin
    versions so an existing windbot-src install upgrades cleanly.
    """
    text = path.read_text(encoding="utf-8-sig")
    if old not in text:
        return
    occurrences = text.count(old)
    if occurrences != 1:
        raise SystemExit(f"ANCHOR FAILED (migrate) {path}: found {occurrences}x: {old[:110]!r}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    LOG.append(f"migrated {path.name}: {old[:56]!r}")


# ---- 1. SQLite driver: Mono.Data.Sqlite -> Microsoft.Data.Sqlite (.NET 8) ----
for rel in ("ExecutorBase/YGOSharp.OCGWrapper/CardsManager.cs",
            "ExecutorBase/YGOSharp.OCGWrapper/NamedCardsManager.cs"):
    path = ROOT / rel
    if path.exists():
        replace(path, "using Mono.Data.Sqlite;", "using Microsoft.Data.Sqlite;")

# ---- 2. GameClient: expose the behavior for the bridge ---------------------
client = ROOT / "Game" / "GameClient.cs"
insert_before(client, "        public void Start()",
              "        public GameBehavior Behavior => _behavior;\n\n")

# ---- 2b. protocol version fields (EDOPro 233 server expects PRO_VERSION in
#          JoinGame.version and EDOPro CLIENT_VERSION in JoinGame.version2) ----
info_file = ROOT / "WindBotInfo.cs"
replace(info_file,
        "        public int Version { get; set; }",
        "        public int Version { get; set; }\n"
        "        public int ClientVersion { get; set; }")
replace(info_file,
        "            Version = 40|1<<8|10<<16;",
        "            Version = 0x1362;\n"
        "            ClientVersion = 41 | (11 << 16);")
replace(client,
        "        private int _proVersion;",
        "        private int _proVersion;\n"
        "        private int _clientVersion;")
replace(client,
        "            _proVersion = Info.Version;",
        "            _proVersion = Info.Version;\n"
        "            _clientVersion = Info.ClientVersion == 0 ? (41 | (11 << 16)) : Info.ClientVersion;")
replace(client,
        "                packet.Write((short)_proVersion);",
        "                packet.Write((ushort)_proVersion);")
replace(client,
        "                packet.WriteUnicode(_roomInfo, 20);\n"
        "                packet.Write(_proVersion);",
        "                packet.WriteUnicode(_roomInfo, 20);\n"
        "                packet.Write(_clientVersion);")
replace(client,
        "            packet.Write(_proVersion); // version",
        "            packet.Write(_clientVersion); // version")

# ---- 2c. STOC_JoinGame: accept both 20-byte legacy HostInfo (233/SRVPro)
#          and extended EDOPro HostInfo (handshake/team/flags) ---------------
JOIN_OLD = """        private void OnJoinGame(BinaryReader packet)
        {
            /*int lflist = (int)*/ packet.ReadUInt32();
            /*int rule = */ packet.ReadByte();
            /*int mode = */ packet.ReadByte();
            int duel_rule = packet.ReadByte();
            /*bool nocheck deck =*/ packet.ReadByte();
            /*bool noshuffle deck =*/ packet.ReadByte();
            /*align*/ packet.ReadBytes(3);
            /*int start_lp =(int)*/ packet.ReadUInt32();
            /*int start_hand =*/ packet.ReadByte();
            /*int draw_count =*/ packet.ReadByte();
            /*int time_limit =*/ packet.ReadUInt16();
            /*align =*/ packet.ReadBytes(4);
            const uint SERVER_HANDSHAKE = 4043399681u;
            uint handshake = packet.ReadUInt32();
            if (handshake != SERVER_HANDSHAKE)
            {
                Connection.Close();
                return;
            }
            /*int version =*/ packet.ReadUInt32();
            int team1 = packet.ReadInt32();
            int team2 = packet.ReadInt32();
            /*int best_of =*/ packet.ReadInt32();
            int duel_flag = packet.ReadInt32();
            /*int forbidden_types =*/ packet.ReadInt32();
            /*int extra_rules =*/ packet.ReadInt32();
            _room.Players = team1 + team2;
            const int DUEL_EMZONE = 0x2000;
            const int DUEL_FSX_MMZONE = 0x4000;
            _ai.Duel.IsNewRule = (duel_flag & DUEL_EMZONE) != 0;
            _ai.Duel.IsNewRule2020 = (duel_flag & DUEL_FSX_MMZONE) != 0;
            BinaryWriter deck = GamePacketFactory.Create(CtosMessage.UpdateDeck);
            deck.Write(Deck.Cards.Count + Deck.ExtraCards.Count);
            deck.Write(Deck.SideCards.Count);
            foreach (int card in Deck.Cards)
                deck.Write(card);
            foreach (int card in Deck.ExtraCards)
                deck.Write(card);
            foreach (int card in Deck.SideCards)
                deck.Write(card);
            Connection.Send(deck);
            _ai.OnJoinGame();
        }"""
JOIN_NEW = """        private void OnJoinGame(BinaryReader packet)
        {
            /*int lflist = (int)*/ packet.ReadUInt32();
            /*int rule = */ packet.ReadByte();
            int mode = packet.ReadByte();
            int duel_rule = packet.ReadByte();
            /*bool nocheck deck =*/ packet.ReadByte();
            /*bool noshuffle deck =*/ packet.ReadByte();
            /*align*/ packet.ReadBytes(3);
            /*int start_lp =(int)*/ packet.ReadUInt32();
            /*int start_hand =*/ packet.ReadByte();
            /*int draw_count =*/ packet.ReadByte();
            /*int time_limit =*/ packet.ReadUInt16();
            const int DUEL_EMZONE = 0x2000;
            const int DUEL_FSX_MMZONE = 0x4000;
            long remaining = packet.BaseStream.Length - packet.BaseStream.Position;
            if (remaining >= 36)
            {
                /*align =*/ packet.ReadBytes(4);
                const uint SERVER_HANDSHAKE = 4043399681u;
                uint handshake = packet.ReadUInt32();
                if (handshake != SERVER_HANDSHAKE)
                {
                    Connection.Close();
                    return;
                }
                /*int version =*/ packet.ReadUInt32();
                int team1 = packet.ReadInt32();
                int team2 = packet.ReadInt32();
                /*int best_of =*/ packet.ReadInt32();
                int duel_flag = packet.ReadInt32();
                /*int forbidden_types =*/ packet.ReadInt32();
                /*int extra_rules =*/ packet.ReadInt32();
                _room.Players = team1 + team2;
                _ai.Duel.IsNewRule = (duel_flag & DUEL_EMZONE) != 0;
                _ai.Duel.IsNewRule2020 = (duel_flag & DUEL_FSX_MMZONE) != 0;
                _legacy = false;
            }
            else
            {
                // Legacy 20-byte HostInfo (YGOPro 233/SRVPro): no handshake,
                // team counts or duel flags. Standard 1v1 unless tag mode.
                _room.Players = mode == 2 ? 4 : 2;
                _ai.Duel.IsNewRule = duel_rule == 4;
                _ai.Duel.IsNewRule2020 = duel_rule >= 5;
                _legacy = true;
            }
            BinaryWriter deck = GamePacketFactory.Create(CtosMessage.UpdateDeck);
            deck.Write(Deck.Cards.Count + Deck.ExtraCards.Count);
            deck.Write(Deck.SideCards.Count);
            foreach (int card in Deck.Cards)
                deck.Write(card);
            foreach (int card in Deck.ExtraCards)
                deck.Write(card);
            foreach (int card in Deck.SideCards)
                deck.Write(card);
            Connection.Send(deck);
            _ai.OnJoinGame();
        }"""
_gb_path = ROOT / "Game" / "GameBehavior.cs"
if JOIN_OLD in _gb_path.read_text(encoding="utf-8-sig"):
    replace(_gb_path, JOIN_OLD, JOIN_NEW)
else:
    migrate(_gb_path,
            "                _ai.Duel.IsNewRule2020 = (duel_flag & DUEL_FSX_MMZONE) != 0;\n"
            "            }\n"
            "            else\n"
            "            {",
            "                _ai.Duel.IsNewRule2020 = (duel_flag & DUEL_FSX_MMZONE) != 0;\n"
            "                _legacy = false;\n"
            "            }\n"
            "            else\n"
            "            {")
    migrate(_gb_path,
            "                _ai.Duel.IsNewRule2020 = duel_rule >= 5;\n"
            "            }",
            "                _ai.Duel.IsNewRule2020 = duel_rule >= 5;\n"
            "                _legacy = true;\n"
            "            }")

# ---- 3. GameBehavior: public accessors for state/room/deck -----------------
behavior = ROOT / "Game" / "GameBehavior.cs"
_gb_text = behavior.read_text(encoding="utf-8-sig")
if "public static bool LegacyProtocol;" not in _gb_text:
    if "        private bool _legacy;" in _gb_text:
        _gb_text = _gb_text.replace(
            "        private bool _legacy;\n",
            "        private bool _legacy;\n"
            "        private bool _duelStarted;\n"
            "        public static bool LegacyProtocol;\n", 1)
    else:
        _gb_text = _gb_text.replace(
            "        private GameAI _ai;\n",
            "        private GameAI _ai;\n"
            "        private bool _legacy;\n"
            "        private bool _duelStarted;\n"
            "        public static bool LegacyProtocol;\n", 1)
    behavior.write_text(_gb_text, encoding="utf-8")
    LOG.append("patched GameBehavior.cs: legacy protocol fields")

# ---- 3b. legacy (YGOPro 233 v1363) fixed-query card data parser ------------
client_card = ROOT / "ExecutorBase" / "Game" / "ClientCard.cs"
CLIENTCARD_LEGACY = """        public void UpdateInfoLegacy(BinaryReader packet, Duel duel)
        {
            uint flag = packet.ReadUInt32();
            if (flag == 0) return;
            if ((flag & (uint)Query.Code) != 0)
            {
                int code = packet.ReadInt32();
                if (code != 0) SetId(code);
            }
            if ((flag & (uint)Query.Position) != 0)
            {
                int posWord = packet.ReadInt32();
                Position = (posWord >> 24) & 0xFF;
            }
            if ((flag & (uint)Query.Alias) != 0) Alias = packet.ReadInt32();
            if ((flag & (uint)Query.Type) != 0) Type = packet.ReadInt32();
            if ((flag & (uint)Query.Level) != 0) Level = packet.ReadInt32();
            if ((flag & (uint)Query.Rank) != 0) Rank = packet.ReadInt32();
            if ((flag & (uint)Query.Attribute) != 0) Attribute = packet.ReadInt32();
            if ((flag & (uint)Query.Race) != 0) Race = (ulong)(uint)packet.ReadInt32();
            if ((flag & (uint)Query.Attack) != 0) Attack = packet.ReadInt32();
            if ((flag & (uint)Query.Defence) != 0) Defense = packet.ReadInt32();
            if ((flag & (uint)Query.BaseAttack) != 0) BaseAttack = packet.ReadInt32();
            if ((flag & (uint)Query.BaseDefence) != 0) BaseDefense = packet.ReadInt32();
            if ((flag & (uint)Query.Reason) != 0) packet.ReadInt32();
            if ((flag & (uint)Query.ReasonCard) != 0) packet.ReadBytes(4);
            if ((flag & (uint)Query.EquipCard) != 0) packet.ReadBytes(4);
            if ((flag & (uint)Query.TargetCard) != 0)
            {
                int count = packet.ReadInt32();
                if (count > 0) packet.ReadBytes(count * 4);
            }
            if ((flag & (uint)Query.OverlayCard) != 0)
            {
                Overlays.Clear();
                int count = packet.ReadInt32();
                for (int i = 0; i < count; ++i) Overlays.Add(packet.ReadInt32());
            }
            if ((flag & (uint)Query.Counters) != 0)
            {
                int count = packet.ReadInt32();
                if (count > 0) packet.ReadBytes(count * 4);
            }
            if ((flag & (uint)Query.Owner) != 0) Owner = duel.GetLocalPlayer(packet.ReadInt32());
            if ((flag & (uint)Query.Status) != 0)
            {
                int status = packet.ReadInt32();
                Disabled = status & 0x0001;
                ProcCompleted = status & 0x0008;
            }
            if ((flag & (uint)Query.LScale) != 0) LScale = packet.ReadInt32();
            if ((flag & (uint)Query.RScale) != 0) RScale = packet.ReadInt32();
            if ((flag & (uint)Query.Link) != 0)
            {
                LinkCount = packet.ReadInt32();
                LinkMarker = packet.ReadInt32();
            }
        }
"""
replace(client_card, "        public void ClearCardTargets()", CLIENTCARD_LEGACY + "        public void ClearCardTargets()")
ACCESSORS = """        public Room BridgeRoom => _room;
        public Duel BridgeDuel => _duel;
        public void BridgeSendReady() => Connection.Send(CtosMessage.HsReady);
        public void BridgeSendStart() => Connection.Send(CtosMessage.HsStart);
        public void BridgeSurrender() => Connection.Send(GamePacketFactory.Create(CtosMessage.Surrender));
        public void BridgeUpdateDeck(Deck deck)
        {
            Deck = deck;
            BinaryWriter packet = GamePacketFactory.Create(CtosMessage.UpdateDeck);
            packet.Write(deck.Cards.Count + deck.ExtraCards.Count);
            packet.Write(deck.SideCards.Count);
            foreach (int card in deck.Cards) packet.Write(card);
            foreach (int card in deck.ExtraCards) packet.Write(card);
            foreach (int card in deck.SideCards) packet.Write(card);
            Connection.Send(packet);
        }

"""
insert_before(behavior, "        public int GetLocalPlayer(int player)", ACCESSORS)

# ---- 4. decision points -> bridge (built-in AI remains the fallback) -------
D = "Kira.KiraBridge.Decide"
O = "Kira.KiraOptions"
replace(behavior,
        "result = _ai.OnRockPaperScissors();",
        f"result = {D}(_ai, a => a.OnRockPaperScissors(), () => {O}.RockPaperScissors());",
        count=2)
replace(behavior,
        "bool start = _ai.OnSelectHand();",
        f"bool start = {D}(_ai, a => a.OnSelectHand(), () => {O}.FirstHand());")
replace(behavior,
        "Connection.Send(CtosMessage.Response, _ai.OnSelectBattleCmd(battle).ToValue());",
        f"Connection.Send(CtosMessage.Response, {D}(_ai, a => a.OnSelectBattleCmd(battle), () => {O}.Battle(_ai, battle)).ToValue());")
replace(behavior,
        "Connection.Send(CtosMessage.Response, _ai.OnSelectIdleCmd(main).ToValue());",
        f"Connection.Send(CtosMessage.Response, {D}(_ai, a => a.OnSelectIdleCmd(main), () => {O}.Idle(_ai, main)).ToValue());")
replace(behavior,
        "Connection.Send(CtosMessage.Response, _ai.OnSelectChain(cards, descs, forced, hint1 | hint2));",
        f"Connection.Send(CtosMessage.Response, {D}(_ai, a => a.OnSelectChain(cards, descs, forced, hint1 | hint2), () => {O}.Chain(_ai, cards, descs, forced)));")
replace(behavior,
        "Connection.Send(CtosMessage.Response, _ai.OnSelectOption(options));",
        f"Connection.Send(CtosMessage.Response, {D}(_ai, a => a.OnSelectOption(options), () => {O}.SelectOption(options)));")
replace(behavior,
        "int selected = _ai.OnSelectPlace(_select_hint, player, location, filter);",
        f"int selected = {D}(_ai, a => a.OnSelectPlace(_select_hint, player, location, filter), () => {O}.Place(_select_hint, player, location, filter));",
        count=2)
replace(behavior,
        "Connection.Send(CtosMessage.Response, (int)_ai.OnSelectPosition(cardId, positions));",
        f"Connection.Send(CtosMessage.Response, (int){D}(_ai, a => a.OnSelectPosition(cardId, positions), () => {O}.Position(cardId, positions)));")
replace(behavior,
        "reply = _ai.OnSelectYesNo(desc) ? 1 : 0;",
        f"reply = {D}(_ai, a => a.OnSelectYesNo(desc), () => {O}.YesNo(desc)) ? 1 : 0;")
replace(behavior,
        "reply = _ai.OnSelectBattleReplay() ? 1 : 0;",
        f"reply = {D}(_ai, a => a.OnSelectBattleReplay(), () => {O}.BattleReplay()) ? 1 : 0;")
replace(behavior,
        "Connection.Send(CtosMessage.Response, _ai.OnAnnounceNumber(numbers));",
        f"Connection.Send(CtosMessage.Response, {D}(_ai, a => a.OnAnnounceNumber(numbers), () => {O}.AnnounceNumber(numbers)));")

# multi-card selection happens inside InternalOnSelectCard (its arguments are
# only in scope there), including tributes and unselect.
replace(behavior,
        "IList<ClientCard> selected = func(cards, min, max, _select_hint, cancelable);",
        "IList<ClientCard> selected = Kira.KiraBridge.Decide(_ai, "
        "a => func(cards, min, max, _select_hint, cancelable), "
        "() => Kira.KiraOptions.SelectCards(cards, min, max, _select_hint, cancelable, "
        "tribute ? \"tribute\" : \"select\"));")
replace(behavior,
        "IList<ClientCard> selected = func(cards, (finishable ? 0 : 1), 1, _select_hint, cancelable);",
        "IList<ClientCard> selected = Kira.KiraBridge.Decide(_ai, "
        "a => func(cards, (finishable ? 0 : 1), 1, _select_hint, cancelable), "
        "() => Kira.KiraOptions.SelectCards(cards, (finishable ? 0 : 1), 1, _select_hint, cancelable, \"unselect\"));")
migrate(behavior,
        "IList<ClientCard> selected = Kira.KiraBridge.Decide(_ai, "
        "a => a.OnSelectSum(cards, sumval, min, max, _select_hint, mode), "
        "() => Kira.KiraOptions.SelectCards(cards, min, max, _select_hint, false, \"sum\", sumval));",
        "IList<ClientCard> selected = Kira.KiraBridge.Decide(_ai, "
        "a => a.OnSelectSum(cards, sumval, min, max, _select_hint, mode), "
        "() => Kira.KiraOptions.SelectSum(cards, min, max, sumval, mode, _select_hint));")
replace(behavior,
        "IList<ClientCard> selected = _ai.OnSelectSum(cards, sumval, min, max, _select_hint, mode);",
        "IList<ClientCard> selected = Kira.KiraBridge.Decide(_ai, "
        "a => a.OnSelectSum(cards, sumval, min, max, _select_hint, mode), "
        "() => Kira.KiraOptions.SelectSum(cards, min, max, sumval, mode, _select_hint));")

# effect yes/no carries the card for a readable prompt.
replace(behavior,
        "int reply = _ai.OnSelectEffectYn(card, desc) ? (1) : (0);",
        f"int reply = {D}(_ai, a => a.OnSelectEffectYn(card, desc), () => {O}.YesNo(desc, true, card)) ? (1) : (0);")

# ---- 5. room gates: explicit ready/start instead of automatic ---------------
# upgrade installs created before v1.3.1: local IsReady must not be set until
# op=ready actually sends HsReady (otherwise state lies and host may start early)
migrate(behavior,
        "            _room.IsReady[pos] = true;\n"
        "            Kira.KiraRoom.ReadyGate(Game, () => Connection.Send(CtosMessage.HsReady));",
        "            Kira.KiraRoom.ReadyGate(Game, () => Connection.Send(CtosMessage.HsReady));")
replace(behavior,
        "            _room.IsReady[pos] = true;\n            Connection.Send(CtosMessage.HsReady);",
        "            Kira.KiraRoom.ReadyGate(Game, () => Connection.Send(CtosMessage.HsReady));")
replace(behavior,
        "if (_room.IsHost && _room.IsReady[0] && _room.IsReady[1])\n                Connection.Send(CtosMessage.HsStart);",
        "if (_room.IsHost && _room.IsReady[0] && _room.IsReady[1])\n                Kira.KiraRoom.StartGate(Game, () => Connection.Send(CtosMessage.HsStart));")

# ---- 6. duel lifecycle + chat for the public log ----------------------------
replace(behavior, "            _ai.OnStart();",
        "            _ai.OnStart();\n            Kira.KiraSession.Current?.OnDuelStart();")
replace(behavior, "        private void OnDuelEnd(BinaryReader packet)\n        {\n            Connection.Close();",
        "        private void OnDuelEnd(BinaryReader packet)\n        {\n"
        "            Kira.KiraSession.Current?.OnDuelEnd();\n            Connection.Close();")
replace(behavior,
        'Logger.DebugWriteLine("Duel finished against " + otherName + ", result: " + textResult);',
        'Logger.DebugWriteLine("Duel finished against " + otherName + ", result: " + textResult);\n'
        "            Kira.KiraSession.Current?.OnWin(result);")

# 233/SRVPro sends variable-length STOC_Chat (utf16 message fills the rest of
# the packet); EDOPro sends fixed 256 wchar. Parse safely from remaining bytes
# and label server-colored chats as Server.
ONCHAT_UPSTREAM = """        private void OnChat(BinaryReader packet)
        {
            int player = packet.ReadInt16();
            string message = packet.ReadUnicode(256);
            string myName = (player != 0) ? _room.Names[1] : _room.Names[0];
            string otherName = (player == 0) ? _room.Names[1] : _room.Names[0];
            if (player < 4)
                Logger.DebugWriteLine(otherName + " say to " + myName + ": " + message);
            else
                Logger.DebugWriteLine("System message(" + player + "): " + message);
        }"""
ONCHAT_OLD_PATCHED = ONCHAT_UPSTREAM.replace(
    "                Logger.DebugWriteLine(\"System message(\" + player + \"): \" + message);\n        }",
    "                Logger.DebugWriteLine(\"System message(\" + player + \"): \" + message);\n"
    "            Kira.KiraSession.Current?.OnChat(otherName, message);\n        }")
ONCHAT_NEW = """        private void OnChat(BinaryReader packet)
        {
            int player = packet.ReadInt16();
            int remaining = (int)(packet.BaseStream.Length - packet.BaseStream.Position);
            string message = "";
            if (remaining > 0)
            {
                byte[] raw = packet.ReadBytes(remaining);
                int len = raw.Length;
                while (len >= 2 && raw[len - 1] == 0 && raw[len - 2] == 0) len -= 2;
                message = System.Text.Encoding.Unicode.GetString(raw, 0, len);
                int nul = message.IndexOf('\\0');
                if (nul >= 0) message = message.Substring(0, nul);
            }
            string myName = (player != 0) ? _room.Names[1] : _room.Names[0];
            string otherName = (player == 0) ? _room.Names[1] : _room.Names[0];
            if (player < 4)
                Logger.DebugWriteLine(otherName + " say to " + myName + ": " + message);
            else
            {
                Logger.DebugWriteLine("System message(" + player + "): " + message);
                otherName = "Server";
            }
            Kira.KiraSession.Current?.OnChat(otherName, message);
        }"""
ONCHAT_V2 = """        private void OnChat(BinaryReader packet)
        {
            int player = packet.ReadInt16();
            int remaining = (int)(packet.BaseStream.Length - packet.BaseStream.Position);
            string message = "";
            if (remaining > 0)
            {
                byte[] raw = packet.ReadBytes(remaining);
                int len = raw.Length;
                while (len >= 2 && raw[len - 1] == 0 && raw[len - 2] == 0) len -= 2;
                message = System.Text.Encoding.Unicode.GetString(raw, 0, len);
                int nul = message.IndexOf('\\0');
                if (nul >= 0) message = message.Substring(0, nul);
            }
            string sender = (player >= 0 && player < 4)
                ? (_room.Names[player] ?? ("玩家" + player)) : "Server";
            string myName = (_room.Position >= 0 && _room.Position < _room.Names.Length)
                ? (_room.Names[_room.Position] ?? "") : "";
            if (player < 4)
                Logger.DebugWriteLine(sender + " say to " + myName + ": " + message);
            else
                Logger.DebugWriteLine("System message(" + player + "): " + message);
            Kira.KiraSession.Current?.OnChat(sender, message);
        }"""
migrate(behavior, ONCHAT_OLD_PATCHED, ONCHAT_UPSTREAM)
migrate(behavior, ONCHAT_NEW, ONCHAT_V2)
if "int remaining = (int)(packet.BaseStream.Length" not in behavior.read_text(encoding="utf-8-sig"):
    replace(behavior, ONCHAT_UPSTREAM, ONCHAT_V2)

# ---- 6a2. legacy YGOPro 233 v1363 game-message compatibility --------------
LEGACY_HELPERS = """        private void OnHintLegacy(BinaryReader packet)
        {
            int type = packet.ReadByte();
            int player = packet.ReadByte();
            long data = packet.ReadInt32();
            if (type == 1)
            {
                if (data == 24)
                {
                    _duel.Fields[0].UnderAttack = false;
                    _duel.Fields[1].UnderAttack = false;
                }
                else if (data == 23)
                {
                    _duel.MainPhaseEnd = true;
                }
            }
            if (type == 3)
                _select_hint = data;
        }

        private void OnDrawLegacy(BinaryReader packet)
        {
            int player = GetLocalPlayer(packet.ReadByte());
            int count = packet.ReadByte();
            for (int i = 0; i < count; ++i)
            {
                int code = packet.ReadInt32() & 0x7fffffff;
                if (_duel.Fields[player].Deck.Count > 0)
                    _duel.Fields[player].Deck.RemoveAt(_duel.Fields[player].Deck.Count - 1);
                int seq = _duel.Fields[player].Hand.Count;
                _duel.Fields[player].Hand.Add(new ClientCard(code, CardLocation.Hand, seq, 0x0a, player));
            }
            _ai.OnDraw(player);
        }

        private void OnUpdateCardLegacy(BinaryReader packet)
        {
            int player = GetLocalPlayer(packet.ReadByte());
            int loc = packet.ReadByte();
            int seq = packet.ReadByte();
            ClientCard card = _duel.GetCard(player, (CardLocation)loc, seq);
            if (card == null) return;
            long start = packet.BaseStream.Position;
            if (packet.BaseStream.Length - start < 4) return;
            int len = packet.ReadInt32();
            if (len > 4 && start + len <= packet.BaseStream.Length)
                card.UpdateInfoLegacy(packet, _duel);
            packet.BaseStream.Position = Math.Min(packet.BaseStream.Length, start + Math.Max(4, len));
        }

        private void OnUpdateDataLegacy(BinaryReader packet)
        {
            int player = GetLocalPlayer(packet.ReadByte());
            CardLocation loc = (CardLocation)packet.ReadByte();
            IList<ClientCard> cards = null;
            switch (loc)
            {
                case CardLocation.Hand: cards = _duel.Fields[player].Hand; break;
                case CardLocation.MonsterZone: cards = _duel.Fields[player].MonsterZone; break;
                case CardLocation.SpellZone: cards = _duel.Fields[player].SpellZone; break;
                case CardLocation.Grave: cards = _duel.Fields[player].Graveyard; break;
                case CardLocation.Removed: cards = _duel.Fields[player].Banished; break;
                case CardLocation.Deck: cards = _duel.Fields[player].Deck; break;
                case CardLocation.Extra: cards = _duel.Fields[player].ExtraDeck; break;
            }
            if (cards == null) return;
            foreach (ClientCard card in cards)
            {
                long start = packet.BaseStream.Position;
                if (packet.BaseStream.Length - start < 4) break;
                int len = packet.ReadInt32();
                if (len < 4 || start + len > packet.BaseStream.Length) break;
                if (card != null && len > 4)
                    card.UpdateInfoLegacy(packet, _duel);
                packet.BaseStream.Position = start + len;
            }
        }

        private void OnSelectIdleCmdLegacy(BinaryReader packet)
        {
            packet.ReadByte();
            _duel.MainPhase = new MainPhase();
            MainPhase main = _duel.MainPhase;
            for (int k = 0; k < 5; k++)
            {
                int count = packet.ReadByte();
                for (int i = 0; i < count; ++i)
                {
                    packet.ReadInt32();
                    int con = GetLocalPlayer(packet.ReadByte());
                    CardLocation loc = (CardLocation)packet.ReadByte();
                    int seq = packet.ReadByte();
                    ClientCard card = _duel.GetCard(con, loc, seq);
                    if (card == null) continue;
                    card.ActionIndex[k] = i;
                    switch (k)
                    {
                        case 0: main.SummonableCards.Add(card); break;
                        case 1: main.SpecialSummonableCards.Add(card); break;
                        case 2: main.ReposableCards.Add(card); break;
                        case 3: main.MonsterSetableCards.Add(card); break;
                        case 4: main.SpellSetableCards.Add(card); break;
                    }
                }
            }
            int actCount = packet.ReadByte();
            for (int i = 0; i < actCount; ++i)
            {
                packet.ReadInt32();
                int con = GetLocalPlayer(packet.ReadByte());
                CardLocation loc = (CardLocation)packet.ReadByte();
                int seq = packet.ReadByte();
                long desc = (uint)packet.ReadInt32();
                ClientCard card = _duel.GetCard(con, loc, seq);
                if (card == null) continue;
                card.ActionIndex[5] = i;
                if (card.ActionActivateIndex.ContainsKey(desc))
                    card.ActionActivateIndex.Remove(desc);
                card.ActionActivateIndex.Add(desc, i);
                main.ActivableCards.Add(card);
                main.ActivableDescs.Add(desc);
            }
            main.CanBattlePhase = packet.ReadByte() != 0;
            main.CanEndPhase = packet.ReadByte() != 0;
            packet.ReadByte();
            Connection.Send(CtosMessage.Response, Kira.KiraBridge.Decide(_ai, a => a.OnSelectIdleCmd(main), () => Kira.KiraOptions.Idle(_ai, main)).ToValue());
        }

"""
replace(behavior,
        "        public void OnPacket(BinaryReader packet)\n        {",
        "        public void OnPacket(BinaryReader packet)\n        {\n            LegacyProtocol = _legacy;")
replace(behavior,
        "                controler = packet.ReadByte();\n"
        "                if(!isfirst)\n"
        "                    controler =  1 - controler;\n"
        "                location = packet.ReadByte();\n"
        "                sequence = packet.ReadInt32();\n"
        "                position = packet.ReadInt32();",
        "                controler = packet.ReadByte();\n"
        "                if(!isfirst)\n"
        "                    controler =  1 - controler;\n"
        "                location = packet.ReadByte();\n"
        "                if (LegacyProtocol)\n"
        "                {\n"
        "                    sequence = packet.ReadByte();\n"
        "                    position = packet.ReadByte();\n"
        "                }\n"
        "                else\n"
        "                {\n"
        "                    sequence = packet.ReadInt32();\n"
        "                    position = packet.ReadInt32();\n"
        "                }")
replace(behavior,
        "            _ai.OnStart();\n"
        "            Kira.KiraSession.Current?.OnDuelStart();",
        "            _duelStarted = true;\n"
        "            _ai.OnStart();\n"
        "            Kira.KiraSession.Current?.OnDuelStart();")
replace(behavior,
        "            string sender = (player >= 0 && player < 4)\n"
        "                ? (_room.Names[player] ?? (\"玩家\" + player)) : \"Server\";",
        "            int senderPos = player;\n"
        "            if (_legacy && player >= 0 && player < 4 && _duelStarted && _room.Position >= 0)\n"
        "            {\n"
        "                int localDuel = _duel.IsFirst ? 0 : 1;\n"
        "                int senderDuel = player & 1;\n"
        "                senderPos = (senderDuel == localDuel) ? _room.Position : (1 - _room.Position);\n"
        "            }\n"
        "            string sender = (player >= 0 && player < 4)\n"
        "                ? (_room.Names[senderPos] ?? (\"玩家\" + senderPos)) : \"Server\";")
if "OnHintLegacy" not in behavior.read_text(encoding="utf-8-sig"):
    replace(behavior,
            "        private void OnRetry(BinaryReader packet)",
            LEGACY_HELPERS + "        private void OnRetry(BinaryReader packet)")
replace(behavior,
        "        private void OnHint(BinaryReader packet)\n        {\n            int type = packet.ReadByte();",
        "        private void OnHint(BinaryReader packet)\n        {\n            if (_legacy) { OnHintLegacy(packet); return; }\n            int type = packet.ReadByte();")
replace(behavior,
        "        private void OnDraw(BinaryReader packet)\n        {\n            int player = GetLocalPlayer(packet.ReadByte());",
        "        private void OnDraw(BinaryReader packet)\n        {\n            if (_legacy) { OnDrawLegacy(packet); return; }\n            int player = GetLocalPlayer(packet.ReadByte());")
replace(behavior,
        "        private void OnUpdateCard(BinaryReader packet)\n        {\n            int player = GetLocalPlayer(packet.ReadByte());\n            int loc = packet.ReadByte();",
        "        private void OnUpdateCard(BinaryReader packet)\n        {\n            if (_legacy) { OnUpdateCardLegacy(packet); return; }\n            int player = GetLocalPlayer(packet.ReadByte());\n            int loc = packet.ReadByte();")
replace(behavior,
        "        private void OnUpdateData(BinaryReader packet)\n        {\n            int player = GetLocalPlayer(packet.ReadByte());\n            CardLocation loc = (CardLocation)packet.ReadByte();",
        "        private void OnUpdateData(BinaryReader packet)\n        {\n            if (_legacy) { OnUpdateDataLegacy(packet); return; }\n            int player = GetLocalPlayer(packet.ReadByte());\n            CardLocation loc = (CardLocation)packet.ReadByte();")
replace(behavior,
        "        private void OnSelectIdleCmd(BinaryReader packet)\n        {\n            packet.ReadByte(); // player",
        "        private void OnSelectIdleCmd(BinaryReader packet)\n        {\n            if (_legacy) { OnSelectIdleCmdLegacy(packet); return; }\n            packet.ReadByte(); // player")


# ---- 6a3. legacy YGOPro 233 v1363 decision handlers -----------------------
LEGACY_HELPERS2 = """        private void OnBecomeTargetLegacy(BinaryReader packet)
        {
            int count = packet.ReadByte();
            for (int i = 0; i < count; ++i)
            {
                LocationInfo info = new LocationInfo(packet, _duel.IsFirst);
                ClientCard card = _duel.GetCard(info.controler, (CardLocation)info.location, info.sequence);
                if (card == null) continue;
                _duel.ChainTargets.Add(card);
                _duel.ChainTargetOnly.Add(card);
            }
        }

        private void OnSelectBattleCmdLegacy(BinaryReader packet)
        {
            packet.ReadByte();
            _duel.BattlePhase = new BattlePhase();
            BattlePhase battle = _duel.BattlePhase;
            int count = packet.ReadByte();
            for (int i = 0; i < count; ++i)
            {
                int code = packet.ReadInt32();
                int con = GetLocalPlayer(packet.ReadByte());
                CardLocation loc = (CardLocation)packet.ReadByte();
                int seq = packet.ReadByte();
                long desc = (uint)packet.ReadInt32();
                ClientCard card = _duel.GetCard(con, loc, seq);
                if (card != null)
                {
                    if (card.Id == 0) card.SetId(code & 0x7fffffff);
                    card.ActionIndex[0] = i;
                    battle.ActivableCards.Add(card);
                    battle.ActivableDescs.Add(desc);
                }
            }
            count = packet.ReadByte();
            for (int i = 0; i < count; ++i)
            {
                packet.ReadInt32();
                int con = GetLocalPlayer(packet.ReadByte());
                CardLocation loc = (CardLocation)packet.ReadByte();
                int seq = packet.ReadByte();
                int diratt = packet.ReadByte();
                ClientCard card = _duel.GetCard(con, loc, seq);
                if (card != null)
                {
                    card.ActionIndex[1] = i;
                    card.CanDirectAttack = diratt > 0;
                    battle.AttackableCards.Add(card);
                    card.Attacked = false;
                }
            }
            List<ClientCard> monsters = _duel.Fields[0].GetMonsters();
            foreach (ClientCard monster in monsters)
                if (!battle.AttackableCards.Contains(monster))
                    monster.Attacked = true;
            battle.CanMainPhaseTwo = packet.ReadByte() != 0;
            battle.CanEndPhase = packet.ReadByte() != 0;
            Connection.Send(CtosMessage.Response, Kira.KiraBridge.Decide(_ai, a => a.OnSelectBattleCmd(battle), () => Kira.KiraOptions.Battle(_ai, battle)).ToValue());
        }

        private void OnSelectChainLegacy(BinaryReader packet)
        {
            packet.ReadByte();
            int count = packet.ReadByte();
            int specount = packet.ReadByte();
            int hint0 = packet.ReadInt32();
            int hint1 = packet.ReadInt32();
            IList<ClientCard> cards = new List<ClientCard>();
            IList<long> descs = new List<long>();
            bool forcedAny = false;
            for (int i = 0; i < count; ++i)
            {
                packet.ReadByte();
                int forced = packet.ReadByte();
                if (forced != 0) forcedAny = true;
                int code = packet.ReadInt32();
                int con = GetLocalPlayer(packet.ReadByte());
                CardLocation loc = (CardLocation)packet.ReadByte();
                int seq = packet.ReadByte();
                int ss = packet.ReadByte();
                long desc = (uint)packet.ReadInt32();
                ClientCard card = _duel.GetCard(con, (int)loc, seq, ss);
                if (card == null) continue;
                if (card.Id == 0) card.SetId(code & 0x7fffffff);
                if (desc == 221) desc = 0;
                cards.Add(card);
                descs.Add(desc);
            }
            if (cards.Count == 0)
            {
                Connection.Send(CtosMessage.Response, -1);
                return;
            }
            if (cards.Count == 1 && forcedAny)
            {
                Connection.Send(CtosMessage.Response, 0);
                return;
            }
            Connection.Send(CtosMessage.Response, Kira.KiraBridge.Decide(_ai, a => a.OnSelectChain(cards, descs, forcedAny, hint0 | hint1), () => Kira.KiraOptions.Chain(_ai, cards, descs, forcedAny)));
        }

        private void OnSelectSumLegacy(BinaryReader packet)
        {
            bool mode = packet.ReadByte() == 0;
            packet.ReadByte();
            int sumval = packet.ReadInt32();
            int min = packet.ReadByte();
            int max = packet.ReadByte();
            int mustCount = packet.ReadByte();
            if (max <= 0) max = 99;
            IList<ClientCard> mandatoryCards = new List<ClientCard>();
            IList<ClientCard> cards = new List<ClientCard>();
            for (int j = 0; j < 2; ++j)
            {
                int count = (j == 0) ? mustCount : packet.ReadByte();
                for (int i = 0; i < count; ++i)
                {
                    int cardId = packet.ReadInt32();
                    int con = GetLocalPlayer(packet.ReadByte());
                    CardLocation loc = (CardLocation)packet.ReadByte();
                    int seq = packet.ReadByte();
                    ClientCard card = _duel.GetCard(con, loc, seq);
                    if (card == null) continue;
                    if (cardId != 0 && card.Id != cardId) card.SetId(cardId);
                    card.SelectSeq = (j == 0) ? 0 : i;
                    int op = packet.ReadInt32();
                    int p1 = op & 0xffff;
                    int p2 = op >> 16;
                    if (p2 > 0 && p1 > p2) { card.OpParam1 = p2; card.OpParam2 = p1; }
                    else { card.OpParam1 = p1; card.OpParam2 = p2; }
                    if (j == 0) mandatoryCards.Add(card); else cards.Add(card);
                }
            }
            for (int k = 0; k < mandatoryCards.Count; ++k)
                sumval -= mandatoryCards[k].OpParam1;
            IList<ClientCard> selected = Kira.KiraBridge.Decide(_ai, a => a.OnSelectSum(cards, sumval, min, max, _select_hint, mode), () => Kira.KiraOptions.SelectSum(cards, min, max, sumval, mode, _select_hint));
            _select_hint = 0;
            BinaryWriter reply = GamePacketFactory.Create(CtosMessage.Response);
            reply.Write((byte)(mandatoryCards.Count + selected.Count));
            for (int i = 0; i < mandatoryCards.Count; ++i) reply.Write((byte)mandatoryCards[i].SelectSeq);
            for (int i = 0; i < selected.Count; ++i) reply.Write((byte)selected[i].SelectSeq);
            Connection.Send(reply);
        }

"""
if "OnSelectChainLegacy" not in behavior.read_text(encoding="utf-8-sig"):
    replace(behavior,
            "        private void OnRetry(BinaryReader packet)",
            LEGACY_HELPERS2 + "        private void OnRetry(BinaryReader packet)")
replace(behavior,
        "        private void OnBecomeTarget(BinaryReader packet)\n        {\n            int count = packet.ReadInt32();",
        "        private void OnBecomeTarget(BinaryReader packet)\n        {\n            if (_legacy) { OnBecomeTargetLegacy(packet); return; }\n            int count = packet.ReadInt32();")
replace(behavior,
        "        private void OnSelectBattleCmd(BinaryReader packet)\n        {\n            packet.ReadByte(); // player",
        "        private void OnSelectBattleCmd(BinaryReader packet)\n        {\n            if (_legacy) { OnSelectBattleCmdLegacy(packet); return; }\n            packet.ReadByte(); // player")
replace(behavior,
        "        private void OnSelectChain(BinaryReader packet)\n        {\n            packet.ReadByte(); // player",
        "        private void OnSelectChain(BinaryReader packet)\n        {\n            if (_legacy) { OnSelectChainLegacy(packet); return; }\n            packet.ReadByte(); // player")
replace(behavior,
        "        private void OnSelectSum(BinaryReader packet)\n        {\n            packet.ReadByte(); // player",
        "        private void OnSelectSum(BinaryReader packet)\n        {\n            if (_legacy) { OnSelectSumLegacy(packet); return; }\n            packet.ReadByte(); // player")

# --- In-place legacy width patches for simple handlers ---
replace(behavior,
        "            LocationInfo info = new LocationInfo(packet, _duel.IsFirst);\n"
        "            long desc = packet.ReadInt64();\n"
        "\n"
        "            if (desc == 0 || desc == 221)",
        "            LocationInfo info = new LocationInfo(packet, _duel.IsFirst);\n"
        "            long desc = _legacy ? (long)(uint)packet.ReadInt32() : packet.ReadInt64();\n"
        "\n"
        "            if (desc == 0 || desc == 221)")
replace(behavior,
        "            packet.ReadByte(); // player\n"
        "            long desc = packet.ReadInt64();\n"
        "            int reply;",
        "            packet.ReadByte(); // player\n"
        "            long desc = _legacy ? (long)(uint)packet.ReadInt32() : packet.ReadInt64();\n"
        "            int reply;")
replace(behavior,
        "            for (int i = 0; i < count; ++i)\n"
        "                options.Add(packet.ReadInt64());",
        "            for (int i = 0; i < count; ++i)\n"
        "                options.Add(_legacy ? (long)(uint)packet.ReadInt32() : packet.ReadInt64());")
replace(behavior,
        "            for (int i = 0; i < count; ++i)\n"
        "                numbers.Add((int)packet.ReadInt64());",
        "            for (int i = 0; i < count; ++i)\n"
        "                numbers.Add(_legacy ? packet.ReadInt32() : (int)packet.ReadInt64());")
replace(behavior,
        "            ulong available = packet.ReadUInt64();",
        "            ulong available = _legacy ? (uint)packet.ReadInt32() : packet.ReadUInt64();")
replace(behavior,
        "                long opcode = packet.ReadInt64();",
        "                long opcode = _legacy ? (uint)packet.ReadInt32() : packet.ReadInt64();")
replace(behavior,
        "            int count = packet.ReadInt32();\n"
        "            for (int i = 0; i < count; ++i)\n"
        "            {\n"
        "                packet.ReadInt32(); // card id\n"
        "                int player = GetLocalPlayer(packet.ReadByte());\n"
        "                CardLocation loc = (CardLocation) packet.ReadByte();\n"
        "                int seq = packet.ReadByte();\n"
        "                int num = packet.ReadInt16();",
        "            int count = _legacy ? packet.ReadByte() : packet.ReadInt32();\n"
        "            for (int i = 0; i < count; ++i)\n"
        "            {\n"
        "                packet.ReadInt32(); // card id\n"
        "                int player = GetLocalPlayer(packet.ReadByte());\n"
        "                CardLocation loc = (CardLocation) packet.ReadByte();\n"
        "                int seq = packet.ReadByte();\n"
        "                int num = packet.ReadInt16();")
replace(behavior,
        "            int cc = GetLocalPlayer(packet.ReadByte());\n"
        "            packet.ReadByte(); // trigger location\n"
        "            packet.ReadInt32(); // trigger sequence\n"
        "            long desc = packet.ReadInt64();",
        "            int cc = GetLocalPlayer(packet.ReadByte());\n"
        "            packet.ReadByte(); // trigger location\n"
        "            if (_legacy) packet.ReadByte(); else packet.ReadInt32(); // trigger sequence\n"
        "            long desc = _legacy ? (long)(uint)packet.ReadInt32() : packet.ReadInt64();")

# --- InternalOnSelectCard: legacy counts/sequence and response format -------
replace(behavior,
        "            int player = packet.ReadByte();\n"
        "            bool cancelable = packet.ReadByte() != 0;\n"
        "            int min = packet.ReadInt32();\n"
        "            int max = packet.ReadInt32();\n"
        "\n"
        "            IList<ClientCard> cards = new List<ClientCard>();\n"
        "            int count = packet.ReadInt32();",
        "            int player = packet.ReadByte();\n"
        "            bool cancelable = packet.ReadByte() != 0;\n"
        "            int min = _legacy ? packet.ReadByte() : packet.ReadInt32();\n"
        "            int max = _legacy ? packet.ReadByte() : packet.ReadInt32();\n"
        "\n"
        "            IList<ClientCard> cards = new List<ClientCard>();\n"
        "            int count = _legacy ? packet.ReadByte() : packet.ReadInt32();")
replace(behavior,
        "                    info.location = packet.ReadByte();\n"
        "                    info.sequence = packet.ReadInt32();\n"
        "                    packet.ReadByte();",
        "                    info.location = packet.ReadByte();\n"
        "                    info.sequence = _legacy ? packet.ReadByte() : packet.ReadInt32();\n"
        "                    packet.ReadByte();")
replace(behavior,
        "            BinaryWriter reply = GamePacketFactory.Create(CtosMessage.Response);\n"
        "\n"
        "            reply.Write((int)0);\n"
        "            reply.Write((int)selected.Count);\n"
        "\n"
        "            for (int i = 0; i < selected.Count; ++i)\n"
        "            {\n"
        "                int id = 0;\n"
        "                for (int j = 0; j < count; ++j)\n"
        "                {\n"
        "                    if (cards[j] == null) continue;\n"
        "                    if (cards[j].Equals(selected[i]))\n"
        "                    {\n"
        "                        id = j;\n"
        "                        break;\n"
        "                    }\n"
        "                }\n"
        "                reply.Write((int)id);\n"
        "            }\n"
        "            Connection.Send(reply);",
        "            BinaryWriter reply = GamePacketFactory.Create(CtosMessage.Response);\n"
        "            if (_legacy)\n"
        "            {\n"
        "                reply.Write((byte)selected.Count);\n"
        "                for (int i = 0; i < selected.Count; ++i)\n"
        "                {\n"
        "                    int id = 0;\n"
        "                    for (int j = 0; j < cards.Count; ++j)\n"
        "                    {\n"
        "                        if (cards[j] == null) continue;\n"
        "                        if (cards[j].Equals(selected[i])) { id = j; break; }\n"
        "                    }\n"
        "                    reply.Write((byte)id);\n"
        "                }\n"
        "                Connection.Send(reply);\n"
        "                return;\n"
        "            }\n"
        "            reply.Write((int)0);\n"
        "            reply.Write((int)selected.Count);\n"
        "\n"
        "            for (int i = 0; i < selected.Count; ++i)\n"
        "            {\n"
        "                int id = 0;\n"
        "                for (int j = 0; j < count; ++j)\n"
        "                {\n"
        "                    if (cards[j] == null) continue;\n"
        "                    if (cards[j].Equals(selected[i]))\n"
        "                    {\n"
        "                        id = j;\n"
        "                        break;\n"
        "                    }\n"
        "                }\n"
        "                reply.Write((int)id);\n"
        "            }\n"
        "            Connection.Send(reply);")

# --- InternalOnSelectUnselectCard: legacy counts and response format --------
replace(behavior,
        "            int player = packet.ReadByte();\n"
        "            bool finishable = packet.ReadByte() != 0;\n"
        "            bool cancelable = packet.ReadByte() != 0 || finishable;\n"
        "            int min = packet.ReadInt32();\n"
        "            int max = packet.ReadInt32();\n"
        "\n"
        "            IList<ClientCard> cards = new List<ClientCard>();\n"
        "            int count = packet.ReadInt32();",
        "            int player = packet.ReadByte();\n"
        "            bool finishable = packet.ReadByte() != 0;\n"
        "            bool cancelable = packet.ReadByte() != 0 || finishable;\n"
        "            int min = _legacy ? packet.ReadByte() : packet.ReadInt32();\n"
        "            int max = _legacy ? packet.ReadByte() : packet.ReadInt32();\n"
        "\n"
        "            IList<ClientCard> cards = new List<ClientCard>();\n"
        "            int count = _legacy ? packet.ReadByte() : packet.ReadInt32();")
replace(behavior,
        "            int count2 = packet.ReadInt32();\n"
        "            for (int i = 0; i < count2; ++i)\n"
        "            {\n"
        "                int id = packet.ReadInt32();",
        "            int count2 = _legacy ? packet.ReadByte() : packet.ReadInt32();\n"
        "            for (int i = 0; i < count2; ++i)\n"
        "            {\n"
        "                int id = packet.ReadInt32();")
replace(behavior,
        "            BinaryWriter reply = GamePacketFactory.Create(CtosMessage.Response);\n"
        "            reply.Write(selected.Count);\n"
        "            for (int i = 0; i < selected.Count; ++i)\n"
        "            {\n"
        "                int id = 0;\n"
        "                for (int j = 0; j < count; ++j)\n"
        "                {\n"
        "                    if (cards[j] == null) continue;\n"
        "                    if (cards[j].Equals(selected[i]))\n"
        "                    {\n"
        "                        id = j;\n"
        "                        break;\n"
        "                    }\n"
        "                }\n"
        "                reply.Write(id);\n"
        "            }\n"
        "\n"
        "            Connection.Send(reply);",
        "            BinaryWriter reply = GamePacketFactory.Create(CtosMessage.Response);\n"
        "            if (_legacy)\n"
        "            {\n"
        "                reply.Write((byte)selected.Count);\n"
        "                for (int i = 0; i < selected.Count; ++i)\n"
        "                {\n"
        "                    int id = 0;\n"
        "                    for (int j = 0; j < cards.Count; ++j)\n"
        "                    {\n"
        "                        if (cards[j] == null) continue;\n"
        "                        if (cards[j].Equals(selected[i])) { id = j; break; }\n"
        "                    }\n"
        "                    reply.Write((byte)id);\n"
        "                }\n"
        "                Connection.Send(reply);\n"
        "                return;\n"
        "            }\n"
        "            reply.Write(selected.Count);\n"
        "            for (int i = 0; i < selected.Count; ++i)\n"
        "            {\n"
        "                int id = 0;\n"
        "                for (int j = 0; j < count; ++j)\n"
        "                {\n"
        "                    if (cards[j] == null) continue;\n"
        "                    if (cards[j].Equals(selected[i]))\n"
        "                    {\n"
        "                        id = j;\n"
        "                        break;\n"
        "                    }\n"
        "                }\n"
        "                reply.Write(id);\n"
        "            }\n"
        "\n"
        "            Connection.Send(reply);")

# ---- 6a4. legacy shuffle hand/extra count byte and misc widths -------------
replace(behavior,
        "        private void OnShuffleHand(BinaryReader packet)\n"
        "        {\n"
        "            int player = GetLocalPlayer(packet.ReadByte());\n"
        "            packet.ReadInt32();",
        "        private void OnShuffleHand(BinaryReader packet)\n"
        "        {\n"
        "            int player = GetLocalPlayer(packet.ReadByte());\n"
        "            if (_legacy) packet.ReadByte(); else packet.ReadInt32();")
replace(behavior,
        "        private void OnShuffleExtra(BinaryReader packet)\n"
        "        {\n"
        "            int player = GetLocalPlayer(packet.ReadByte());\n"
        "            packet.ReadInt32();",
        "        private void OnShuffleExtra(BinaryReader packet)\n"
        "        {\n"
        "            int player = GetLocalPlayer(packet.ReadByte());\n"
        "            if (_legacy) packet.ReadByte(); else packet.ReadInt32();")

# ---- 6a5. legacy confirm/sort/playerhint/swap-grave -------------------------
LEGACY_HELPERS3 = """        private void OnConfirmCardsLegacy(BinaryReader packet)
        {
            packet.ReadByte();
            packet.ReadByte();
            int count = packet.ReadByte();
            for (int i = 0; i < count; ++i)
            {
                int cardId = packet.ReadInt32();
                int player = GetLocalPlayer(packet.ReadByte());
                int loc = packet.ReadByte();
                int seq = packet.ReadByte();
                ClientCard card = _duel.GetCard(player, (CardLocation)loc, seq);
                if (cardId > 0 && card != null) card.SetId(cardId);
            }
        }

        private void OnCardSortingLegacy(BinaryReader packet)
        {
            int player = GetLocalPlayer(packet.ReadByte());
            int count = packet.ReadByte();
            IList<ClientCard> originalCards = new List<ClientCard>();
            IList<ClientCard> cards = new List<ClientCard>();
            for (int i = 0; i < count; ++i)
            {
                int id = packet.ReadInt32();
                int controler = GetLocalPlayer(packet.ReadByte());
                CardLocation loc = (CardLocation)packet.ReadByte();
                int seq = packet.ReadByte();
                ClientCard card;
                if (((int)loc & (int)CardLocation.Overlay) != 0)
                    card = new ClientCard(id, CardLocation.Overlay, -1, player);
                else
                    card = _duel.GetCard(controler, loc, seq);
                if (card == null) continue;
                if (id != 0) card.SetId(id);
                originalCards.Add(card);
                cards.Add(card);
            }
            IList<ClientCard> selected = _ai.OnCardSorting(cards);
            byte[] result = new byte[count];
            for (int i = 0; i < count; ++i)
            {
                int id = i;
                for (int j = 0; j < count; ++j)
                {
                    if (selected[j] == null) continue;
                    if (selected[j].Equals(originalCards[i])) { id = j; break; }
                }
                result[i] = (byte)id;
            }
            BinaryWriter reply = GamePacketFactory.Create(CtosMessage.Response);
            reply.Write(result);
            Connection.Send(reply);
        }

"""
if "OnConfirmCardsLegacy" not in behavior.read_text(encoding="utf-8-sig"):
    replace(behavior,
            "        private void OnRetry(BinaryReader packet)",
            LEGACY_HELPERS3 + "        private void OnRetry(BinaryReader packet)")
replace(behavior,
        "        private void OnConfirmCards(BinaryReader packet)\n        {\n            /*int playerid = */packet.ReadByte();",
        "        private void OnConfirmCards(BinaryReader packet)\n        {\n            if (_legacy) { OnConfirmCardsLegacy(packet); return; }\n            /*int playerid = */packet.ReadByte();")
replace(behavior,
        "        private void OnCardSorting(BinaryReader packet)\n        {\n            int player = GetLocalPlayer(packet.ReadByte());",
        "        private void OnCardSorting(BinaryReader packet)\n        {\n            if (_legacy) { OnCardSortingLegacy(packet); return; }\n            int player = GetLocalPlayer(packet.ReadByte());")
replace(behavior,
        "            ulong description = packet.ReadUInt64();",
        "            ulong description = _legacy ? (uint)packet.ReadInt32() : packet.ReadUInt64();")
replace(behavior,
        "        private void OnSwapGraveDeck(BinaryReader packet)\n"
        "        {\n"
        "            int player = GetLocalPlayer(packet.ReadByte());\n"
        "            int extra_insert_off = packet.ReadInt32();",
        "        private void OnSwapGraveDeck(BinaryReader packet)\n"
        "        {\n"
        "            int player = GetLocalPlayer(packet.ReadByte());\n"
        "            if (_legacy)\n"
        "            {\n"
        "                var field = _duel.Fields[player];\n"
        "                int n = field.Graveyard.Count;\n"
        "                var bits = new BitArray(n);\n"
        "                for (int i = 0; i < n; ++i)\n"
        "                {\n"
        "                    int tp = field.Graveyard[i] != null ? field.Graveyard[i].Type : 0;\n"
        "                    if ((tp & ((int)CardType.Fusion | (int)CardType.Synchro | (int)CardType.Xyz | (int)CardType.Link)) != 0)\n"
        "                        bits[i] = true;\n"
        "                }\n"
        "                field.SwapDeckAndGrave(bits, 0);\n"
        "                return;\n"
        "            }\n"
        "            int extra_insert_off = packet.ReadInt32();")

# ---- 6b. ERROR_MSG: handle legacy + extended deck errors and version hint --
ERRMSG_HEAD = """        private void OnErrorMsg(BinaryReader packet)
        {
            int msg = packet.ReadByte();
            // align
            packet.ReadByte();
            packet.ReadByte();
            packet.ReadByte();
            if (msg == 2) //ERRMSG_DECKERROR
            {
                int flag = packet.ReadInt32();
                packet.ReadInt32();
                packet.ReadInt32();
                packet.ReadInt32();
                int code = packet.ReadInt32();
                if (flag <= 5) //DECKERROR_CARDCOUNT
                {
                    NamedCard card = NamedCard.Get(code);
                    if (card != null)
                        _ai.OnDeckError(card.Name);
                    else
                        _ai.OnDeckError("Unknown Card");
                }
                else
                    _ai.OnDeckError("DECK");
            }
"""
ERRMSG_PATCHED = ERRMSG_HEAD + """            else if (msg == 4) //ERRMSG_VERERROR: server includes its version
            {
                try { int serverVersion = packet.ReadInt32(); Kira.KiraSession.Current?.OnVersionRejected(serverVersion); }
                catch { }
            }
            Connection.Close();
        }"""
ERRMSG_UPSTREAM = ERRMSG_HEAD + """            Connection.Close();
        }"""
ERRMSG_NEW = """        private void OnErrorMsg(BinaryReader packet)
        {
            int msg = packet.ReadByte();
            // align
            packet.ReadByte();
            packet.ReadByte();
            packet.ReadByte();
            int remaining = (int)(packet.BaseStream.Length - packet.BaseStream.Position);
            if (msg == 2) //ERRMSG_DECKERROR
            {
                string reason = "未知卡组错误";
                if (remaining >= 20)
                {
                    int flag = packet.ReadInt32();
                    packet.ReadInt32();
                    packet.ReadInt32();
                    packet.ReadInt32();
                    int code = packet.ReadInt32();
                    if (flag <= 5)
                    {
                        NamedCard card = NamedCard.Get(code);
                        reason = card != null ? "卡表/卡组限制（" + card.Name + "）" : "卡组错误（卡 " + code + "）";
                        _ai.OnDeckError(card != null ? card.Name : "Unknown Card");
                    }
                    else
                    {
                        reason = "卡组错误（flag=" + flag + "）";
                        _ai.OnDeckError("DECK");
                    }
                }
                else if (remaining >= 4)
                {
                    uint packed = packet.ReadUInt32();
                    int errType = (int)(packed >> 28);
                    int cardId = (int)(packed & 0x0FFFFFFF);
                    NamedCard card = cardId > 0 ? NamedCard.Get(cardId) : null;
                    if (errType == 1) reason = "卡表限制（禁止卡）" + (card != null ? "：" + card.Name : "");
                    else if (errType == 2) reason = "OCG 限定卡" + (card != null ? "：" + card.Name : "");
                    else if (errType == 3) reason = "TCG 限定卡" + (card != null ? "：" + card.Name : "");
                    else if (errType == 4) reason = "未知卡" + (card != null ? "：" + card.Name : "");
                    else if (errType == 5) reason = "卡数不正确";
                    else reason = "卡组错误（code=" + errType + "）";
                    _ai.OnDeckError(reason);
                }
                Kira.KiraSession.Current?.OnJoinError("卡组被服务器拒绝：" + reason);
            }
            else if (msg == 4) //ERRMSG_VERERROR: server includes its version
            {
                try { int serverVersion = packet.ReadInt32(); Kira.KiraSession.Current?.OnVersionRejected(serverVersion); }
                catch { }
            }
            else if (msg == 1 && remaining >= 4)
            {
                try { int code = packet.ReadInt32(); Kira.KiraSession.Current?.OnJoinError("服务器拒绝进入房间（code=0x" + code.ToString("x") + "）"); }
                catch { }
            }
            Connection.Close();
        }"""
migrate(behavior, ERRMSG_PATCHED, ERRMSG_UPSTREAM)
replace(behavior, ERRMSG_UPSTREAM, ERRMSG_NEW)

# ---- 6c. MSG_START: 233/legacy protocol has duel_rule byte before LP --------
replace(behavior,
        "            /*int duel_rule = packet.ReadByte();\n"
        "            _ai.Duel.IsNewRule = (duel_rule == 4);\n"
        "            _ai.Duel.IsNewRule2020 = (duel_rule >= 5);*/\n"
        "            _duel.Fields[GetLocalPlayer(0)].LifePoints = packet.ReadInt32();",
        "            if (packet.BaseStream.Length - packet.BaseStream.Position >= 17)\n"
        "            {\n"
        "                int duel_rule = packet.ReadByte();\n"
        "                _ai.Duel.IsNewRule = (duel_rule == 4);\n"
        "                _ai.Duel.IsNewRule2020 = (duel_rule >= 5);\n"
        "            }\n"
        "            _duel.Fields[GetLocalPlayer(0)].LifePoints = packet.ReadInt32();")

# ---- 7. public duel event log (no hidden info; feeds the main LLM) ----------
replace(behavior,
        "            _ai.OnNewTurn();",
        "            _ai.OnNewTurn();\n"
        "            Kira.KiraSession.Current?.OnTurnPublic(_duel.Turn, _duel.Player);")
replace(behavior,
        "            _ai.OnNewPhase();",
        "            _ai.OnNewPhase();\n"
        "            Kira.KiraSession.Current?.OnPhasePublic((int)_duel.Phase);")
replace(behavior,
        "            _ai.OnMove(card, previous.controler, previous.location, current.controler, current.location);",
        "            _ai.OnMove(card, previous.controler, previous.location, current.controler, current.location);\n"
        "            Kira.KiraSession.Current?.OnMovePublic(card?.Name, previous.controler, previous.location, current.controler, current.location);")
replace(behavior,
        "            _duel.Fields[1 - attackcard.Controller].UnderAttack = true;",
        "            _duel.Fields[1 - attackcard.Controller].UnderAttack = true;\n"
        "            Kira.KiraSession.Current?.OnAttackPublic(attackcard?.Name, defendcard?.Name, info1.controler);")
replace(behavior,
        '            if (_debug)\n'
        '                Logger.WriteLine("(" + player.ToString() + " got damage , LifePoint left = " + final.ToString() + ")");\n'
        '            _duel.Fields[player].LifePoints = final;',
        '            if (_debug)\n'
        '                Logger.WriteLine("(" + player.ToString() + " got damage , LifePoint left = " + final.ToString() + ")");\n'
        '            _duel.Fields[player].LifePoints = final;\n'
        "            Kira.KiraSession.Current?.OnDamagePublic(player, final);")
replace(behavior,
        "            _ai.OnChaining(card, cc);",
        "            _ai.OnChaining(card, cc);\n"
        "            Kira.KiraSession.Current?.OnChainPublic(card?.Name, cc);")
replace(behavior,
        "        private void OnSummoned(BinaryReader packet)\n"
        "        {\n"
        "            foreach (ClientCard card in _duel.SummoningCards)\n"
        "            {\n"
        "                _duel.LastSummonedCards.Add(card);\n"
        "            }\n"
        "            _duel.SummoningCards.Clear();\n"
        "        }",
        "        private void OnSummoned(BinaryReader packet)\n"
        "        {\n"
        "            foreach (ClientCard card in _duel.SummoningCards)\n"
        "            {\n"
        "                _duel.LastSummonedCards.Add(card);\n"
        "                Kira.KiraSession.Current?.OnSummonPublic(card?.Name, false, _duel.LastSummonPlayer);\n"
        "            }\n"
        "            _duel.SummoningCards.Clear();\n"
        "        }")
replace(behavior,
        "        private void OnSpSummoned(BinaryReader packet)\n"
        "        {\n"
        "            foreach (ClientCard card in _duel.SummoningCards)\n"
        "            {\n"
        "                card.IsSpecialSummoned = true;\n"
        "                _duel.LastSummonedCards.Add(card);\n"
        "            }\n"
        "            _ai.OnSpSummoned();\n"
        "            _duel.SummoningCards.Clear();\n"
        "        }",
        "        private void OnSpSummoned(BinaryReader packet)\n"
        "        {\n"
        "            foreach (ClientCard card in _duel.SummoningCards)\n"
        "            {\n"
        "                card.IsSpecialSummoned = true;\n"
        "                _duel.LastSummonedCards.Add(card);\n"
        "                Kira.KiraSession.Current?.OnSummonPublic(card?.Name, true, _duel.LastSummonPlayer);\n"
        "            }\n"
        "            _ai.OnSpSummoned();\n"
        "            _duel.SummoningCards.Clear();\n"
        "        }")

print(f"KiraYgoBridge patch applied to {ROOT}")
for line in LOG:
    print("  " + line)
