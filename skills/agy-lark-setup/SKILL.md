---
name: agy-lark-setup
description: >-
  Set up, operate, or troubleshoot a two-way Feishu/Lark <-> Antigravity CLI (agy)
  control bridge and automatic Stop-hook task reporter. Activate when a user wants
  Antigravity to report finished tasks to Feishu/Lark automatically, reply from Feishu
  to send follow-up instructions across multiple local projects, or avoid repetitive
  approval prompts while controlling local coding tasks remotely.
---

# `agy-lark` — Antigravity × Feishu/Lark Two-Way Control Runbook

This skill guides an agent through installing, verifying, and troubleshooting a
zero-dependency Python bridge (`~/.agy-lark/`) plus global Antigravity `Stop` hook
(`~/.gemini/config/hooks.json`) using `lark-cli`.

## Architecture

1. **Outbound Smart Reporting (Terminal → Feishu)**: Antigravity global `Stop` hook (`~/.gemini/config/hooks.json` → `~/.agy-lark/stop_hook.py`, `timeout: 35`) refreshes the live Antigravity LS endpoint in `~/.agy-lark/state.db` (`0600` inside `0700` `~/.agy-lark/`), inspects `transcriptPath`, respects `quiet_hours` (`00:00–08:00` by default; bypassed for errors and Feishu-injected replies), and sends short replies as crisp text or long/table reports as a **2–3 line mobile TL;DR + styled A4 PDF** (`feishu_media.py`, using WeasyPrint or zero-dep headless Chrome with automatic text fallback on failure).
2. **Smart Auto-Approval (`PreToolUse` → Default `auto`, Dual-Channel on True Danger)**: Global `PreToolUse` hook (`~/.agy-lark/pre_tool_hook.py`, `timeout: 300`) also records live LS endpoints and structurally parses shell commands (stripping non-shell heredoc bodies, splitting top-level segments, allowing safe `rm -rf /tmp/<subdir>`, catching `ssh --`/`bash -xc`/`env -i`/shell-heredoc bypasses). In default `auto` mode, routine `BypassSandbox` commands and ordinary out-of-workspace writes are auto-allowed, while genuine destructive commands and sensitive file writes (`~/.ssh`, `~/.zshrc`, `~/.agy-lark`, `hooks.json`, `settings.json`) trigger simultaneous non-blocking macOS desktop dialog (`osascript` via `on run argv` for UTF-8 & injection safety) + Feishu Interactive Card 2.0 + local CLI (`agy-lark approve`).
3. **Instant Live Injection & Zero-ID Mobile Window Dashboard (Feishu → Local `agy`)**: Persistent background daemon (`~/.agy-lark/bridge.py`, managed by macOS `launchd` or Linux `systemd --user`) streams `im.message.receive_v1` and `card.action.trigger` events via `lark-cli event consume` (proxy stripped, `stdin=PIPE` kept open). Sending `在干嘛` / `看看窗口` / `/live` renders a Feishu Interactive Card 2.0 of open terminal windows (detected zero-lock via `presence/*.lock` `F_GETLK` + `ConversationService` + `transcript.jsonl`) with one-tap `📌 切到窗口 [N]` / `👀 看进度 [N]` buttons and `切1` / `#2 <cmd>` / `看2` shortcuts. Inbound prompts inject instantaneously into live sessions via `agentapi send-message`, falling back seamlessly to headless `agy [--resume <id>] -p` (with 45s progress heartbeat) for closed/new sessions.
4. **Integrated Unattended Watchdog (`skills/agy-watchdog`)**: Bundled `watchdog_probe.py`, `wake_session.py`, `init_mission.py`, and `feishu_media.py` reuse `agy-lark`'s persistent bridge with zero WebSocket conflict.
5. **Anti-Duplicate Guard**: `bridge.py` injects `AGY_LARK_BRIDGE=1` into headless `agy -p` subprocesses; both `stop_hook.py` and `pre_tool_hook.py` exit silently when `AGY_LARK_BRIDGE=1`.

## Step 1: Verify Live Prerequisites

Run these checks before installing:

```bash
which agy lark-cli python3
lark-cli auth status
lark-cli event consume im.message.receive_v1 --as bot --timeout 4s
```

Required state:
- `identities.bot.available == true` and `status == "ready"`.
- `identities.user.openId` (`ou_...`) is known (used for `allowed_open_ids` & `notify_open_id`).
- `event consume` prints `[event] ready event_key=im.message.receive_v1` and `[source] feishu-websocket: connected`.
  - If `lark-cli` is not configured yet, guide the user to run `lark-cli config init --new`, enable Bot capability, grant `im:message:send_as_bot` + `im:message.p2p_msg:readonly`, and subscribe `im.message.receive_v1` with Long Connection (WebSocket) in Feishu Open Platform.

## Step 2: Install via Repo Script

Clone or locate the `agy-lark` repository and run:

```bash
./install.sh
```

What `install.sh` does safely:
- Copies `src/{common.py,feishu_media.py,stop_hook.py,pre_tool_hook.py,bridge.py,watchdog_probe.py,wake_session.py,init_mission.py,agy-lark}` into `~/.agy-lark/` (`0700` dir, `0600` config/DB) and compiles them with `python3 -m py_compile`.
- Auto-detects `agy`, `lark-cli`, and the user's `open_id` to initialize `~/.agy-lark/config.json` (preserves existing `config.json` unless `--force-config` is passed).
- Safely merges the `"agy-lark-report"` `PreToolUse` + `Stop` hooks into `~/.gemini/config/hooks.json` without clobbering other hooks.
- Registers and starts the background service (`~/Library/LaunchAgents/com.agy-lark.bridge.plist` on macOS, `~/.config/systemd/user/agy-lark.service` on Linux).

## Step 3: Verify End-to-End

```bash
~/.agy-lark/agy-lark status
```

Confirm:
1. Daemon state is `running` (macOS `launchd` or Linux `systemd --user`).
2. `bridge.log` shows `[event] ready event_key=im.message.receive_v1` and `[source] feishu-websocket: connected`.
3. Send a test DM (`lark-cli im +messages-send --as bot --user-id <open_id> --text "test"`) or ask the user to message `/status` or `/projects` to the bot in Feishu.

## Critical Pitfalls (Already Handled in `src/`)

1. **`lark-cli event consume` exits immediately on stdin EOF**: In unbounded mode (no `--timeout` / `--max-events`), closing stdin triggers graceful exit (`reason: signal`). Always spawn with `stdin=subprocess.PIPE` and keep it open until shutdown.
2. **Do NOT `json.loads()` `.content` on `im.message.receive_v1`**: `lark-cli` pre-renders `.content` to human-readable text for `text`/`post`/etc. Only `interactive` cards carry raw JSON strings.
3. **Antigravity `Stop` hook uses a flat array**: In `hooks.json`, `"Stop"` is a flat list of handler objects (`[{"type": "command", "command": "..."}]`), NOT wrapped in `matcher`/`hooks`. Always emit `{}` on stdout and exit `0` so hook failures never block the agent.
4. **macOS `launchd` default `PATH` omits `/opt/homebrew/bin`**: Always set `PATH` explicitly in the LaunchAgent plist and in `common.build_env()`.
5. **macOS `/usr/bin/python3` is Python 3.9**: Keep `from __future__ import annotations`, avoid Python 3.12+ f-string backslashes, and stick to stdlib only.
6. **Never edit `~/.gemini/antigravity-cli/settings.json` programmatically**: If the user wants fewer approval prompts in interactive terminal sessions, instruct them to run `/config` or `/permissions` (choose `Auto`) or launch with `agy --mode auto` / `agy --dangerously-skip-permissions`.

## Feishu Control Quick Reference

- Zero-ID Window Dashboard: send `在干嘛` / `看看窗口` / `/live` for an interactive card of all open windows with one-tap Switch & Peek buttons; or use `切1` / `#2 <cmd>` / `看2` / `/wake <slot|id> <cmd>`.
- Smart approvals (default `auto`): routine commands auto-pass; true dangers & sensitive files race Mac desktop + Feishu card + `~/.agy-lark/agy-lark approve` (`y` / `ya` / `n`); `/approvals`, `/approve auto|dual|local|feishu|off`, `/allowlist [clear|rm <prefix>]`.
- Mobile reports & quiet hours: `/report smart|pdf|text` (default `smart`: concise TL;DR + A4 PDF for long/table reports), `/quiet 0-8|off`.
- Daily use: send text (live-injects into active/pinned window via `agentapi`, or resumes offline session), reply to any bot message (auto-resumes that exact project & session), or `@project <instruction>` (one-shot route).
- Projects & sessions: `/projects`, `/use <name|path>`, `/add <alias> <path>`, `/rm <alias>`, `/peek`, `/pin`, `/unpin`, `/new [prompt]`, `/sessions`, `/resume <slot|id>`, `/status`, `/cancel`, `/perm turbo|auto`, `/model <name>|default`, `/notify tasks|all|off`, `/help`.
