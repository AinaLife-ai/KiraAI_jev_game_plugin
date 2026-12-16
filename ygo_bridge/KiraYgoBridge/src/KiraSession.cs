using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Threading;
using Microsoft.Data.Sqlite;
using WindBot.Game.AI;
using YGOSharp.OCGWrapper;

namespace WindBot.Game.Kira
{
    /// <summary>One bridge session = one seat in one room. Owns the GameClient
    /// thread, the pending engine decision, room gates and the public snapshot.</summary>
    public sealed class KiraSession
    {
        public static KiraSession Current;
        public bool ExternalControl = true;
        public int DecisionTimeoutMs = 110000;

        public GameClient Client;
        public GameBehavior Behavior;
        public string RoomName = "";
        public string Server = "";
        public string DeckName = "";
        public string PlayerName = "KiraAI";

        private readonly object _sync = new object();
        private KiraDecision _pending;
        private int[] _indices;
        private readonly ManualResetEventSlim _signal = new ManualResetEventSlim(false);
        private Action _readyAction;
        private Action _startAction;
        private bool _wantReady;
        private bool _wantStart;
        private bool _duelActive;
        private bool _ended;
        private string _winner = "";
        private Thread _thread;
        private readonly List<string> _log = new List<string>();
        private readonly List<string> _publicLog = new List<string>();
        private readonly List<string> _chatLog = new List<string>();
        private string _roomInfo = "";
        private string _lastError = "";
        private int _serverVersionHint = 0;
        private bool _versionRejected = false;
        private bool _joinRejected = false;
        private string _joinError = "";

        public const int DefaultProtocolVersion = 0x1362;          // 233 server PRO_VERSION (2026-12)
        public const int DefaultClientVersion = 41 | (11 << 16);   // EDOPro 41.0 + core 11.0
        private int _protocolVersion = DefaultProtocolVersion;
        public int ProtocolVersion { get => _protocolVersion; set => _protocolVersion = value; }

        public KiraSession()
        {
            Current = this;
        }

        public string LastError => _lastError;

        public void OnVersionRejected(int version)
        {
            if (version <= 0) return;
            lock (_sync) { _serverVersionHint = version; _versionRejected = true; }
            Log($"服务器要求客户端版本 0x{version:x4}（当前 0x{_protocolVersion:x4}）");
        }

        public void OnJoinError(string reason)
        {
            lock (_sync)
            {
                _joinError = reason ?? "";
                _joinRejected = true;
            }
            Log("进房被拒绝: " + reason);
        }

        public KiraDecision PendingDecision
        {
            get { lock (_sync) return _pending; }
        }

        public void Log(string message)
        {
            lock (_sync)
            {
                _log.Add(message);
                if (_log.Count > 40) _log.RemoveAt(0);
            }
            Logger.WriteLine("[kira] " + message);
        }

        // Public duel events shown to the main LLM (never private info).
        public void Public(string message)
        {
            if (string.IsNullOrWhiteSpace(message)) return;
            lock (_sync)
            {
                _publicLog.Add(message);
                if (_publicLog.Count > 80) _publicLog.RemoveAt(0);
            }
        }

        // ---- decision pump -------------------------------------------------

        public T AwaitDecision<T>(KiraDecision decision, Func<T> fallback)
        {
            lock (_sync)
            {
                _pending = decision;
                _indices = null;
                _signal.Reset();
            }
            Log($"等待决策[{decision.Kind}] {decision.Hint}（{decision.Options.Count} 个选项）");
            bool signaled;
            try { signaled = _signal.Wait(DecisionTimeoutMs); }
            finally { }
            object result;
            if (!signaled)
            {
                Log("决策超时，暂由内置 AI 接管这一步");
                lock (_sync) { _pending = null; }
                return fallback();
            }
            try
            {
                int[] indices;
                KiraDecision current;
                lock (_sync) { indices = _indices; current = _pending; }
                if (current == null) return fallback();
                result = current.Apply(indices);
            }
            catch (Exception ex)
            {
                Log("选项执行失败，回退内置 AI: " + ex.ToString().Replace("\n", " | "));
                lock (_sync) { _pending = null; }
                return fallback();
            }
            lock (_sync)
            {
                Log($"已执行[{decision.Kind}] 选项 {string.Join(",", _indices)}");
                _pending = null;
                _indices = null;
            }
            return (T)result;
        }

        public Dictionary<string, object> Submit(string option)
        {
            KiraDecision decision;
            lock (_sync) decision = _pending;
            if (decision == null)
                return Err("当前没有等待你决策的问题（局面已推进），请先 state 刷新");
            var indices = new List<int>();
            foreach (string piece in option.Split(',', StringSplitOptions.RemoveEmptyEntries))
            {
                string text = piece.Trim().TrimStart('#');
                if (!int.TryParse(text, out int value))
                    return Err($"无法解析选项编号：{piece}");
                indices.Add(value);
            }
            if (indices.Count == 0 && !decision.Cancelable && decision.Min > 0)
                return Err("空选择不被允许");
            bool cancelOnly = indices.Count == 1 && decision.Options.Count > 0
                              && indices[0] == decision.Options.Count - 1
                              && decision.Options[indices[0]]["action"].ToString() == "cancel";
            if (!decision.Multi && indices.Count != 1 && !(indices.Count == 0 && decision.Cancelable))
                return Err("该决策只能单选");
            if (decision.Multi && !cancelOnly)
            {
                if (indices.Count < decision.Min || indices.Count > decision.Max)
                    return Err($"需要选择 {decision.Min}-{decision.Max} 张，当前 {indices.Count} 张");
            }
            foreach (int i in indices)
                if (i < 0 || i >= decision.Options.Count)
                    return Err($"选项 {i} 不存在（共 {decision.Options.Count} 项）");
            if (decision.Sum.HasValue && indices.Count > 0)
            {
                int sum = decision.Sum.Value;
                int s1 = 0, s2 = 0;
                foreach (int i in indices)
                {
                    if (i < decision.SumValues1.Length) s1 += decision.SumValues1[i];
                    if (i < decision.SumValues2.Length) s2 += decision.SumValues2[i];
                }
                bool sumOk = decision.SumMode
                    ? (s1 == sum || s2 == sum)
                    : (s1 >= sum || s2 >= sum);
                if (!sumOk)
                    return Err($"所选卡数值合计不满足（需要 {(decision.SumMode ? "=" : ">=")} {sum}，已选合计 {s1}/{s2}）");
            }
            lock (_sync)
            {
                if (_pending == null)
                    return Err("决策已被处理，请刷新");
                _indices = indices.ToArray();
                _signal.Set();
            }
            return Ok(new Dictionary<string, object> { ["accepted"] = true });
        }

        // ---- room lifecycle -------------------------------------------------

        public Dictionary<string, object> HostOrJoin(string room, string deck, string server,
            string password, string name, string mode, bool autoName = false)
        {
            try
            {
                string deckPath;
                var deckResult = ResolveDeck(deck, out deckPath);
                if (deckResult != null)
                    return deckResult;
                string host = "127.0.0.1";
                int port = 7911;
                if (!string.IsNullOrWhiteSpace(server))
                {
                    var parts = server.Trim().Split(':');
                    host = parts[0];
                    if (parts.Length > 1) int.TryParse(parts[1], out port);
                }
                if (port == 0) port = 7911;
                string cleanRoom = (room ?? "").Trim();
                if (string.IsNullOrEmpty(cleanRoom) && autoName)
                    cleanRoom = "Kira-" + Guid.NewGuid().ToString("N").Substring(0, 6);
                string roomInfo = cleanRoom;
                if (!string.IsNullOrEmpty(password))
                    roomInfo = roomInfo + "#" + password;
                string serverText = $"{host}:{port}";
                string playerName = string.IsNullOrWhiteSpace(name) ? PlayerName : name;

                for (int attempt = 0; attempt < 2; attempt++)
                {
                    Close();
                    int proto = _protocolVersion;
                    lock (_sync)
                    {
                        _serverVersionHint = 0;
                        _versionRejected = false;
                        _joinRejected = false;
                        _joinError = "";
                        _publicLog.Clear();
                        _chatLog.Clear();
                    }
                    RoomName = cleanRoom;
                    _roomInfo = roomInfo;
                    Server = serverText;
                    DeckName = deck ?? "";
                    PlayerName = playerName;
                    _ended = false;
                    _duelActive = false;
                    _winner = "";
                    _wantReady = _wantStart = false;
                    _readyAction = _startAction = null;
                    var info = new WindBotInfo
                    {
                        Name = playerName,
                        Deck = null,
                        DeckFile = deckPath,
                        Host = host,
                        Port = port,
                        HostInfo = roomInfo,
                        Chat = true,
                        Version = proto,
                        ClientVersion = DefaultClientVersion,
                    };
                    Client = new GameClient(info);
                    Behavior = null;
                    var newClient = Client;
                    _thread = new Thread(() => RunClient(newClient)) { IsBackground = true };
                    _thread.Start();
                    Log($"连接服务器 {Server} 房间「{cleanRoom}」卡组 {DeckName}（协议 0x{proto:x4}）");
                    // Wait for the room handshake (or a rejected/closed connection).
                    var deadline = DateTime.UtcNow.AddSeconds(12);
                    bool everConnected = false;
                    bool seated = false;
                    DateTime seatedAt = default;
                    bool retry = false;
                    while (DateTime.UtcNow < deadline)
                    {
                        if (Client?.Connection != null && Client.Connection.IsConnected)
                            everConnected = true;
                        var roomState = Behavior?.BridgeRoom;
                        if (roomState != null && roomState.Position >= 0)
                        {
                            if (!seated) { seated = true; seatedAt = DateTime.UtcNow; }
                            // Wait briefly for HsPlayerEnter packets so players/opponent
                            // are populated before we report the join result.
                            if (PlayerNames().Count >= 1 &&
                                (DateTime.UtcNow - seatedAt).TotalMilliseconds >= 350)
                            {
                                return Ok(new Dictionary<string, object>
                                {
                                    ["room"] = RoomName,
                                    ["opponent"] = OpponentName(),
                                    ["players"] = PlayerNames(),
                                    ["is_host"] = roomState.IsHost,
                                    ["password_protected"] = !string.IsNullOrEmpty(password),
                                    ["protocol_version"] = $"0x{proto:x4}",
                                });
                            }
                        }
                        int hint;
                        bool rejected;
                        string joinErr;
                        bool joinRejected;
                        lock (_sync)
                        {
                            hint = _serverVersionHint;
                            rejected = _versionRejected;
                            joinErr = _joinError;
                            joinRejected = _joinRejected;
                        }
                        if (joinRejected)
                        {
                            Close();
                            return Err(string.IsNullOrEmpty(joinErr) ? "服务器拒绝进入房间" : joinErr);
                        }
                        if (rejected)
                        {
                            bool canRetry = attempt == 0 && hint > 0 && hint != _protocolVersion;
                            if (canRetry) _protocolVersion = hint;
                            Close();
                            if (canRetry)
                            {
                                Log($"自动切换协议版本为 0x{hint:x4} 并重试进房");
                                retry = true;
                                break;
                            }
                            return Err(hint > 0
                                ? $"服务器拒绝客户端版本：要求 0x{hint:x4}，当前 0x{_protocolVersion:x4}"
                                : $"服务器拒绝客户端版本（协议 0x{_protocolVersion:x4}）");
                        }
                        if (everConnected && (Client?.Connection == null || !Client.Connection.IsConnected))
                        {
                            bool canRetry = attempt == 0 && hint > 0 && hint != _protocolVersion;
                            if (canRetry) _protocolVersion = hint;
                            Close();
                            if (canRetry)
                            {
                                Log($"连接断开且服务器提示版本 0x{hint:x4}，重试进房");
                                retry = true;
                                break;
                            }
                            return Err($"连接或进房失败：{serverText} 不可达或服务器拒绝" +
                                       $"（检查地址/房名/密码/协议版本 0x{_protocolVersion:x4}）");
                        }
                        Thread.Sleep(100);
                    }
                    if (retry) continue;
                    if (seated && Client?.Connection != null && Client.Connection.IsConnected)
                    {
                        return Ok(new Dictionary<string, object>
                        {
                            ["room"] = RoomName, ["pending"] = "已连接，等待服务器分配座位",
                            ["opponent"] = OpponentName(), ["players"] = PlayerNames(),
                            ["protocol_version"] = $"0x{proto:x4}",
                        });
                    }
                    Close();
                    return Err($"连接或进房失败：{serverText} 超时或服务器拒绝" +
                               $"（检查地址/房名/密码/协议版本 0x{proto:x4}）");
                }
                Close();
                return Err($"连接或进房失败：{serverText}（协议版本协商失败）");
            }
            catch (Exception ex)
            {
                Close();
                return Err("建房/进房异常: " + ex.Message);
            }
        }

        private void RunClient(GameClient client)
        {
            try
            {
                client.Start();
                if (ReferenceEquals(Client, client))
                    Behavior = client.Behavior;
                while (ReferenceEquals(Client, client) &&
                       client.Connection != null && client.Connection.IsConnected)
                {
                    try { client.Tick(); }
                    catch (Exception ex) { Log("数据包处理异常: " + ex.ToString().Replace("\n", " | ")); }
                    Thread.Sleep(15);
                }
            }
            catch (Exception ex)
            {
                Log("连接中断: " + ex.Message);
            }
            finally
            {
                if (ReferenceEquals(Client, client))
                {
                    if (_duelActive)
                    {
                        _duelActive = false;
                        _ended = true;
                    }
                }
                Log("与服务器断开连接");
            }
        }

        public void OnReadyGate(Action action)
        {
            lock (_sync) _readyAction = action;
            Log("已进入准备阶段（等待 op=ready）");
            if (_wantReady) Ready();
        }

        public void OnStartGate(Action action)
        {
            lock (_sync) _startAction = action;
            if (_wantStart) StartDuel();
        }

        public Dictionary<string, object> Ready()
        {
            if (Client == null)
                return Err("未在房间内（先 host/join）");
            Action action;
            lock (_sync)
            {
                _wantReady = true;
                action = _readyAction;
                _readyAction = null;
            }
            if (action == null)
            {
                if (Behavior?.BridgeRoom != null && Behavior.BridgeRoom.Position >= 0)
                {
                    Behavior.BridgeRoom.IsReady[Behavior.BridgeRoom.Position] = true;
                    Behavior.BridgeSendReady();
                    Log("已准备");
                    return Ok(new Dictionary<string, object> { ["ready"] = true });
                }
                return Ok(new Dictionary<string, object> { ["ready"] = "已登记，待服务器分配座位后自动准备" });
            }
            action();
            Log("已准备");
            return Ok(new Dictionary<string, object> { ["ready"] = true });
        }

        public Dictionary<string, object> StartDuel()
        {
            Action action;
            lock (_sync)
            {
                _wantStart = false;
                action = _startAction;
                _startAction = null;
            }
            if (action != null)
            {
                action();
                Log("房主开始对局");
                return Ok(new Dictionary<string, object> { ["started"] = true });
            }
            // Readiness can arrive just after op=ready (the server broadcasts
            // HS_PLAYER_CHANGE asynchronously). Wait briefly so a host LLM that
            // calls ready→start back-to-back does not fail on a race.
            var deadline = DateTime.UtcNow.AddSeconds(2.5);
            while (DateTime.UtcNow < deadline)
            {
                var room = Behavior?.BridgeRoom;
                if (room != null && room.IsHost && room.Players >= 2 &&
                    room.IsReady[0] && room.IsReady[1])
                {
                    Behavior.BridgeSendStart();
                    Log("房主开始对局");
                    return Ok(new Dictionary<string, object> { ["started"] = true });
                }
                if (room != null && !room.IsHost && room.Players >= 2)
                    break;
                Thread.Sleep(100);
            }
            return Err("现在不能开始：需要双方进房并 ready，且你是房主（可先 state 查看房间状态）");
        }

        public Dictionary<string, object> SetDeck(string deck)
        {
            string deckPath;
            var error = ResolveDeck(deck, out deckPath);
            if (error != null) return error;
            if (Client != null && Behavior != null && _duelActive)
                return Err("对局进行中不能更换卡组");
            if (Client != null && Behavior != null)
            {
                var loaded = Deck.Load(deckPath);
                if (loaded == null)
                    return Err("卡组文件读取失败: " + deck);
                DeckName = deck;
                Behavior.BridgeUpdateDeck(loaded);
                Log("已更换卡组并重发 deck: " + deck);
                return Ok(new Dictionary<string, object> { ["deck"] = deck });
            }
            DeckName = deck;
            return Ok(new Dictionary<string, object> { ["deck"] = deck, ["note"] = "将在进房时使用" });
        }

        private Dictionary<string, object> ResolveDeck(string deck, out string deckPath)
        {
            return ResolveDeckPath(deck, out deckPath);
        }

        private static Dictionary<string, object> ResolveDeckPath(string deck, out string deckPath)
        {
            deckPath = null;
            if (string.IsNullOrWhiteSpace(deck))
            {
                string decksDir = Path.Combine(Program.AssetPath ?? "", "Decks");
                string fallback = Path.Combine(decksDir, "AI_DarkMagician.ydk");
                if (!File.Exists(fallback) && Directory.Exists(decksDir))
                {
                    try
                    {
                        fallback = Directory.GetFiles(decksDir, "*.ydk")
                            .OrderBy(f => Path.GetFileName(f), StringComparer.OrdinalIgnoreCase)
                            .FirstOrDefault() ?? fallback;
                    }
                    catch { }
                }
                if (File.Exists(fallback)) deckPath = fallback;
                return null;
            }
            string name = Path.GetFileName(deck.Trim());
            if (name.EndsWith(".ydk", StringComparison.OrdinalIgnoreCase))
                name = name.Substring(0, name.Length - 4);
            string candidate = Path.Combine(Program.AssetPath ?? "", "Decks", name + ".ydk");
            if (!File.Exists(candidate))
                return Err($"卡组不存在：{deck}（先 build_deck 或 decks 查看）");
            deckPath = candidate;
            return null;
        }

        public void Close()
        {
            try { Client?.Connection?.Close(); } catch { }
            Client = null;
            Behavior = null;
            RoomName = "";
            _roomInfo = "";
            Server = "";
            DeckName = "";
            _winner = "";
            _ended = false;
            _duelActive = false;
            _wantReady = false;
            _wantStart = false;
            _readyAction = null;
            _startAction = null;
            lock (_sync)
            {
                _pending = null;
                _indices = null;
                _publicLog.Clear();
                _chatLog.Clear();
                _signal.Set();
            }
        }

        public void OnDuelStart()
        {
            _duelActive = true;
            _ended = false;
            Public("对局开始");
            Log("对局开始");
        }

        public void OnDuelEnd()
        {
            _duelActive = false;
            _ended = true;
            Public("对局结束");
            Log("对局结束");
        }

        public void OnWin(int result)
        {
            _winner = result == 0 ? "我方" : result == 1 ? "对手" : "平局";
            Public("胜负结果: " + _winner);
            Log("胜负结果: " + _winner);
        }

        public void OnChat(string who, string message)
        {
            if (string.IsNullOrWhiteSpace(message)) return;
            lock (_sync)
            {
                _chatLog.Add($"{who}: {message}");
                if (_chatLog.Count > 40) _chatLog.RemoveAt(0);
            }
        }

        // ---- public duel events -------------------------------------------

        private static string LocName(int loc)
        {
            switch ((YGOSharp.OCGWrapper.Enums.CardLocation)loc)
            {
                case YGOSharp.OCGWrapper.Enums.CardLocation.Deck: return "卡组";
                case YGOSharp.OCGWrapper.Enums.CardLocation.Hand: return "手牌";
                case YGOSharp.OCGWrapper.Enums.CardLocation.MonsterZone: return "怪兽区";
                case YGOSharp.OCGWrapper.Enums.CardLocation.SpellZone: return "魔陷区";
                case YGOSharp.OCGWrapper.Enums.CardLocation.Grave: return "墓地";
                case YGOSharp.OCGWrapper.Enums.CardLocation.Removed: return "除外";
                case YGOSharp.OCGWrapper.Enums.CardLocation.Extra: return "额外";
                case YGOSharp.OCGWrapper.Enums.CardLocation.Overlay: return "超量素材";
                default: return "场上";
            }
        }

        public void OnTurnPublic(int turn, int player)
        {
            Public($"第{turn}回合开始（{(player == 0 ? "我方" : "对手")}）");
        }

        public void OnPhasePublic(int phase)
        {
            string name;
            switch ((YGOSharp.OCGWrapper.Enums.DuelPhase)phase)
            {
                case YGOSharp.OCGWrapper.Enums.DuelPhase.Draw: name = "抽卡"; break;
                case YGOSharp.OCGWrapper.Enums.DuelPhase.Standby: name = "准备"; break;
                case YGOSharp.OCGWrapper.Enums.DuelPhase.Main1: name = "主要1"; break;
                case YGOSharp.OCGWrapper.Enums.DuelPhase.Main2: name = "主要2"; break;
                case YGOSharp.OCGWrapper.Enums.DuelPhase.End: name = "结束"; break;
                default: name = "战斗"; break;
            }
            Public($"进入{name}阶段");
        }

        public void OnMovePublic(string cardName, int fromCtrl, int fromLoc, int toCtrl, int toLoc)
        {
            if (fromLoc == toLoc && fromCtrl == toCtrl) return;
            if (toLoc == (int)YGOSharp.OCGWrapper.Enums.CardLocation.Hand)
                Public($"{(toCtrl == 0 ? "我方" : "对手")}从{LocName(fromLoc)}把1张卡加入手牌");
            else if (toLoc == (int)YGOSharp.OCGWrapper.Enums.CardLocation.Grave)
                Public($"{cardName ?? "?"} 送去{(toCtrl == 0 ? "我方" : "对手")}墓地");
            else if (toLoc == (int)YGOSharp.OCGWrapper.Enums.CardLocation.Removed)
                Public($"{cardName ?? "?"} 被除外");
            else if (toLoc == (int)YGOSharp.OCGWrapper.Enums.CardLocation.Deck)
                Public($"{cardName ?? "?"} 回到卡组");
            else
                Public($"{(toCtrl == 0 ? "我方" : "对手")}把 {cardName ?? "?"} 放到{LocName(toLoc)}");
        }

        public void OnAttackPublic(string attacker, string defender, int controller)
        {
            if (string.IsNullOrEmpty(defender))
                Public($"{(controller == 0 ? "我方" : "对手")} {attacker} 直接攻击");
            else
                Public($"{(controller == 0 ? "我方" : "对手")} {attacker} 攻击 {defender}");
        }

        public void OnDamagePublic(int player, int finalLp)
        {
            Public($"{(player == 0 ? "我方" : "对手")}受到伤害，LP→{finalLp}");
        }

        public void OnChainPublic(string cardName, int player)
        {
            Public($"{(player == 0 ? "我方" : "对手")}发动连锁效果：{cardName ?? "?"}");
        }

        public void OnSummonPublic(string cardName, bool special, int controller)
        {
            Public($"{(controller == 0 ? "我方" : "对手")}{(special ? "特殊召唤" : "召唤")} {cardName ?? "?"}");
        }

        // ---- decks -----------------------------------------------------------

        public static string DecksDir => Path.Combine(Program.AssetPath ?? "", "Decks");

        /// <summary>Search cards.cdb by name (exact or substring). Lets the main LLM
        /// build any deck by card name without guessing card passwords.</summary>
        public static Dictionary<string, object> SearchCards(string q, bool exact, int limit)
        {
            try
            {
                q = (q ?? "").Trim();
                if (string.IsNullOrEmpty(q)) return Err("缺少搜索关键词 q");
                if (limit <= 0) limit = 10;
                if (limit > 30) limit = 30;
                string cdb = Path.Combine(Program.AssetPath ?? "", "cards.cdb");
                if (!File.Exists(cdb)) return Err("cards.cdb 不存在：" + cdb);
                using var conn = new SqliteConnection("Data Source=" + cdb);
                conn.Open();
                using var cmd = conn.CreateCommand();
                bool byId = long.TryParse(q, out long numericId);
                if (byId)
                {
                    cmd.CommandText =
                        "SELECT d.id, t.name, t.desc, d.type, d.atk, d.def, d.level, d.race, d.attribute " +
                        "FROM datas d JOIN texts t ON d.id = t.id WHERE d.id = $q ORDER BY d.id LIMIT $lim";
                    cmd.Parameters.AddWithValue("$q", numericId);
                }
                else if (exact)
                {
                    cmd.CommandText =
                        "SELECT d.id, t.name, t.desc, d.type, d.atk, d.def, d.level, d.race, d.attribute " +
                        "FROM datas d JOIN texts t ON d.id = t.id WHERE t.name = $q ORDER BY d.id LIMIT $lim";
                    cmd.Parameters.AddWithValue("$q", q);
                }
                else
                {
                    cmd.CommandText =
                        "SELECT d.id, t.name, t.desc, d.type, d.atk, d.def, d.level, d.race, d.attribute " +
                        "FROM datas d JOIN texts t ON d.id = t.id WHERE t.name LIKE $q " +
                        "ORDER BY CASE WHEN t.name = $qexact THEN 0 ELSE 1 END, length(t.name), t.name LIMIT $lim";
                    cmd.Parameters.AddWithValue("$q", "%" + q + "%");
                    cmd.Parameters.AddWithValue("$qexact", q);
                }
                cmd.Parameters.AddWithValue("$lim", limit);
                var cards = new List<Dictionary<string, object>>();
                using var reader = cmd.ExecuteReader();
                while (reader.Read())
                {
                    var card = new Dictionary<string, object>
                    {
                        ["id"] = reader.GetInt64(0),
                        ["name"] = reader.IsDBNull(1) ? "" : reader.GetString(1),
                    };
                    string desc = reader.IsDBNull(2) ? "" : reader.GetString(2);
                    if (!string.IsNullOrEmpty(desc))
                        card["desc"] = desc.Length > 160 ? desc.Substring(0, 160) : desc;
                    if (!reader.IsDBNull(3)) card["type"] = reader.GetInt32(3);
                    if (!reader.IsDBNull(4)) card["atk"] = reader.GetInt32(4);
                    if (!reader.IsDBNull(5)) card["def"] = reader.GetInt32(5);
                    if (!reader.IsDBNull(6)) card["level"] = reader.GetInt32(6);
                    if (!reader.IsDBNull(7)) card["race"] = reader.GetInt32(7);
                    if (!reader.IsDBNull(8)) card["attribute"] = reader.GetInt32(8);
                    cards.Add(card);
                }
                return new Dictionary<string, object> { ["ok"] = true, ["cards"] = cards };
            }
            catch (Exception ex)
            {
                return Err("搜索卡牌失败: " + ex.Message);
            }
        }

        private static List<Dictionary<string, object>> GroupDeckCards(List<string> ids)
        {
            var order = new List<string>();
            var counts = new Dictionary<string, int>();
            foreach (string raw in ids)
            {
                string id = raw.Trim();
                if (id.Length == 0) continue;
                if (!counts.ContainsKey(id))
                {
                    counts[id] = 0;
                    order.Add(id);
                }
                counts[id]++;
            }
            var result = new List<Dictionary<string, object>>();
            foreach (string id in order)
            {
                string display = id;
                if (long.TryParse(id, out long numericId))
                {
                    var named = NamedCard.Get(numericId);
                    if (named != null && !string.IsNullOrEmpty(named.Name)) display = named.Name;
                }
                result.Add(new Dictionary<string, object>
                {
                    ["id"] = id, ["name"] = display, ["count"] = counts[id],
                });
            }
            return result;
        }

        public static Dictionary<string, object> GetDeck(string deck)
        {
            try
            {
                if (string.IsNullOrWhiteSpace(deck)) return Err("缺少卡组名");
                string deckPath;
                var error = ResolveDeckPath(deck, out deckPath);
                if (error != null) return error;
                if (string.IsNullOrEmpty(deckPath) || !File.Exists(deckPath))
                    return Err("卡组不存在：" + deck);
                var zones = ReadYdk(File.ReadAllLines(deckPath));
                return Ok(new Dictionary<string, object>
                {
                    ["name"] = Path.GetFileName(deckPath),
                    ["main"] = GroupDeckCards(zones["main"]),
                    ["extra"] = GroupDeckCards(zones["extra"]),
                    ["side"] = GroupDeckCards(zones["side"]),
                    ["main_count"] = zones["main"].Count,
                    ["extra_count"] = zones["extra"].Count,
                    ["side_count"] = zones["side"].Count,
                });
            }
            catch (Exception ex)
            {
                return Err("读取卡组失败: " + ex.Message);
            }
        }

        public static Dictionary<string, object> ListDecks()
        {
            var list = new List<Dictionary<string, object>>();
            try
            {
                if (Directory.Exists(DecksDir))
                {
                    foreach (string file in Directory.GetFiles(DecksDir, "*.ydk").OrderBy(f => f).Take(200))
                    {
                        var zones = ReadYdk(File.ReadAllLines(file));
                        list.Add(new Dictionary<string, object>
                        {
                            ["name"] = Path.GetFileName(file),
                            ["main"] = zones["main"].Count,
                            ["extra"] = zones["extra"].Count,
                            ["side"] = zones["side"].Count,
                        });
                    }
                }
            }
            catch (Exception ex) { return Err("读取卡组目录失败: " + ex.Message); }
            return new Dictionary<string, object> { ["ok"] = true, ["decks"] = list };
        }

        public static Dictionary<string, object> BuildDeck(string name, string ydk,
            List<string> main, List<string> extra, List<string> side)
        {
            try
            {
                if (string.IsNullOrWhiteSpace(name)) return Err("缺少卡组名");
                name = Path.GetFileName(name);
                if (!name.EndsWith(".ydk", StringComparison.OrdinalIgnoreCase)) name += ".ydk";
                if (!string.IsNullOrEmpty(ydk))
                {
                    var parsed = ReadYdk(ydk.Split('\n'));
                    main = parsed["main"];
                    extra = parsed["extra"];
                    side = parsed["side"];
                }
                main ??= new List<string>();
                extra ??= new List<string>();
                side ??= new List<string>();
                if (main.Count < 40 || main.Count > 60)
                    return Err($"主卡组需 40-60 张，当前 {main.Count}");
                if (extra.Count > 15 || side.Count > 15)
                    return Err("额外/副卡组最多 15 张");
                var counts = new Dictionary<string, int>();
                foreach (string card in main.Concat(extra).Concat(side))
                {
                    if (!long.TryParse(card, out _))
                        return Err($"卡密必须是数字：{card}");
                    counts[card] = counts.GetValueOrDefault(card) + 1;
                    if (counts[card] > 3)
                        return Err($"同名卡超过 3 张：{card}");
                }
                Directory.CreateDirectory(DecksDir);
                var lines = new List<string> { "#created by KiraYgoBridge", "#main" };
                lines.AddRange(main);
                lines.Add("#extra");
                lines.AddRange(extra);
                lines.Add("!side");
                lines.AddRange(side);
                string path = Path.Combine(DecksDir, name);
                File.WriteAllLines(path, lines);
                return new Dictionary<string, object>
                {
                    ["ok"] = true, ["name"] = name,
                    ["main"] = main.Count, ["extra"] = extra.Count, ["side"] = side.Count,
                };
            }
            catch (Exception ex) { return Err("组卡失败: " + ex.Message); }
        }

        private static Dictionary<string, List<string>> ReadYdk(IEnumerable<string> lines)
        {
            var zones = new Dictionary<string, List<string>>
            {
                ["main"] = new List<string>(), ["extra"] = new List<string>(), ["side"] = new List<string>(),
            };
            string zone = "main";
            foreach (string raw in lines)
            {
                string line = raw.Trim();
                if (line.StartsWith("#main")) { zone = "main"; continue; }
                if (line.StartsWith("#extra")) { zone = "extra"; continue; }
                if (line.StartsWith("!side")) { zone = "side"; continue; }
                if (line.StartsWith("#") || line.StartsWith("!")) continue;
                if (long.TryParse(line, out _)) zones[zone].Add(line);
            }
            return zones;
        }

        // ---- snapshot --------------------------------------------------------

        public string OpponentName()
        {
            var room = (Behavior ?? Client?.Behavior)?.BridgeRoom;
            if (room == null) return "";
            int pos = room.Position;
            if (pos == 0 && room.Names.Length > 1) return room.Names[1] ?? "";
            if (pos >= 0 && room.Names.Length > 0) return room.Names[0] ?? "";
            return "";
        }

        public List<string> PlayerNames()
        {
            var room = Behavior?.BridgeRoom;
            if (room == null) return new List<string>();
            return room.Names.Where(n => !string.IsNullOrEmpty(n)).ToList();
        }

        private static string PhaseName(YGOSharp.OCGWrapper.Enums.DuelPhase phase)
        {
            switch (phase)
            {
                case YGOSharp.OCGWrapper.Enums.DuelPhase.Draw: return "draw";
                case YGOSharp.OCGWrapper.Enums.DuelPhase.Standby: return "standby";
                case YGOSharp.OCGWrapper.Enums.DuelPhase.Main1: return "main1";
                case YGOSharp.OCGWrapper.Enums.DuelPhase.Main2: return "main2";
                case YGOSharp.OCGWrapper.Enums.DuelPhase.End: return "end";
                default: return "battle";
            }
        }

        private static Dictionary<string, object> CardView(ClientCard card, bool hideUnknown,
            string zone = null)
        {
            var d = new Dictionary<string, object>();
            bool onField = KiraOptions.IsOnField(card);
            bool faceDown = (card.Position & 0xA) != 0 && (card.Position & 0x5) == 0;
            if (!string.IsNullOrEmpty(zone)) d["zone"] = zone;
            if (card.Sequence >= 0) d["sequence"] = card.Sequence;
            if (hideUnknown && onField && faceDown)
            {
                d["name"] = "里侧卡";
                d["hidden"] = true;
                d["position"] = KiraOptions.PositionName(card.Position);
                return d;
            }
            d["name"] = card.Name;
            d["code"] = card.Id;
            if (card.Attack != 0 || card.Defense != 0)
            {
                d["atk"] = card.Attack;
                d["def"] = card.Defense;
            }
            if (card.Level > 0) d["level"] = card.Level;
            if (card.Rank > 0) d["rank"] = card.Rank;
            if (card.LinkCount > 0) d["link_rating"] = card.LinkCount;
            var typeName = KiraOptions.TypeName(card.Type);
            if (!string.IsNullOrEmpty(typeName)) d["type"] = typeName;
            if (onField) d["position"] = KiraOptions.PositionName(card.Position);
            var named = NamedCard.Get(card.Id);
            if (!string.IsNullOrEmpty(named?.Description))
            {
                string text = named.Description;
                d["effect_text"] = text.Length > 200 ? text.Substring(0, 200) : text;
            }
            return d;
        }

        private static List<Dictionary<string, object>> Zone(IEnumerable<ClientCard> cards, bool hide,
            string zone = null)
        {
            var list = new List<Dictionary<string, object>>();
            if (cards == null) return list;
            foreach (var card in cards)
                if (card != null) list.Add(CardView(card, hide, zone));
            return list;
        }

        /// <summary>Split a ClientField into separate monster / spell-trap rows so the
        /// UI and the model always know which zone a face-down card belongs to
        /// (flat concat lost that: a set trap looked identical to a set monster).</summary>
        public static List<Dictionary<string, object>> FieldMonsterZone(ClientField f, bool hide)
        {
            return Zone(f.MonsterZone, hide, "monster");
        }

        public static List<Dictionary<string, object>> FieldSpellZone(ClientField f, bool hide)
        {
            return Zone(f.SpellZone, hide, "spell");
        }

        private static List<string> Names(IEnumerable<ClientCard> cards)
        {
            var list = new List<string>();
            if (cards == null) return list;
            foreach (var card in cards)
                if (card != null) list.Add(card.Name);
            return list;
        }

        public Dictionary<string, object> GetState()
        {
            var behavior = Behavior ?? Client?.Behavior;
            var room = behavior?.BridgeRoom;
            var duel = behavior?.BridgeDuel;
            KiraDecision pending;
            string[] publicLogs;
            string[] chatLogs;
            lock (_sync)
            {
                pending = _pending;
                publicLogs = _publicLog.Skip(Math.Max(0, _publicLog.Count - 12)).ToArray();
                chatLogs = _chatLog.Skip(Math.Max(0, _chatLog.Count - 12)).ToArray();
            }
            string stage;
            if (Client == null) stage = "idle";
            else if (_duelActive) stage = "dueling";
            else if (_ended) stage = "ended";
            else if (room == null || room.Position < 0) stage = "joining";
            else if (PlayerNames().Count < 2) stage = "joining";
            else stage = "readying";
            var readyMap = new Dictionary<string, bool>();
            if (room != null)
            {
                for (int i = 0; i < room.Names.Length && i < room.IsReady.Length; i++)
                    if (!string.IsNullOrEmpty(room.Names[i]))
                        readyMap[room.Names[i]] = room.IsReady[i];
            }
            bool hasDuel = duel != null && (_duelActive || _ended || duel.Turn > 0);
            var state = new Dictionary<string, object>
            {
                ["ok"] = true,
                ["stage"] = stage,
                ["room"] = new Dictionary<string, object>
                {
                    ["name"] = RoomName,
                    ["server"] = Server,
                    ["players"] = PlayerNames(),
                    ["is_host"] = room?.IsHost ?? false,
                    ["ready"] = readyMap,
                    ["started"] = _duelActive,
                },
            };
            var game = new Dictionary<string, object>
            {
                ["is_duel_active"] = _duelActive,
                ["has_duel"] = hasDuel,
                ["winner"] = _winner,
                ["opponent"] = OpponentName(),
                ["legal_actions"] = pending?.Options ?? new List<Dictionary<string, object>>(),
                ["public_log"] = publicLogs,
                ["chat_log"] = chatLogs,
            };
            if (pending != null)
            {
                game["decision"] = new Dictionary<string, object>
                {
                    ["kind"] = pending.Kind,
                    ["hint"] = pending.Hint,
                    ["min"] = pending.Min,
                    ["max"] = pending.Max,
                    ["cancelable"] = pending.Cancelable,
                };
                if (pending.Multi)
                    game["multi_select"] = new Dictionary<string, object>
                    {
                        ["min"] = pending.Min, ["max"] = pending.Max,
                        ["sum"] = pending.Sum.HasValue ? pending.Sum.Value : 0,
                        ["sum_mode"] = pending.SumMode,
                        ["cancelable"] = pending.Cancelable,
                    };
                if (pending.Kind == "chain" || pending.Kind == "effect_yn" ||
                    pending.Kind == "yes_no" || pending.Kind == "battle_replay")
                    game["response_window"] = true;
            }
            if (hasDuel)
            {
                try
                {
                    var me = duel.Fields[0];
                    var op = duel.Fields[1];
                    game["my_lp"] = me.LifePoints;
                    game["op_lp"] = op.LifePoints;
                    game["turn"] = duel.Turn;
                    game["phase"] = PhaseName(duel.Phase);
                    game["is_my_turn"] = duel.Player == 0;
                    game["opponent_hand_count"] = op.Hand.Count;
                    game["hand"] = Zone(me.Hand, false, "hand");
                    game["field_my_monster"] = FieldMonsterZone(me, false);
                    game["field_my_spell"] = FieldSpellZone(me, false);
                    game["field_op_monster"] = FieldMonsterZone(op, true);
                    game["field_op_spell"] = FieldSpellZone(op, true);
                    // Backward-compatible flat lists (concat of both rows).
                    game["field_my"] = Zone(me.MonsterZone, false, "monster");
                    ((List<Dictionary<string, object>>)game["field_my"]).AddRange(FieldSpellZone(me, false));
                    game["field_op"] = Zone(op.MonsterZone, true, "monster");
                    ((List<Dictionary<string, object>>)game["field_op"]).AddRange(FieldSpellZone(op, true));
                    game["grave_my"] = Names(me.Graveyard);
                    game["grave_op"] = Names(op.Graveyard);
                    game["banished_my"] = Names(me.Banished);
                    game["banished_op"] = Names(op.Banished);
                    game["deck_count"] = me.Deck.Count;
                    game["op_deck_count"] = op.Deck.Count;
                    game["extra_deck"] = Names(me.ExtraDeck);
                }
                catch (Exception ex)
                {
                    Log("读取对局状态异常: " + ex.Message);
                }
            }
            state["game"] = game;
            return state;
        }

        public static Dictionary<string, object> Ok(Dictionary<string, object> payload)
        {
            payload["ok"] = true;
            return payload;
        }

        public static Dictionary<string, object> Err(string message)
        {
            return new Dictionary<string, object> { ["ok"] = false, ["error"] = message };
        }
    }
}
