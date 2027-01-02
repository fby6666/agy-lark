# agy-lark

**Antigravity CLI (`agy`) × 飞书 / Lark 双向操控与任务自动汇报工具**

- **零 ID 可视化窗口面板（手机一键选窗）**：发一句 **`在干嘛`** / **`看看窗口`** / `/live`，通过内核零锁探测 `presence/*.lock` + 实时日志自动列出电脑上开着的所有 Agent 窗口及各自正在做的事，**点飞书卡片按钮一键切窗/查进度**，或发 `切1` / `#2 指令` / `看2` 极简操控，全程不用记对话号。
- **毫秒级活跃窗口直控（`agentapi send-message`）**：`PreToolUse` / `Stop` Hook 自动登记活跃终端的本地 LS 端点；你在飞书发消息时**秒级实时注入活跃窗口**（不干等、不抢锁、可随时中途插话指挥），离线或新会话自动兜底无头 `agy [--resume] -p`（附 45s 进度心跳）。
- **手机端极简战报 + A4 PDF 自动排版**：短回复直接发精简纯文；长汇报或含 Markdown 表格自动提炼 **2–3 行大白话 TL;DR + Antigravity Preview 风格 A4 PDF**（零 Python 依赖，macOS/Linux 自动用 Chrome/Chromium 或 WeasyPrint 渲染，上传失败自动降级纯文），内置夜间免打扰（默认 `00:00–08:00`，你主动发消息或报错永远立即回）。
- **智能免打扰审批（默认 `auto`）**：结构化解析 shell 命令（剥离非 shell heredoc 正文、拆段校验 `git push -f`、放行 `rm -rf /tmp/<子目录>`），常规 `ssh` / `curl` / 测试 / 临时清理静默放行，**仅真正高危命令或敏感路径（`~/.ssh`、`~/.zshrc`、`~/.agy-lark`、`hooks.json` 等）才走 Mac 桌面 + 飞书双通道审批**。
- **内置无人值守 Watchdog 套件（`skills/agy-watchdog`）**：零 WebSocket 冲突复用 `agy-lark` 常驻桥，提供多会话状态/SSH GPU/僵死进程探针（`watchdog_probe.py`）、带安全互锁的跨会话唤醒（`wake_session.py`）和独立取证复核协议。

---

## 架构一览

```mermaid
flowchart LR
    subgraph Local["本机（macOS / Linux）"]
        A["终端 agy 会话（多窗口）"] -->|"PreToolUse / Stop Hook"| H["pre_tool_hook.py / stop_hook.py"]
        H -->|"登记 LS 端点 + 会话/审批状态"| DB[("SQLite WAL (0600)<br/>~/.agy-lark/state.db")]
        B["bridge.py<br/>(launchd / systemd 常驻)"] <-->|"读写状态 & 窗口面板"| DB
        B -->|"活跃窗优先: agentapi send-message"| A
        B -->|"离线窗兜底: agy [--resume] -p"| C["无头 agy 执行"]
        H & B -->|"长文/表格自动排版"| P["feishu_media.py<br/>(Chrome/WeasyPrint A4 PDF)"]
    end

    P -->|"TL;DR + A4 PDF / 短文"| L["飞书机器人私聊"]
    L -->|"im.message.receive_v1 + card.action.trigger"| B
```

> 关键防重设计：`bridge.py` 拉起无头 `agy -p` 时注入 `AGY_LARK_BRIDGE=1`，`stop_hook.py` 和 `pre_tool_hook.py` 检测到该环境变量自动跳过；而通过 `agentapi send-message` 实时注入活跃终端的消息，由该终端的 `stop_hook.py` 在完成后精准回推原飞书消息（绕过免打扰与 `/notify off`）。

---

## 前置条件

1. 已安装并登录 **Antigravity CLI**（`agy`）
2. 已安装 **Python 3.9+**
3. 已安装并配置 **`lark-cli`**（需开启机器人能力、长连接订阅 `im.message.receive_v1`、`im:message:send_as_bot` / `im:message.p2p_msg:readonly` 权限）：
   ```bash
   # macOS 安装 lark-cli
   brew install larksuite/tap/lark-cli
   # 或 npm i -g @larksuite/cli

   # 初始化并绑定个人飞书应用
   lark-cli config init --new

   # 验证机器人与实时事件连通
   lark-cli auth status
   lark-cli event consume im.message.receive_v1 --as bot --timeout 4s
   ```
   看到 `[source] feishu-websocket: connected` 即表示飞书通道就绪。

---

## 快速安装（两种方式任选）

### 方式 1：一键脚本安装（推荐）

```bash
git clone https://github.com/fby6666/agy-lark.git
cd agy-lark
./install.sh
```

`install.sh` 会自动完成：
- 自动检测 `agy`、`lark-cli` 路径及你的飞书 `open_id`
- 安装核心脚本与 Watchdog 工具链到 `~/.agy-lark/`（锁 `0700`/`0600` 权限）并生成 `~/.agy-lark/config.json`（已存在时不会覆盖）
- **无损合并** `PreToolUse` + `Stop` Hook 到 `~/.gemini/config/hooks.json`（保留你已有的其他 Hook）
- 注册并启动后台常驻服务（macOS `LaunchAgent` / Linux `systemd --user`），**无需一直开着终端窗口**

### 方式 2：作为 Agent Skill 交给你的 AI 自动配置或启动过夜盯盘

本仓库内置两个标准 Agent Skill：
- **[skills/agy-lark-setup/SKILL.md](skills/agy-lark-setup/SKILL.md)**：自动安装、排查与运维飞书双向操控桥
- **[skills/agy-watchdog/SKILL.md](skills/agy-watchdog/SKILL.md)**：多会话无人值守 Watchdog（定时巡检、SSH GPU/僵死进程探针、独立取证复核、安全互锁唤醒、A4 PDF 战报，零 WebSocket 冲突复用 `agy-lark`）

将 `skills/*` 复制或软链到 `~/.gemini/config/skills/`，即可直接对 Agent 说：
- 「按 `agy-lark-setup` skill 帮我配好飞书双向操控」
- 「按 `agy-watchdog` skill 帮我盯这几个实验窗口过夜」

---

## 飞书操控指令速查

在飞书里直接私聊你的机器人即可：

### 日常对话与零 ID 选窗口
| 操作方式 | 效果 |
|---|---|
| **`在干嘛` / `看看窗口` / `/live`** | 弹出**可视化窗口面板卡片**，列出电脑上正开着的所有窗口、状态灯与正在做的事，**点按钮一键切换或看进度** |
| **`切1`**（或刚看面板 15 分钟内回 **`1`**） | 切到并固定 1 号窗口，之后直接发消息就是跟它聊（审批指令不含数字，引用 Agent 提问回 `1` 也不会被截胡） |
| **`#2 你的指令`** | 不切换主窗，直接给 2 号窗口毫秒级发指令 |
| **`看2`**（或 `?2`） | 1 秒只读查看 2 号窗口最近动作与最新回复 |
| **直接发消息** | 优先通过 `agentapi` 秒级注入当前活跃窗口；离线窗口自动走 `agy --resume` |
| **回复机器人任意消息** | 自动精准续接**该条消息对应的项目与会话**（多项目并行不串线） |
| **`@项目名 你的指令`** | 单次指定项目执行，不切换默认项目（例：`@my-repo 跑一下 pytest`） |

### 审批控制（Mac 桌面弹窗 × 飞书卡片 × 本地 CLI 双通道）
| 操作 / 指令 | 说明 |
|---|---|
| Mac 桌面弹窗 / 飞书卡片按钮 / 回复 `y` / `ya` / `n` | 默认 `auto` 模式下常规沙盒外命令静默放行，仅高危命令/敏感路径走双通道审批；任意一端先处理即生效，另一端自动同步（多条待审可写 `y A2`） |
| `~/.agy-lark/agy-lark approve [<id>] [y\|ya\|n]` | 本地任意终端列出待审批列表，或直接批准/同类免问/拒绝（例：`agy-lark approve A1 y` / `agy-lark approve n`） |
| `~/.agy-lark/agy-lark mode [auto\|dual\|local\|feishu\|off]` | 本地终端查看或切换审批模式 |
| `/approvals` | 在飞书查看当前待审批命令列表 |
| `/approve [auto\|dual\|local\|feishu\|off]` | 切换审批策略：`auto`=常规沙盒外自动放行、高危/敏感路径双通道（默认），`dual`=全部沙盒外双通道，`local`=仅交回本地原生确认，`feishu`=仅飞书，`off`=关闭 |
| `/allowlist [clear\|rm <前缀>]` | 查看或清理「同类免问」白名单 |

> 💡 **启用卡片按钮一键点击**：文字回复 `y`/`ya`/`n` 开箱即用；如果想直接点卡片上的「✅ 允许本次 / 🔓 同类免问 / ❌ 拒绝」按钮，只需在飞书开放平台应用里开启一次 **`card.action.trigger`** 回调订阅（运行 `lark-cli event consume card.action.trigger --as bot --timeout 3s` 会直接打印一键开启链接）。

### 多项目切换
| 指令 | 说明 |
|---|---|
| `/projects`（或 `/p`） | 列出已保存别名 + 自动发现的 Git 仓库（`👉` 标记当前项目） |
| `/use <项目名或路径>`（或 `/cd ...`） | 切换当前默认项目（支持别名或任意路径如 `~/Documents/foo`） |
| `/add <别名> <路径>` | 保存常用项目别名到 `~/.agy-lark/config.json` |
| `/rm <别名>` | 删除项目别名 |

### 会话与执行控制
| 指令 | 说明 |
|---|---|
| **`在干嘛` / `看看窗口` / `/live`** | **零 ID 可视化窗口面板卡片**：自动检测电脑上所有开着的窗口 + 各自正在做什么，**点按钮一键切换或看进度** |
| **`切1`（或 `1`） / `#1 指令` / `看1`** | 手机极简数字快捷操控：切到 1 号窗 / 直接给 1 号窗下指令 / 秒查 1 号窗进度（全程无需记对话号） |
| `/wake <编号或短ID> <指令>` | 通过 `agentapi send-message` 即时向指定活跃窗口插话/唤醒 |
| `/report [smart\|pdf\|text]` | 切换汇报样式（默认 `smart`：短文直发，长汇报/表格自动发手机 TL;DR + A4 PDF） |
| `/quiet [0-8\|off]` | 设置或关闭夜间免打扰时段（默认 0–8 点；你主动发消息或报错永远绕过） |
| `/peek [短ID]`（或 `/peak`） | **1 秒只读查进度**，直接读取窗口本地 `transcript.jsonl`，不走 `agy --resume`、不卡锁 |
| `/pin [短ID]` / `/unpin` | 固定（或取消固定）默认主干活窗口，防止多窗口结束汇报时焦点漂移 |
| `/new [指令]` | 在当前项目新开干净会话（可直接附带首条指令） |
| `/sessions`（或 `/s`） | 查看最近 10 个会话（短 ID、项目名、摘要，`📌` 为固定主窗） |
| `/resume <短ID>` | 切换到指定历史会话 |
| `/status` | 查看当前项目、会话、固定窗口、权限模式、模型与运行中任务 |
| `/cancel [短ID\|all]` | 中止指定或全部正在执行的任务 |
| `/perm [turbo\|auto]` | 切换飞书远程执行权限模式（`turbo` 全免确认 / `auto` 智能自动） |
| `/model [default\|模型名]` | 指定或恢复 `agy` 默认模型 |
| `/notify [tasks\|all\|off]` | 控制终端 `Stop` Hook 汇报频率（默认 `tasks`：有工具调用或耗时 ≥15s 或出错才推） |
| `/help` | 查看完整指令说明 |

---

## 顺手减少本地终端的审批弹窗

飞书远程执行和 `Stop` Hook 自动汇报均无需手动点审批。本地终端交互使用 `agy` 时：
- 会话内运行 `/config` 或 `/permissions` → 切换到 **`Auto`** 模式
- 或启动时加参数：`agy --mode auto`（彻底免确认：`agy --dangerously-skip-permissions`）

---

## 运维与卸载

```bash
# 查看守护进程状态、当前项目与最近日志
~/.agy-lark/agy-lark status

# 查看实时活跃 Antigravity 会话（终端探针）
~/.agy-lark/agy-lark live

# 实时追踪日志
~/.agy-lark/agy-lark logs

# 本地审批待处理命令 / 切换审批模式
~/.agy-lark/agy-lark approve
~/.agy-lark/agy-lark approve A1 y
~/.agy-lark/agy-lark mode auto

# 重启 / 停止 / 启动
~/.agy-lark/agy-lark restart
~/.agy-lark/agy-lark stop
~/.agy-lark/agy-lark start

# 卸载服务与 Hook（保留 ~/.agy-lark 下配置与历史记录）
./uninstall.sh
```

---

## 本地测试与共建

```bash
python3 -m unittest discover -s tests -v
```

欢迎提 Issue / PR 一起共建！潜在扩展方向：
- 支持更多 Agent CLI 后端（Claude Code / Codex CLI）作为可插拔 runner
- 飞书内直接上传图片/文件作为任务上下文传给本地 Agent

## License

[MIT](LICENSE)
