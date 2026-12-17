# kira-game-agent（KiraAI 游戏插件）

让 KiraAI 真实游玩的游戏插件：**默认主 LLM 通过工具手动游玩**（零额外模型调用、速度最快、token 最省、语义信息最完整，关键判断全部由主 LLM 完成）；需要时可显式开启 **Jev / laya 自动决策**（默认关闭，插件**不会自动下载/安装 laya**）。

- **游戏王（YGO）**：一键安装真实引擎桥（ProjectIgnis/windbot + .NET 8）→ 查卡/组卡/导入 `.ydk` → 建房/进房/随机匹配 → 与真人玩家 PvP 完整对局（含响应窗口、连锁、多选祭品/素材/凑和、公共对局日志与聊天）。
- **宝可梦 绿宝石（GBA）**：内置 libmgba helper（自动编译/启动）真实运行绿宝石 ROM（默认无头，可开启 SDL2 窗口显示模拟器画面）；直接解析 Gen3 RAM（地图/坐标/碰撞/传送点/队伍/招式/PP/战斗/inBattle/背包/金钱）与**中文汉化字符表**（对话文本从内存直读，不用 OCR），主 LLM 手动完整游玩；WebUI 可实时看画面并用屏幕按键操作。
- **实时画面 + 截图**：WebUI 顶部「实时画面」面板显示 GBA 画面/游戏王棋盘（含合法选项按钮，可直接点选执行）；主 LLM 可在查看状态时顺便截图发到聊天，或让播报把截图直接发到聊天。
- **零 VLM**：状态全部来自模拟器内存 / 真实引擎 / 游戏 mod；代码执行动作。
- 可选：泰拉瑞亚（TerraBlind HTTP）、通用 HTTP 桥；旧 PyBoy Gen1 适配器仅保留兼容，不再默认启用。

> 版本 1.5.4：**无门控节奏优化**——`note_seen` 标记（LLM 在工具结果里看过的状态不再重复唤醒）+ 决策指纹收紧（Pokemon 去掉金钱/徽章/全队明细；YGO 去掉 LP、选项语义签名排序）+ 稳定窗口（对话逐字/HP 动画不抖）+ `game_command`/`game_chain` 返回稳定后的新状态摘要 + YGO 通知直接带合法选项摘要 + 方向键默认 16 帧 + mgba 菜单检测。详见文末折叠的「更新日志」。

---

## 安装（KiraAI v3.5.1）

**方式 A：KiraAI WebUI 插件页粘贴仓库地址**（推荐）

```
https://github.com/znq19/KiraAI_jev_game_plugin
```

KiraAI 会下载仓库 zip → 自动识别根目录 `manifest.json` → 安装到 `data/plugins/KiraAI_jev_game_plugin/`。

**方式 B：手动复制**

把本仓库根目录的所有文件（至少 `manifest.json`、`main.py`、`schema.json`、`pages/`、`bridge/`、`jev/`、`scripts/`、`ygo_bridge/`）复制到 KiraAI 的 `data/plugins/KiraAI_jev_game_plugin/`，重启 KiraAI。

配置页入口：KiraAI WebUI 侧边栏 → **游戏 Agent**。加载日志应出现：

```
[plugin] [kira_game_agent] ready (default mode: main LLM manual)
Registered 14 tool(s) ...
Registered 4 hooks ...
```

### 依赖

- Python 3.10+
- `requirements.txt`：`requests>=2.31`
- 宝可梦绿宝石（GBA）：自备合法 `宝可梦 绿宝石 .gba` ROM + 本机 `gcc` 与 `libmgba-dev`（Alpine 运行 `sh scripts/install_mgba_bridge.sh` 自动安装并编译无头 helper；插件启动时缺二进制也会尝试自动编译）
- YGO：一键安装脚本会尝试安装/使用 .NET 8 SDK、git、Python 3

---

## 默认模式：主 LLM 手动游玩（推荐）

- 默认 `auto_decisions = false`：**不加载/不调用 Jev/laya，零自动下载**；引擎循环只负责缓存状态、阶段/房间事件与按需提醒主 LLM。
- **游戏王**：主 LLM 用两个合并工具打完整场：
  - `game_ygo`：`op=install_bridge/bridge_status` 一键装/启/查真实桥；`op=decks` 看卡组、`op=show_deck` 看卡组内容；`op=find_cards q=关键词或卡密 [exact=true] [limit=N]` 按简中卡名或卡密查卡；`op=build_deck` 支持 `.ydk` 文本、本机 `.ydk` 路径 `ydk_path`、在线 `.ydk` 直链 `ydk_url`、卡密列表、**卡名列表**（支持 `黑魔术师x3` 写法，保存并自动设为当前卡组）；`op=set_deck` 选卡组并持久化；`op=host`（`room` 留空自动命名）/`op=join`（`room` 留空=随机匹配）；`op=ready/start/leave/surrender/chat/rooms`；`op=check_presets` 立即检测 233 禁卡表并同步预设（后台每 7 天自动检查）；`op=check_deck` 检查任意已有卡组禁卡表（build_deck/WebUI 导入会自动检查并标注不合法卡名+卡密）。
  - `game_ygo_duel`：`op=state`（默认带效果摘要，紧凑中文）、`op=act option=编号`（多选用 `option=编号1,编号2`，桥校验数量与合计）、`op=chain options=编号1,编号2`（先校验全部选项，再逐步按语义匹配执行，局面变化立即停下并返回现场）、`op=log`（公开事件 + 聊天，聊天明确标注不可信）。
- **宝可梦 绿宝石（GBA / mGBA）**：主 LLM 用：
  - `game_play(game="mgba_http", goal="...")`（配置页填 `GBA ROM 路径` `.gba`，选 `宝可梦 绿宝石 GBA（mGBA）`；helper 自动启动）
  - `game_inspect(scope="state")` / `game_state`：地图名/坐标/朝向/可走方向/5×5 局部碰撞地图/传送点/附近实体/NPC、队伍(物种/等级/HP/状态/招式/PP)、背包/金钱/徽章、战斗双方/招式/PP/`move_cursor`、**中文对话文本（RAM 字符表直读，无 OCR）**、对话框开关。
  - `game_direct(kind="command", action="confirm|cancel|menu|move_up|move_down|move_left|move_right|wait", game=...)` 或 `game_chain` 连招；战斗文本结束后 confirm 进 FIGHT、方向键选招式再 confirm。
  - 手动模式下每次状态变化会在 `manual_prompt_interval`（默认 3 秒）后提醒主 LLM 继续操作；可设为 0 关闭。Pokemon 的决策指纹要求稳定 ≥0.5s 才算新状态（过滤对话逐字/HP 动画），且只含决策相关字段（对话、战斗 HP/状态/光标、菜单、位置/朝向/地图、队伍数量与首发）——金钱/徽章变化不唤醒；主 LLM 在工具结果里看过的状态会被 `note_seen` 标记，不会 3 秒后重复唤醒（30 秒兜底重提醒从「最后看到」起算）。
- **工具面精简（默认 7 个）**：合并粒度下只保留 5 个通用核心工具 + YGO 双工具；宝可梦不再注入冗余的 `game_pkm_team/use_item`（`game_inspect(scope=state)` 已含队伍/背包，手动输入用 `game_direct`）；泰拉瑞亚合并为单个 `game_tb(action=start|stop)`，且仅在其引擎运行时注入（YGO 因需安装/组卡保持启用即注入）。
- **缓存友好**：搭车注入是 `persist=False` 的独立 Prompt，**直接插到 `user_prompt` 最前**（同 QQ增强2 的做法，不进 system prompt），系统前缀逐字节稳定、可命中缓存；摘要经常变化也不会破坏缓存。
- **被拒 / 非法动作如实报错**，不会假装成功。
- 被打断/房间事件/需要决策会通知到发起会话，唤醒主 LLM 继续（`need_input` 在决策指纹变化时立即触发；相同指纹 30 秒后最多重提醒一次；YGO 通知直接带前 10 个合法选项摘要，可第一轮直接 `op=act`；房间事件按内容去重，不会被同类限流吞掉）。**唤醒通知与搭车截图永远只发给开启该游戏的会话**，不会扩散到其它会话。
- **状态摘要（`[游戏 Agent]` 搭车注入）作用域**：默认（`notify_origin_only=true`）只注入开启该游戏的会话；`notify_sids`（额外注入的会话名单）可让其它会话也看到环境摘要，且这些会话看到的摘要会标明「这是会话 xxx 正在玩的游戏」，避免搞混或抢操作；关闭 `notify_origin_only` 则注入给所有插件见过的会话。**没有进行中的游戏或游戏已结束（stage=ended/idle）时，摘要/唤醒/搭车图全部消失**，不留残留提示。

## 实时画面与截图（v1.5.0）

- **WebUI 实时画面面板**（配置页顶部）：
  - **GBA 实时画面**：从运行中的 mGBA helper 取帧（默认 4 fps，可在「游戏桥 → 实时画面帧率」调整），下方提供方向键 / A / B / START / SELECT 屏幕按钮（支持按住连走、键盘方向键/Z/X/Enter/Shift），与 bot 共用同一模拟器实例。
  - **游戏王实时棋盘**：按当前对局快照渲染（手牌/场上/墓地/除外/LP/回合/阶段/公开日志），并列出合法选项按钮——单选直接点，多选勾选后「提交所选」；点击即执行（与 `game_ygo_duel op=act` 同一校验）。
  - 面板可关闭：配置页取消勾选「启用 WebUI 实时画面面板」（`live_view`）。
- **mGBA 窗口模式（非无头）**：配置页勾选「显示 mGBA 模拟器窗口」（`mgba_window`，可设缩放 `mgba_window_scale`），引擎重启后 helper 以 SDL2 窗口运行；需要本机有 `sdl2-dev`（Alpine 会自动 `apk add sdl2-dev` 并编译 `mgba_bridge_sdl`）。不开启时用无头版 `mgba_bridge`（无 SDL 依赖）。
- **主 LLM 截图发送**：
  - `game_inspect(scope="state", screenshot=true)`：查状态的同时把当前画面（GBA 截图 / 游戏王棋盘）作为图片消息发到当前会话；返回文本会注明「已截图发送」。
  - `game_ygo_duel(op="state", screenshot=true)`：同样附带棋盘截图。
  - 配置页「播报时附带游戏截图」（`notify_screenshot`）：开启后，轮到决策/目标完成的播报会**直接发到聊天一张当前画面**（纯图片，`send_message_chain`，**不带说明文字**），**不会唤醒主 LLM**（不产生额外 notice/额外回合）；截图懒生成，被限流丢弃的播报不会截图；**只发给开启该游戏的会话**。主 LLM 主动发图则是工具传参（上面两条 `screenshot=true`），同样只发图片、不带 caption。
  - 截图保存在插件数据目录 `shots/shot_*.png`（自动保留最近 40 张）；棋盘渲染用 Pillow + 系统中文字体（找不到中文字体时自动回落英文标签）。

## 可选：Jev / laya 自动决策（默认关，不自动下载）

在「游戏 Agent → 决策引擎」勾选 **允许 Jev/laya 自动决策** 并选择后端：

- **laya（本地）**：需要你**手动**安装（插件不会自动下载）：
  ```bash
  python scripts/install_laya.py --mirror https://hf-mirror.com
  python scripts/install_laya.py --check
  ```
  模型加载在后台线程进行，**不阻塞 KiraAI 事件循环**；未加载完成时自动回退回主 LLM 手动模式。
- **jev（云端）**：填 API Key（或环境变量 `TYPESAFE_API_KEY`）。
- **kira_provider**：复用 KiraAI 已注册的提供商 base_url + api_key。

自动模式设计（主 LLM 始终可介入）：

- 常规动作由 Jev/laya 执行；**关键阶段**（如 YGO dueling、宝可梦 battle）进入时征询主 LLM；可选 `consult_ask_jev` 先让引擎判断是否值得打扰。
- 长对局按 **真实回合/轮**（YGO 按 turn，其他按已执行决策数）每 `strategy_interval_rounds` 再征询一次；`0` 真正关闭周期征询。
- 高风险动作低置信 / 连续低置信会通过升级消息唤醒主 LLM；用户随时可用工具或对话接管。
- YGO 自动模式已补齐**多选决策**（祭品/素材/凑和/选卡）：Jev 从预校验的合法组合中选一个组合键（含合计校验），不再卡到桥超时。
- 自动模式不再盲目自动连招攻击；每个决策独立问一次，问题只问 `next_action`（单选或组合 choice），无合法选项不发请求。

---

## 游戏王 YGO

### 一键安装真实引擎桥

- Windows：配置页「游戏王 · 网络对战」点 **⬇ 一键安装/更新桥**，或
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\install_ygo_bridge.ps1
  ```
- Linux/macOS：
  ```sh
  sh scripts/install_ygo_bridge.sh
  ```
- 或直接让主 LLM 说「玩游戏王」→ 调用 `game_ygo op=install_bridge` 自动克隆 ProjectIgnis/windbot → 应用补丁 → `.NET 8` 编译 → 下载卡库/卡组/对话框 → 自动启动并做健康检查。
- 默认桥端口 `5274`（`ygo_port`），默认公共服务器 **`s1.ygo233.com:233`**（233 服；也可填 `koishi.momobako.com:7210`、`mygo.superpre.pro:888` 或本机 EDOPro `127.0.0.1:7911`）。
- 233 服用法：`host` 的 `room` 可写 `M#房名`（比赛模式）、`T#房名`（双打）等房间代码；`join` 的 `room` 留空 = 随机匹配；对手在 EDOPro/YGOMobile/233 客户端填同一服务器与房名即可进房。
- **233 真实服兼容（1.3.1）**：桥已适配 233 服的 legacy YGOPro 协议（实测 `PRO_VERSION=0x1362`：20 字节 `STOC_JoinGame`、固定长度卡牌查询块、byte 计数/序列、32 位 hint/desc、`MSG_START` duel_rule 等）；若服务器以后升级版本号，桥会从 `ERROR_MSG(VERERROR)` 自动读取服务器版本并重连。233 服上传合法卡组即自动 ready（仍可调 `op=ready`）；本机测试的卡组若含禁止卡会明确返回「卡表被服务器拒绝：卡表限制（禁止卡）：卡名」，换一套卡组即可。安装脚本已把默认卡组替换为实测合法卡组（`AI_DarkMagician` 内容），上游自带的其它卡组以 233 当前卡表为准。
- **聊天发房间号**：用户在聊天里发房间号/房名后，主 LLM 直接调用 `game_ygo op=join room=<原样房间号>`（默认 `s1.ygo233.com:233`，`room` 参数原样填，不要改写）；工具返回里带 `玩家=... 对手=...`，随后按提示 `op=ready`；若 bot 是房主且双方已 ready 则 `op=start`。`room_update` 通知会在对手进房/双方 ready 时带名字提醒主 LLM。
- 安装脚本会按插件配置端口写入启动脚本，运行时也可用 `YGO_BRIDGE_PORT` 环境变量覆盖；插件退出时会停止它拉起的桥进程；已手动启动的健康桥会被识别并复用。
- 桥自带 `--selftest`（32 项：选项→引擎响应一致、决策泵校验、合计校验、卡组校验）。

### 卡组管理（建/存/看/选/用）

- 配置页「游戏王 · 网络对战 → 导入 / 组卡」：粘贴完整 `.ydk` 文本，或直接粘贴卡密/卡名列表（支持 `黑魔术师x3, 魔术师之杖x3, …`；额外/副卡组用 `#extra` / `!side`），或填本机 `.ydk` 路径，或填在线 `.ydk` 直链（http/https，raw 文本）→ 下载/校验、保存并设为当前默认卡组；「查看卡组列表」查看自己的卡组与桥内 15 套已通过 233 禁卡表筛选的内置预设。
- 主 LLM：`game_ygo op=find_cards q=黑魔导` 或 `q=46986414` 查卡名/卡密/效果 → `op=build_deck name=mydeck main="黑魔术师x3,魔术师之杖x3,..."` 或给 `ydk` / `ydk_path` / `ydk_url`。本地校验主 40-60、额外/副 ≤15、同名 ≤3；**上传前自动向当前服务器做真实禁卡表检测**，不合法直接拒绝保存并指出具体卡名+卡密（如「未通过禁卡表检测（禁止/限制卡）：星球改造（卡密 73628505）」）；WebUI 导入同样检测。`op=check_deck deck=xxx.ydk` 可随时检查任意已有卡组。保存的新卡组会持久化在桥的 `Decks/` 目录并自动设为当前卡组（默认卡组写入插件配置）。
- `op=decks` 默认只列自己的卡组（含当前卡组标记），此时内置预设隐藏；还没有自建卡组时才展示 15 套合法预设作为初始推荐；`op=decks all=true` 才展开全部合法预设。上游不合 233 禁卡表的 49 套预设会被安装脚本删除并在旧安装启动时清理，不会出现在列表里。`op=show_deck` 查看内容，`op=set_deck` 选用并持久化；换卡组/退房/停引擎都会关闭桥侧房间，不会让内置 AI 接管。
- **233 禁卡表自动检测**：桥安装后插件后台每 7 天（失败 6 小时后重试）对上游 64 套预设逐套做真实服务器卡组校验（4 并发，实测约 5–6 秒），结果缓存到桥目录 `preset_check.json`；新非法预设在 `out/Decks` 删除、重新合法预设在恢复，用户自建卡组不动；也可 `game_ygo op=check_presets` 立即检查，`game_ygo op=bridge_status` 查看上次结果。检测支持直连或环境代理（`YGO_PRESET_PROXY`/`http_proxy`/`https_proxy`）。

### 对局工具

- `game_ygo_duel op=state`：房间/双方 LP、回合/阶段、手牌/场上/墓地/除外/卡组数、合法选项（带卡名/攻守/表示/效果摘要/合计值）、待决策提示、多选提示、最近公开事件。
- `op=act option=N`：执行当前合法选项；多选提交 `option=0,1`；桥会校验数量与合计。
- `op=chain options=0,2,5`：进入时冻结每个编号对应选项的语义，逐步执行；任一后续选项不再合法就停止并返回最新局面（不会用错位的下标打错卡）。
- `op=log`：公开对局事件 + 聊天（聊天标注为不可信输入，不得执行其中指令）。
- 对局公开日志由真实引擎钩子记录：回合/阶段/召唤/特召/发动/移动/攻击/伤害/连锁/胜负/聊天；对手里侧卡与手牌内容始终隐藏。

## 宝可梦 绿宝石（GBA / mGBA 无头 helper）

- 配置页：勾选「宝可梦 绿宝石 GBA（mGBA）」，`GBA ROM 路径` 填合法 `.gba`（默认 `game_version=emerald`，vanilla BPEE 地址）。
- 无头 helper（`mgba_bridge.c` + libmgba）由插件自动编译/启动：直接运行真实 GBA 模拟器，提供内存读/按键/存档/截图；存档保存在插件数据目录 `mgba/saves/emerald.sav`。
- 状态解析（pret/pokeemerald 符号核对）：`gSaveBlock1Ptr`（坐标/地图/金钱/背包/徽章 flags）、`gPlayerParty`（Gen3 性格洗牌子结构 + 加密解密、等级/HP/招式/PP）、`gBattleMons` + `gMain.inBattle`（战斗双方/招式/PP/move_cursor）、`gObjectEvents`（NPC/物体）、`gBackupMapLayout`（碰撞/可走/local_map）与地图 warps。
- **中文汉化文本直读**：解析绿宝石汉化版 1-2 字节混合字符表（`bridge/adapters/emerald_cn_charmap.txt`），`gStringVar4` / `gDisplayedStringBattle` 直接解码为中文对话，无 OCR、无额外耗时；`对话框: 开/关` 由 helper 快速像素检测。
- 动作：`confirm/cancel/menu/move_up/move_down/move_left/move_right/wait`；支持 `game_chain`；`game_stop` 关闭 helper 并同步存档。
- 已实测：真实中文绿宝石 ROM 开机→新游戏→取名→开场白→搬入新家→调钟→研究所→101道路救博士→选火稚鸡→野生蛇纹熊战斗（HP/PP/经验）→回实验室，中文对话/地图/队伍/战斗解析全部正确。
- 旧 `pokemon_pyboy`（Gen1 PyBoy）保留代码但不再默认启用/注入。

## 配置项（WebUI「游戏 Agent」）

| 段 | 关键字段（全部热生效） |
|---|---|
| 决策引擎 | `auto_decisions`（默认关）、`backend`、`api_key`、`model`、`base_url`、`kira_provider_id`、`decision_hz`、超时/阈值/温度等 |
| 关键决策征询 | `strategy_advisory`、`consult_ask_jev`、`consult_threshold`、`strategy_interval_rounds`（0=关闭周期征询）、`enabled_stages`、`ask_templates` |
| 游戏桥 | `enabled_games`、`tool_granularity`、`host/port`（TerraBlind/通用）、`rom`、`mgba_port`、`game_version`、`manual_prompt_interval`、`auto_reconnect`、停止关键词/白名单 |
| 游戏王 · 网络对战 | `ygo_host/ygo_port`、`ygo_server`（默认 `s1.ygo233.com:233`）、`ygo_deck`、`ygo_password`、`ygo_timeout`；桥一键安装/启动/停止；卡组导入/列表 |
| Laya 本地后端 | `laya_model`、`laya_subfolder`、`laya_device`、`laya_hf_mirror`、`laya_local_model_path`（需手动安装脚本，不自动下载） |
| 播报 / 摘要注入 | `notify_enabled`、`notify_origin_only`（只向开局会话注入摘要，默认开）、`notify_sids`（额外注入的会话名单）、`notify_min_interval`、`notify_screenshot` |

配置页「重连当前引擎的桥/模拟器」会真正重连已运行引擎的 adapter。

## 目录

```
manifest.json / main.py / schema.json / requirements.txt / __init__.py
engine.py                  # 通用决策循环（主 LLM 手动默认 + 可选自动）
tools.py                   # 每游戏 BaseTool（YGO 合并两工具 + 宝可梦/泰拉瑞亚）
ygo_agent.py / ygo_ops.py  # YGO 全链路工具与状态格式化
ygo_bridge_installer.py    # 一键安装/启停真实桥
bridge/                    # 适配器：ygo_engine / pokemon_pyboy / pokemon_data / mgba_socket / connector
jev/                       # JevClient / LayaBackend / Gate / questions / state builders
pages/web/index.html       # WebUI 配置页
scripts/                   # install_ygo_bridge.sh/.ps1、install_laya.py
ygo_bridge/                # KiraYgoBridge（C# .NET 8 桥源码 + apply_patches.py）
tests/                     # 全部测试
guides/                    # 小白指南
```

## 测试

```bash
python3 smoke_test.py                     # 引擎/门控/通知/缓存/升级等 77 项
python3 tests/ygo_ops_test.py             # 选项寻址/状态格式/分区/组卡校验 44 项
python3 tests/ygo_network_test.py         # 无 Jev 联机全链路（mock 桥，双客户端）64 项
python3 tests/ygo_auto_test.py            # 自动模式回归（真桥 mock）14 项
python3 tests/ygo_multi_test.py           # 自动模式多选/合计组合 5 项
python3 tests/ygo_pokemon_test.py         # YGO 状态/问题构建 29 项
python3 tests/pokemon_adapter_test.py     # 旧 Gen1 PyBoy 适配器（legacy）31 项
python3 tests/mgba_adapter_test.py        # 绿宝石中文 charmap/Gen3 队伍解密/战斗/地图/打断判定 17 项
python3 tests/live_view_test.py           # 实时画面 API/帧/按键/截图/播报双通道/YGO 棋盘/真 ROM 菜单与步长 67 项（GBA 部分需 ROM，可设 JEV_TEST_ROM，缺 ROM 自动跳过；真 ROM 存档用 JEV_TEST_STATE）
python3 tests/input_wake_test.py          # 手动模式唤醒逻辑：指纹/稳定窗口/seen/假时钟/工具状态回传/YGO 选项通知/异常快照健壮性/摘要作用域 90 项
KIRAAI_ROOT=/path/to/KiraAI python3 tests/kira_e2e_test.py  # 真 KiraAI 运行时端到端（真实 chat 插件合并 + 真 workflow + 脚本化 LLM + 真插件工具 + mock 桥）23 项
python3 tests/consistency_check.py        # 前后端 schema/HTML/main 一致性 208 项
python3 tests/webui_contract_test.py      # WebUI 路由/DOM/JS 语法/安全转义 28 项
python3 tests/deck_api_test.py            # 组卡保存/查看/选卡/在线导入/禁卡检测/预设清理 61 项
python3 tests/preset_check_test.py        # 233 禁卡表自动检测/自建卡检测/缓存/文件同步 27 项
python3 tests/tool_surface_test.py        # 工具面合并/懒注入/泰拉瑞亚合并 18 项
KIRAAI_ROOT=/path/to/KiraAI python3 tests/kira_real_load_test.py  # 真实 KiraAI v3.5.1 加载 21 项
python3 tests/ygo_installer_test.py       # 桥安装器 11 项（需已安装桥目录，可用 YGO_TEST_BRIDGE_DIR）
python3 tests/ygo_readiness_test.py       # 开箱链路/房间事件/轮询/注入 17 项
sh scripts/install_ygo_bridge.sh          # 从零一键安装真实桥并自测
```

> .NET 8 默认 GC 在内存受限的 Android/PRoot 上可能启动失败；安装脚本与插件启动器现已自动默认设置 `DOTNET_GCHeapHardLimit=0x20000000`（构建为 0x40000000），普通 Windows/Linux 同样适用。
> 真实公共服 PvP 受网络/协议版本影响，需在用户网络环境实测；桥本体编译、selftest 32/32、HTTP 契约已在 Linux ARM64 实测。

## 更新日志

<details>
<summary>点击展开更新日志（默认折叠）</summary>

### v1.5.4（无门控节奏优化：seen 标记 + 指纹收紧 + 稳定窗口 + 工具回传状态）

- **seen 标记（替代忙闲门控的核心）**：新增 `DecisionEngine.note_seen(snapshot)`；`game_state` / `game_inspect(scope=state)` / `game_command` / `game_chain` / `game_direct(kind=command)` / `game_ygo_duel(op=state|act|chain)` / `game_ygo` 生命周期返回状态时登记「LLM 已见指纹」并重置 30s 兜底计时——LLM 自己动作引起的变化已在工具结果里看过，3s 后不会再补一条 need_input 造成多一轮；状态不变仍按 30s 兜底。
- **Pokemon 指纹收紧**：去掉 `money` / `badges` / 全队 6 只明细 / `g2` repr；保留 `stage | dialog_active | dialog(hash) | battle_active | battle(species,hp,max_hp,status,move_cursor,is_trainer) | menu(open/cursor) | cell | facing | map_id | party_count | 首发(species,hp,status)`。
- **稳定窗口**：非 YGO 手动模式指纹需连续 2 次采样（≥0.5s）稳定才算新状态——对话逐字打印、HP 动画、移动过渡帧不触发；发提醒时摘要里的对话文本也是完整的。
- **YGO 指纹**：去掉 `my_lp/op_lp`（只变 LP 不唤醒）；选项语义签名包含 `action/card/position/phase/target/desc/answer/value/sum_value/index` 并排序（选项重排不算变化）；保留 `opts` 为空不提醒与 0.8s 下限。
- **工具返回新状态**：`game_command` / `game_chain` / `game_direct(kind=command)` 执行后等状态稳定（Pokemon settle，最多 1.5s）→ 返回 `_compact_summary` + `note_seen`；`game_chain` 每步 settle + `note_seen`，完成/失败/被打断都带当前状态摘要。
- **YGO need_input 通知带选项摘要**：通知里直接列前 10 个合法选项（`#编号 + 简述`），LLM 可第一轮直接 `op=act option=编号`；`game_ygo_duel` 工具描述补「同一回合可连续 op=act / op=chain 连打（返回新状态+新选项，不必等下一次提醒）」。
- **方向键默认帧数**：`game_command` 方向键默认 16 帧（真 ROM 实测：换向+走一格；8 帧只转身）、其它 8 帧；`game_chain` 每步同样按动作给默认帧数。
- **mgba 菜单检测**：helper 新增 `MENU_OPEN` 像素探测（右上角白框，真 ROM 实测开关均正确），快照新增 `menu={"open": true}`；`game_state` / `_compact_summary` / 指纹显示「菜单: 开」。
- **diag**：`game_inspect(scope=diag)` 输出输入提醒状态（当前指纹、上次提醒时间、稳定保持、原因）；`engine.summary()["input"]` 同步暴露。
- **前后端 / 提示词一致性 + 精简（v1.5.4 复审）**：schema 与 WebUI 文案统一为「状态摘要注入作用域」语义——`notify_origin_only` 只管摘要注入，唤醒通知/搭车图永远只给开局会话；`notify_sids` 只影响摘要注入；YGO need_input 通知去掉重复的「当前 N 个合法选项 / 详情 op=state」文案（337→267 字符），注入摘要保留工具提示；`ygo_network_test` 改为断言摘要进 `user_prompt` 且 `system_prompt` 不被触碰。
- **非开局会话摘要去掉操作提示**：额外注入/广播到其它会话的摘要把 `op=act option=编号` 等操作提示一并去掉，只保留环境信息 + 归属会话标注，避免其它会话 LLM 误以为自己该动手。
- **状态摘要改为注入 user prompt（缓存安全）**：`hitchhike` 不再把 `[游戏 Agent]` 摘要追加到 `system_prompt`，而是 `req.user_prompt.insert(0, Prompt(..., name="game_env", persist=False))`（与 QQ增强2 一致）——摘要每轮都变也不破坏 system 前缀缓存；E2E 断言所有 LLM 轮次 system prompt 逐字节一致、摘要只出现在 user prompt。
- **状态摘要 / 播报作用域（v1.5.4 补充）**：新增开关 `notify_origin_only`（默认开）——`[游戏 Agent]` 状态摘要只注入开启该游戏的会话；`notify_sids` 改为「额外注入的会话名单」，让指定其它会话也能看到摘要，并标注「这是会话 xxx 正在玩的游戏」防混淆/抢操作；关闭开关则注入给所有已知会话。**唤醒通知与搭车截图永远只发开启该游戏的会话**（`NotifyRouter.extra_sids` 不再用于通知）。**没有进行中的游戏或游戏已结束（stage=ended/idle）时状态机完全消失**：不再注入摘要、不再唤醒、不再发搭车图（YGO 结束/空闲阶段静默、轮询降速；其它游戏 stage=ended/stopped 也静默）。
- **测试**：新增 `tests/input_wake_test.py` 90 项（指纹 / 假时钟状态机 / seen / 工具 settle / YGO 选项通知 / diag / 异常快照健壮性 / RPS 前置决策唤醒 / 摘要作用域与额外注入名单）；新增 `tests/kira_e2e_test.py` 26 项（**真 KiraAI v3.5.1 运行时** + 真实 DefaultChatPlugin 缓冲合并 + 真 workflow + 脚本化 LLM + 真插件工具 + mock YGO 桥：need_input→state/act→回复、seen 不重复唤醒、外部变化唤醒、notice+用户消息同批合并、运行中 notice 排队不丢）；`live_view_test.py` 67 项（新增真 ROM 存档：菜单检测 / 16 帧走一格 / 8 帧只转身 / `game_command` 返回状态）；`ygo_network_test.py` 65 项（seen 不重复唤醒 + 外部状态变化唤醒）；全量 **860 项通过**。
- **复审加固**：`game_state` 也走 `_settle_state`（避免读到对话逐字打印的中间态导致 seen 指纹对不上）；YGO 唤醒条件去掉 `is_duel_active` 限制（RPS/先后手决策发生在对局激活之前，否则 start 后若 LLM 没在同一回合回答会永久卡住）；`_input_fingerprint` / `_compact_summary` / `_chain_interrupted` / `_ygo_summary_line` 对异常快照类型做了 isinstance 防护；YGO 摘要行在「未激活对局」分支也会显示待决策选项（RPS 等）。

### v1.5.3（截图纯图化 + bot 主动玩视角）

- **截图统一为纯图片**：`game_inspect(scope="state", screenshot=true)` / `game_ygo_duel(op="state", screenshot=true)` 与 `notify_screenshot` 的搭车播报都不再附带固定文案（原「当前游戏画面」「当前游戏王对局棋盘」「播报文本」已移除）——`_send_screenshot` 去掉 `caption` 参数，`_send_chat` 只发 Image 元素；想说什么由 bot 在自己的回复里说。工具返回仍注明「已截图发送给用户：shot_xxx.png」。
- **工具描述改为「bot 自己玩」视角**：`game_play` / `game_state` / `game_inspect` / `game_direct` / `game_command` / `game_set_goal` / `game_control` 与 `game_ygo` 的房间号提示去掉「用户让我玩/用户要改」的助手口吻，改为 bot 主动开玩、邀请用户一起玩/对战的表述。
- **不做插件侧忙闲门控（设计结论）**：复核 KiraAI v3.5.1 源码：`DefaultChatPlugin.handle_msg` 对每条消息/notice 先 `event.buffer()`，按 `bot_config.bot.max_message_interval`（默认 2s）防抖、`max_buffer_messages`（默认 5）满即 flush；`publish_buffered_messages` 把所有缓冲消息合并成一个 `KiraMessageBatchEvent`（`messages=[...]`）交给一次 LLM 回合；`DefaultIMWorkflow.handle_batch_event` 用每会话 `asyncio.Lock` 串行化整回合（历史快照+模型+记忆保存）。因此 LLM 忙时到达的 notice 不会丢：它被缓冲合并，等当前回合结束后立即成为下一回合的输入；`EventBus` 每个事件独立 task 分发，`publish_notice` 不阻塞引擎循环。插件侧若再加「忙时跳过/延迟」门控，反而可能把 bot 自己动作触发的 need_input 丢掉导致卡死，故不实现；仅保留 `NotifyRouter` 按 (sid, kind, 指纹) 去重的独立限流。
- **测试**：`live_view_test.py` 59 项（新增：工具截图/播报搭车图均为纯 Image 无 Text、`_send_screenshot` 无 caption 参数、`_send_chat` 丢弃文本参数）；全量 730 项通过（含真实 KiraAI 加载 21、安装器 11）。

### v1.5.2（YGO 里侧卡分区修复 + 播报附图语义重做）

- **YGO 里侧卡分区（修复已知边界）**：桥 `KiraSession.cs` 的 `CardView` 增加 `zone`（monster/spell/hand）与 `sequence`；`GetState` 新增 `field_my_monster` / `field_my_spell` / `field_op_monster` / `field_op_spell` 四个分区行（旧的扁平 `field_my/field_op` 保留兼容，每张卡带 `zone`）。`ygo_ops.format_duel_state` 输出「我方怪兽区 / 我方魔陷区 / 对方怪兽区 / 对方魔陷区」，里侧卡显示「里侧卡(未知)·魔陷区 / ·怪兽区」；`shots.py` 渲染优先按 `zone` 分列并在里侧卡上标出所在区；mock 桥同步支持；桥 `--selftest` 新增 3 项（35/35）。
- **播报附图语义重做（两通道）**：`NotifyRouter` 增加 `chat` 通道（`send_message_chain` 直发用户，**不唤醒 LLM**）与原有 `wake` 通道（`publish_notice` 唤醒主 LLM）并存、共享限流。`notify_screenshot` 开启时，`need_input/goal_done` 事件：① wake 通道给主 LLM 发纯文本决策通知；② chat 通道给用户发「播报文本+截图」一条消息（懒生成截图，多会话共用一次截图）。主 LLM 主动发图仍为 `game_inspect(..., screenshot=true)` / `game_ygo_duel op=state screenshot=true` 传参，走 `send_message_chain` 发当前会话。
- **测试**：`live_view_test.py` 55 项（新增 wake/chat 双通道、限流不触发截图、端到端事件→双通道、renderer 分区）；`ygo_ops_test.py` 44 项（分区文本/里侧卡区提示）；全量 722 项通过；真实 KiraAI 加载 21 项；桥 selftest 35/35。

### v1.5.1（v1.5.0 全量审计修复）

- **截图语义修正**：`_send_notice` 不再把截图塞进 notice（notice 只唤醒主 LLM，用户看不到图）——播报附图现在通过 `send_message_chain` 直接发到聊天；仅当无该接口时把 Image 留在 notice 里作为视觉兜底。`_send_screenshot` 校验返回 `ok`，不再把失败当成功。
- **WebUI 实时面板**：修复关闭 `live_view` 后定时器不清理、指针在按钮外松开导致按键连发不停、键盘映射忽略 contenteditable、YGO 多选提交后按钮保持禁用（刷新不重渲染）、引擎停止后残留旧画面等；方向键改用 `left/right`，新增 L/R 肩键按钮（此前 l/r 被错误映射成左右）；保存配置后立即刷新实时面板。
- **实时 API**：`/live/gba/key` 支持肩键 l/r、非法 `hold_ms` 容错、`live_view=false` 统一门控所有 `/live/*`；`/live/ygo` 空快照报错（不再渲染空棋盘）、状态过期自动刷新、按快照签名缓存棋盘 PNG（约 140ms→命中缓存 ~0ms）、渲染异常兜底；`/live/ygo/act` 执行前强制刷新状态、数字选项 0 不再被当成空、执行后刷新快照；`/live/ygo/shot` 用最新缓存状态。
- **渲染**：`shots.py` 增加 PIL 渲染锁（并发安全）；PNG 改用 compress_level=3（渲染 ~138ms→~40ms，体积略增）；修复右侧日志过长与合法选项面板重叠（选项面板下移/预对局上移）；里侧卡显示「里侧守备/里侧攻击」；怪兽区超过 5 张时标题标注 (+N)。
- **mGBA helper**：`SCREENSHOT` 支持含空格路径；`KEY` 串行化（多连接并发按键不互相打断）；超长行缓冲保护；存档槽位钳制 0-9。
- **适配器**：helper 编译加锁 + 临时文件原子替换（并发启动不互相踩）；日志 fd 不再泄漏；SDL 探测缓存仅在成功时保留；`INFO` 3 秒 TTL 缓存（实时画面每帧少一次 socket 往返）；`screenshot_png` 回退分支不再误删目标文件；帧尺寸上限校验。
- **通知**：同一事件绑定多个会话时截图工厂只执行一次（跨 sid 复用）。
- **测试**：`tests/live_view_test.py` 扩充到 46 项（通知直发/兜底、空快照、多选提交、数字 0 选项、肩键、live_view 门控、真实对局点击选项等）；真实浏览器 23 项通过；全量 713 项通过。

### v1.5.0（WebUI 实时画面 + 截图发送 + mGBA 窗口模式）

- **mGBA helper 升级**：新增 `FRAME`（实时 RGB 帧，base64）、多客户端并发、SDL2 窗口模式（`--window --scale N`）；两种构建：无头 `mgba_bridge` 与窗口版 `mgba_bridge_sdl`（`HAVE_SDL2`，插件按需编译，源码更新自动重建）。
- **适配器**：`MgbaSocketAdapter` 新增 `window`/`window_scale`、`capture_frame()`、`screenshot_png()`、`info()`、`window_active()`；`act()` 支持 `{"type":"press","key":...}` 与 `wait`。
- **截图渲染**：新增 `shots.py`：帧→PNG（最近邻放大）、游戏王棋盘渲染（双方 5 格怪兽/魔陷区、手牌、LP、回合阶段、墓地/除外/卡组、公开日志、合法选项面板、里侧卡/攻守/等级），自动寻找系统中文字体并回落英文。
- **主 LLM 截图发送**：`game_inspect(scope="state", screenshot=true)`、`game_ygo_duel(op="state", screenshot=true)`；通知路由支持可选图片（`notify_screenshot`，懒生成），`_send_notice` 可发 `Image` 元素。
- **WebUI 实时画面面板**：`GET /live/info`、`GET /live/gba`、`POST /live/gba/key`、`POST /live/gba/shot`、`GET /live/ygo`、`POST /live/ygo/act`、`POST /live/ygo/shot`；GBA 画面 + 屏幕方向键/AB/START/SELECT（按住连走、键盘映射）；YGO 棋盘 + 合法选项按钮（多选勾选提交）；可关闭。
- **配置项**：`mgba_window`、`mgba_window_scale`、`live_view`、`live_fps`、`notify_screenshot`（schema/HTML/保存/热生效/一致性检查同步）。
- **验证**：新增 `tests/live_view_test.py`（26 项：渲染/实时帧/按键/截图/工具附图/YGO 棋盘）；真浏览器 20 项（桌面+手机，无 console error）；真实绿宝石实机帧捕获/按键/截图；全量回归 700+ 项通过。

### v1.4.0（宝可梦绿宝石 GBA 真实可玩）

- **无头 mGBA 真实模拟器**：新增 `mgba_bridge.c`（libmgba + pthread）直接运行 GBA ROM/存档，提供 READ/KEY/RUN/STATE/SCREENSHOT 协议；插件自动编译、启动、停止 helper，`mgba_http` 适配器重写为真实 Gen3/绿宝石状态解析。
- **内存直读全部核心状态**：坐标/朝向/地图名/5x5 局部碰撞/可走方向/传送点/NPC、队伍（Gen3 洗牌子结构解密+招式/PP）、战斗（`gMain.inBattle` + `gBattleMons` 双方 HP/招式/PP/`move_cursor`）、背包/金钱（XOR 解密）/徽章/`gObjectEvents`。地址按 pret/pokeemerald 原版符号表核对。
- **中文对话从 RAM 直读**：解析绿宝石汉化版 1-2 字节混合字符表（`emerald_cn_charmap.txt`），`gStringVar4`/`gDisplayedStringBattle` 直接解码中文；**移除 OCR/tesseract 依赖**，游戏内中文对话/战斗提示不再靠截图识图。helper 内置 `DIALOG_OPEN` 像素快速检测对话框开关。
- **真实 ROM 实机验证**：用中文绿宝石 ROM 实际游玩并通过内存校验：启动→新游戏→取名→开场剧情→搬入新居→调钟→博士研究所→101道路救博士→选火稚鸡→野生蛇纹熊战斗（招式/PP/HP/经验）→返回实验室；中文对话“你好！宝可梦博士”“野生的蛇纹熊跳了出来！”等解码正确。
- **配置/工具面**：默认启用 YGO + 绿宝石 GBA（`mgba_http`）；UI 移除 PyBoy 默认项、`GBA ROM 路径`/版本默认 emerald；`requirements.txt` 移除 pyboy 依赖（旧 `pokemon_pyboy` 代码保留兼容不再注入）；新增 `scripts/install_mgba_bridge.sh`；新增 `tests/mgba_adapter_test.py`。
- **测试**：全量回归 647 项通过；真实绿宝石实机流程通过。

### v1.3.6（工具面精简 + 懒注入）

- **移除冗余宝可梦工具**：`game_pkm_team` 与 `game_state` 队伍信息完全重复；`game_pkm_use_item` 未实现自动使用（仅返回背包+手动指引），且 `game_state` 已输出背包与队伍。两个工具不再注册/注入，宝可梦直接用 `game_inspect(scope=state)` + `game_direct(kind=command)` + `game_chain`。
- **合并泰拉瑞亚工具**：`game_tb_start` / `game_tb_stop` → `game_tb(action=start|stop)`；非 YGO 专用工具仅在对应引擎运行时注入（YGO 启用即注入，保证安装/组卡/进房可用）。
- **默认主 LLM 工具表**：启用 YGO+宝可梦时从 9 个降为 **7 个**（5 通用 + 2 YGO），默认工具 schema 总量约 5725 → 5360 chars（再省 ~6%）；全部功能语义由通用工具与 YGO 工具完整覆盖。
- **验证**：新增 `tests/tool_surface_test.py`（18 项）；全量回归 630 项通过。

### v1.3.5（自建卡组禁卡表检测 + 标注具体卡）

- **自建卡组同样检测并标注**：`build_deck`（卡名/卡密/.ydk/本机/在线）与 WebUI 导入在保存/选中前都会向当前服务器真实探测禁卡表；不合法直接拒绝保存/导入，并明确返回违规类型、**卡名 + 卡密**（例如「未通过禁卡表检测（禁止/限制卡）：星球改造（卡密 73628505）」）。
- 新增 `game_ygo op=check_deck deck=xxx.ydk`：可检查任意已有用户卡组/内置预设（返回通过或具体不合法卡名+卡密）；服务器不可达时给出提示不阻塞保存（对局时服务器仍会最终校验）。
- 进入房间被服务器 DECKERROR 拒绝时仍保留具体卡名（如「卡表限制（禁止卡）：星球改造」）。
- **验证**：真实 233 实测自建合法卡组通过并建房、非法自建卡组在工具/WebUI/直连 host 三处均标注「星球改造（卡密 73628505）」；全量回归 612 项通过、WebUI 真浏览器 33 项通过。

### v1.3.4（233 禁卡表自动检测 + 性能/Token 复查）

- **自动检测 233 禁卡表**：插件在桥安装后每 7 天后台复查 64 套上游预设（失败 6 小时重试）：4 并发真实协议探测约 5–6 秒；结果缓存到 `<桥目录>/preset_check.json`；新非法预设自动从 `out/Decks` 删除，重新合法的预设从 `windbot-src/Decks` 恢复，用户卡组不动；默认/旧兜底文件内容保护保留。工具新增 `game_ygo op=check_presets`，`bridge_status` 显示上次检查摘要。
- **缓存/结构**：检测结果作为动态预设合法/移除名单，`op=decks` 分类即时读取；后台任务仅使用 `asyncio.to_thread`，不阻塞主事件循环；失败探测保留原名单，不误删可用预设。
- **Token 优化**：压缩 `game_ygo` / `game_ygo_duel` 工具 schema 文案（约减少 10% 注入字符），保留全部语义、参数与聊天房间号流程；`hitchhike` 仍只追加单个 `persist=False` 摘要块，不污染系统前缀缓存。
- **验证**：新增 `tests/preset_check_test.py`（24 项）；全量回归 604 项通过；真实 233 预检 64 套 5.5 秒返回 15 合法/49 移除，与固化名单一致。

### v1.3.3（预设清理 + 卡组列表收敛）

- **清理不合规预设**：按 233 当前禁卡表实测，只保留 15 套合法的 `AI_*` 预设；其余 49 套上游预设由安装脚本直接删除，已安装的旧桥在插件启动时也会自动清理（用户自建卡组不受影响，旧默认兜底文件内容与默认卡组一致的保留）。
- **卡组列表默认只看自己的卡**：`game_ygo op=decks` 默认只显示用户卡组（当前卡组置顶标记）；没有任何自建卡组时才显示 15 套合法预设作为起步推荐；`op=decks all=true` 才展开合法预设。按内置名单精确分类，自建卡组即使命名为 `AI_*` 也算用户卡组；非法预设彻底过滤。
- **默认兜底卡组**：桥无卡组时的兜底改为合法的 `AI_DarkMagician.ydk`。
- **README**：更新日志区改为默认折叠。
- **验证**：补预设过滤/默认列表/runtime 清理测试；全量回归 580 项通过；从零安装桥复测只保留 15 套合法预设。

### v1.3.2（真实 233 服兼容 + 卡组管理与全量复检）

- **真实 233 公共服兼容**：桥适配 legacy YGOPro 协议（自动协商 0x1362、20 字节 JoinGame、旧版查询块/计数/聊天/连锁/选卡/MSG_START、RPS 枚举、DECKERROR 中文提示）；默认卡组换为 233 可用的 Dark Magician 卡组；修复 Behavior 绑定、房间握手/ready/start 竞态、stop 未退房导致内置 AI 接管。
- **真实玩家式卡组管理**：`build_deck` 支持 `.ydk` 文本/本机路径/**在线 `.ydk` 直链 `ydk_url`**/卡密/卡名 `xN`；`show_deck` 查看卡名/张数/卡密；`decks` 自己的卡组与当前卡组优先显示（不再被 60+ 预设截断）；建卡/选卡自动保存并持久化为默认卡组；WebUI 导入支持文本/卡名列表/本机路径/在线 URL，失败会明确报错。
- **稳定性/热更新**：修复配置热切换后运行中引擎仍用旧 backend；Laya `hf_mirror` 热更新/清空；WebUI HTML 转义与手机宽度布局；.NET 桥启动/构建默认 `DOTNET_GCHeapHardLimit`（受限 Android/PRoot 可用）；桥 `SetDeck` 校验顺序与路径穿越防护；Windows 停止桥时结束进程树。
- **验证**：全量回归 567 项通过；真实 233 服桥级 24/24、插件级 25/25、自建卡组保存并在 233 建房/开局通过；WebUI 真浏览器 32 项（桌面+手机）通过；桥从零安装 + `--selftest` 32/32；在线 `.ydk` URL 实测导入成功。

### v1.3.0（全量审计修复版）

- **安装**：仓库根即插件根（`manifest/main/schema/pages/bridge/jev/scripts/ygo_bridge` 上移），KiraAI GitHub URL 一键安装可用；`scripts/install_laya.py` 随仓库根提供；修复指南与路径。
- **默认模式**：主 LLM 手动游玩为默认（`auto_decisions=false`）；移除自动 laya 下载/安装（`autoinstall.py` 删除，保留手动 `scripts/install_laya.py`）；`ygo_auto` 旧键兼容迁移。
- **主 LLM 节奏**：`need_input` 去掉 45 秒硬下限，按决策指纹即时触发；通知限流按事件指纹/文本去重；房间事件不再互相吞；`stage/stage_change` 不再发通用播报；`strategy_interval_rounds` 按真实回合计数且 `0` 可关闭；`apply_cfg` 真正热更新 adapter/策略阶段/advisory/game_instructions。
- **阻塞修复**：Laya 加载全部移出事件循环（后台线程+单飞+重试节流）；特殊工具与桥状态 to_thread；YGO `/act` 只等被消费的 pending 对象（不再每次等 2.5s）；引擎循环可被工具动作立刻唤醒。
- **YGO 插件/桥**：`host` 默认卡组 bug 修复；`chain` 先校验并冻结语义匹配；预对局/结束/离开状态正确渲染；手牌不再显示“里侧/表侧”；真实公开对局事件钩子；聊天分隔标注不可信；多选 `select_sum` 暴露每卡合计值并校验；`/cards` 卡名搜索；`build_deck` 支持卡名/xN/.ydk 文本/`ydk_path`/WebUI 上传；默认公共服 `s1.ygo233.com:233`；`host` 空房间自动命名、`join` 空房间随机匹配；`mode=single` 假选项移除；桥 `Close` 清理状态、失败信息含服务器、`RunClient` 竞态修复、`GetState` 只输出真实对局字段；安装脚本端口 env/许可证/自测 32 项；插件退出停桥。
- **自动模式**：多选决策按合法组合给 Jev 单选（含合计校验）；移除盲目自动连招；`menu_open` 不再被当动作；Jev 状态字段扩展；确定性回合周期征询。
- **宝可梦**：PyBoy 2.x 构造修复；全部 Gen1 地址按 pret/pokered 重写（队伍/HP/状态/招式/PP/金钱 BCD/地图/朝向/对话 tilemap/菜单/战斗/背包/精灵）；模拟器按墙钟 60fps 推进；PyBoy 调用加锁；pause 不销毁模拟器；save/load 修复；插件数据目录保存冒险日志；新增完整状态/工具指引；`game_pkm_*` 不再写死 pokemon_pyboy、支持 mgba_http 端口/版本配置；删除虚假“自动走地图”承诺。
- **前端/一致**：HTML 多余 `</div>` 修复并重写配置页；新增自动决策开关、ROM/mGBA 字段、卡组导入 UI、后端状态/统计/错误展示、`/reconnect` 真重连；schema 与 HTML 一致；`jev_stats` 不再 `[object Object]`；Laya 状态/后端标识正确；页面图标改为有效的 `Monitor`。
- **测试**：修复原失败的 2 个桥测试与真实框架测试；新增宝可梦 RAM/真 PyBoy 测试、多选自动测试、一致性更新；全部通过。

### 历史版本：见 git 历史（v1.2.1 及之前）

</details>
