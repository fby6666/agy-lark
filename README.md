# agy-lark

**Antigravity CLI (`agy`) × 飞书 / Lark 双向操控与任务自动汇报工具**

- **终端干完自动汇报**：全局 Antigravity `Stop` Hook，任意项目任务结束（或异常中断）自动提炼结论发飞书。
- **桌面 × 飞书双通道同步审批**：全局 `PreToolUse` Hook，遇到沙盒外命令/工作区外写入/高危命令时**同时弹出原生 macOS 桌面审批框 + 推送飞书交互卡片**（并支持任意本地终端 `agy-lark approve`），**任一端先点即立即放行/拒绝，另一端自动收起或同步状态**，绝不劫持本地控制权。
- **手机/电脑飞书随时下指令**：常驻 WebSocket 桥接守护进程，关掉终端窗口也能在飞书里远程操控本机 `agy`。
- **多项目自由切换 & 精准续聊**：自动扫描本地 Git 仓库，支持 `/projects`、`/use`、`@项目名`、**回复机器人某条消息自动续接原项目原会话**。
- **免反复点审批**：远程执行默认免审批（支持 `/perm turbo|auto` 随时切换），仅放行你本人的飞书 `open_id` 白名单。
- **零第三方依赖**：纯 Python 3.9+ 标准库 + 官方 `lark-cli`，附带可复用 **Agent Skill**（`skills/agy-lark-setup/SKILL.md`）。

---

## 架构一览

```mermaid
flowchart LR
    subgraph Local["本机（macOS / Linux）"]
        A["终端 agy 会话（任意项目）"] -->|"Stop Hook (~/.gemini/config/hooks.json)"| H["stop_hook.py"]
        H -->|"写入会话映射"| DB[("SQLite WAL<br/>~/.agy-lark/state.db")]
        B["bridge.py<br/>(launchd / systemd 常驻)"] <-->|"读写会话/项目状态"| DB
        B -->|"agy [--resume] -p ... --output-format json"| C["无头 agy 执行"]
    end

    H -->|"lark-cli im +messages-send --as bot"| L["飞书机器人私聊"]
    L -->|"lark-cli event consume im.message.receive_v1"| B
    B -->|"lark-cli im +messages-reply --as bot"| L
```

> 关键防重设计：`bridge.py` 拉起 `agy -p` 时注入 `AGY_LARK_BRIDGE=1`，`stop_hook.py` 检测到该环境变量自动跳过，避免飞书发起的任务重复推送两条汇报。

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
- 安装核心脚本到 `~/.agy-lark/` 并生成 `~/.agy-lark/config.json`（已存在时不会覆盖）
- **无损合并** `Stop` Hook 到 `~/.gemini/config/hooks.json`（保留你已有的其他 Hook）
- 注册并启动后台常驻服务（macOS `LaunchAgent` / Linux `systemd --user`），**无需一直开着终端窗口**

### 方式 2：作为 Agent Skill 交给你的 AI 自动配置

本仓库内置标准 Agent Skill：[skills/agy-lark-setup/SKILL.md](skills/agy-lark-setup/SKILL.md)。

将 `skills/agy-lark-setup` 复制或软链到你的全局/项目 Skills 目录（如 `~/.gemini/config/skills/` 或 `.agents/skills/`），然后直接对你的 Agent 说：

> 「按 `agy-lark-setup` skill 帮我配好飞书双向操控与任务完成汇报」

---

## 飞书操控指令速查

在飞书里直接私聊你的机器人即可：

### 日常对话与路由
| 操作方式 | 效果 |
|---|---|
| **直接发消息** | 在当前默认项目继续当前会话 |
| **回复机器人任意消息** | 自动精准续接**该条消息对应的项目与会话**（多项目并行不串线） |
| **`@项目名 你的指令`** | 单次指定项目执行，不切换默认项目（例：`@my-repo 跑一下 pytest`） |

### 审批控制（Mac 桌面弹窗 × 飞书卡片 × 本地 CLI 双通道）
| 操作 / 指令 | 说明 |
|---|---|
| Mac 桌面弹窗 / 飞书卡片按钮 / 回复 `y` / `ya` / `n` | `dual`（默认）模式下桌面与飞书同时生效，任意一端先处理即放行/拒绝，另一端自动取消弹窗或更新卡片（多条待审时可写 `y A2`） |
| `~/.agy-lark/agy-lark approve [<id>] [y\|ya\|n]` | 本地任意终端列出待审批列表，或直接批准/同类免问/拒绝（例：`agy-lark approve A1 y` / `agy-lark approve n`） |
| `~/.agy-lark/agy-lark mode [dual\|local\|feishu\|auto\|off]` | 本地终端查看或切换审批模式 |
| `/approvals` | 在飞书查看当前待审批命令列表 |
| `/approve [dual\|local\|feishu\|auto\|off]` | 切换审批策略：`dual`=桌面+飞书双通道（默认），`local`=仅交回 Antigravity 本地原生确认，`feishu`=仅飞书，`auto`=常规沙盒外自动放行（高危仍走双通道），`off`=关闭 |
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

# 实时追踪日志
~/.agy-lark/agy-lark logs

# 本地审批待处理命令 / 切换审批模式
~/.agy-lark/agy-lark approve
~/.agy-lark/agy-lark approve A1 y
~/.agy-lark/agy-lark mode dual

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
- 飞书交互卡片（Interactive Card）按钮直接切项目 / 一键中止 / 切换权限模式
- 支持更多 Agent CLI 后端（Claude Code / Codex CLI）作为可插拔 runner
- 长任务进度心跳推送与附件/截图回传

## License

[MIT](LICENSE)
