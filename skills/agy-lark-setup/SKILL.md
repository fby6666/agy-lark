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

1. **Outbound Completion (Terminal → Feishu)**: Antigravity global `Stop` hook (`~/.gemini/config/hooks.json` → `~/.agy-lark/stop_hook.py`) inspects `transcriptPath` when a turn finishes (`NO_TOOL_CALL` + `fullyIdle: true`, or `ERROR`), formats a concise Markdown report, sends it via `lark-cli im +messages-send --as bot`, and saves `message_id -> (conversation_id, project, cwd)` in `~/.agy-lark/state.db` (SQLite WAL).
2. **Dual-Channel Approval (`PreToolUse` → Mac Desktop Dialog + Feishu Card + Local CLI)**: Global `PreToolUse` hook (`~/.agy-lark/pre_tool_hook.py`, `timeout: 300`) intercepts `BypassSandbox` commands, out-of-workspace writes, and hard-dangerous commands. In default `dual` mode it simultaneously pops a non-blocking native macOS approval dialog (`osascript`, reading preview text strictly from env vars to avoid AppleScript injection) and sends a Feishu Interactive Card 2.0 (`✅ 允许本次` / `🔓 同类免问` / `❌ 拒绝`), racing both channels plus local CLI (`agy-lark approve`) until resolved—automatically dismissing the Mac dialog if Feishu/CLI wins, or syncing the Feishu card if Mac desktop wins—and emitting `{"decision": "allow"}` or `{"decision": "deny"}` (or delegating `{"decision": "ask"}` in `local` mode / on timeout).
3. **Inbound Control (Feishu → Local `agy`)**: A persistent background daemon (`~/.agy-lark/bridge.py`, managed by macOS `launchd` or Linux `systemd --user`) streams real-time `im.message.receive_v1` (plus optional `card.action.trigger`) events via `lark-cli event consume`, validates the sender against `allowed_open_ids`, handles approval clicks/replies, routes prompts by `@project` / `reply_to` thread / active project, and runs `agy [--resume <id>] -p <prompt> --output-format json`.
4. **Anti-Duplicate Guard**: `bridge.py` injects `AGY_LARK_BRIDGE=1` into spawned `agy -p` subprocesses; both `stop_hook.py` and `pre_tool_hook.py` exit silently when `AGY_LARK_BRIDGE=1`.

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
- Copies `src/{common.py,stop_hook.py,bridge.py,agy-lark}` into `~/.agy-lark/` and compiles them with `python3 -m py_compile`.
- Auto-detects `agy`, `lark-cli`, and the user's `open_id` to initialize `~/.agy-lark/config.json` (preserves existing `config.json` unless `--force-config` is passed).
- Safely merges the `"agy-lark-report"` `Stop` hook into `~/.gemini/config/hooks.json` without clobbering other hooks.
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

- Dual-channel approvals: approve/deny from Mac desktop dialog, local terminal (`~/.agy-lark/agy-lark approve [<id>] [y|ya|n]`), or Feishu card buttons / text reply `y` / `ya` / `n`; `/approvals`, `/approve dual|local|feishu|auto|off`, `/allowlist [clear|rm <prefix>]`.
- Daily use: send text (continues active project & session), reply to any bot message (auto-resumes that exact project & session), or `@project <instruction>` (one-shot route).
- Projects: `/projects`, `/use <name|path>`, `/add <alias> <path>`, `/rm <alias>`.
- Sessions: `/new [prompt]`, `/sessions`, `/resume <short_id>`, `/status`, `/cancel`.
- Preferences: `/perm turbo|auto`, `/model <name>|default`, `/notify tasks|all|off`, `/help`.
