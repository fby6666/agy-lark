#!/usr/bin/env python3
"""Persistent Feishu/Lark <-> Antigravity CLI two-way control & remote approval bridge daemon."""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

logger = common.setup_logger("bridge", "bridge.log")

HELP_TEXT = """**Antigravity 飞书操控指令**

**日常对话**
• 直接发消息：在当前项目继续当前会话
• 回复机器人任意消息：自动续接该消息对应的项目与会话
• `@项目名 你的指令`：单次指定项目执行（例：`@my-project 看下 git status`）

**双通道审批（Mac 桌面弹窗 + 飞书卡片）**
• 收到审批卡片后：直接点按钮，或回复 `y`（允许本次）/ `ya`（同类免问）/ `n`（拒绝）；也可直接在 Mac 桌面弹窗或终端 `agy-lark approve` 处理
• 多条待审批时可指定编号：`y A2` / `ya A2` / `n A2`
• `/approvals`：查看当前待审批列表
• `/approve [dual|local|feishu|auto|off]`：切换审批策略（`dual`=Mac 桌面+飞书双通道，`local`=仅本地原生确认，`feishu`=仅飞书，`auto`=常规自动放行，`off`=关闭）
• `/allowlist [clear|rm <前缀>]`：查看或清理「同类免问」白名单

**多项目切换**
• `/projects`（或 `/p`）：查看全部可用项目
• `/use <项目名或路径>`（或 `/cd ...`）：切换默认项目（支持别名或任意路径如 `~/Documents/foo`）
• `/add <别名> <路径>`：保存常用项目别名
• `/rm <别名>`：删除项目别名

**会话与任务控制**
• `/peek [短ID]`（或 `/peak`）：**1 秒只读查进度**，直接读窗口日志不卡锁、不等模型
• `/pin [短ID]` / `/unpin`：固定（或取消固定）默认主干活窗口，防止多窗口漂移
• `/new [指令]`：在当前项目新开一个干净会话
• `/sessions`（或 `/s`）：查看最近会话列表
• `/resume <短ID>`：切换到指定历史会话
• `/status`：查看当前项目、会话、固定窗口、审批/权限模式与运行状态
• `/cancel [短ID|all]`：中止指定或全部运行中的任务

**执行偏好**
• `/perm [turbo|auto]`：切换飞书远程执行的免审批模式
• `/model [default|模型名]`：指定或恢复默认模型
• `/notify [tasks|all|off]`：终端完成汇报策略（`tasks`=仅任务，`all`=全部，`off`=关闭）"""

APPROVE_WORDS = {"y", "yes", "ok", "allow", "1", "允许", "同意", "通过", "放行", "批准"}
ALWAYS_WORDS = {"ya", "always", "all", "2", "总是允许", "同类免问", "记住", "永久允许"}
DENY_WORDS = {"n", "no", "deny", "reject", "0", "拒绝", "不同意", "拦截", "取消"}


class Bridge:
    def __init__(self) -> None:
        self.cfg = common.load_config()
        self.stop_event = threading.Event()
        self.started_at_ms = int(time.time() * 1000)
        self.consumer_proc: Optional[subprocess.Popen[str]] = None
        self.card_consumer_proc: Optional[subprocess.Popen[str]] = None

        self.session_locks_guard = threading.Lock()
        self.session_locks: dict[str, threading.Lock] = {}

        self.running_guard = threading.Lock()
        self.running_tasks: dict[str, dict[str, Any]] = {}

    def _reload_cfg(self) -> dict[str, Any]:
        self.cfg = common.load_config()
        return self.cfg

    def _lock_for_session(self, conv_id: str, cwd: str, msg_id: str = "") -> threading.Lock:
        key = f"conv:{conv_id}" if conv_id else f"new:{cwd}:{msg_id}"
        with self.session_locks_guard:
            lock = self.session_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self.session_locks[key] = lock
            return lock

    def _perm_mode(self) -> str:
        return common.kv_get("perm_mode", self.cfg.get("default_perm_mode", "turbo")) or "turbo"

    def _approve_mode(self) -> str:
        return common.get_approve_mode(self.cfg)

    def _notify_mode(self) -> str:
        return common.kv_get("notify_mode", self.cfg.get("default_notify_mode", "tasks")) or "tasks"

    def _model(self) -> str:
        return common.kv_get("model", "") or ""

    def _reply(self, msg_id: str, text: str, open_id: str) -> Optional[str]:
        return common.reply_lark_msg(
            self.cfg, msg_id, text, fallback_open_id=open_id, timeout=15, logger=logger
        )

    # ---------- Approval decision handling ----------

    def _apply_approval_decision(
        self,
        approval_id: str,
        op: str,
        decided_by: str,
    ) -> tuple[bool, Optional[dict[str, Any]], str]:
        return common.apply_approval_decision(approval_id, op, decided_by=decided_by)

    def _try_handle_approval_text(self, event: dict[str, Any], text: str, msg_id: str, open_id: str) -> bool:
        tokens = text.strip().split()
        if not tokens:
            return False

        word = tokens[0].lower()
        if word in APPROVE_WORDS:
            op = "approve"
        elif word in ALWAYS_WORDS:
            op = "always"
        elif word in DENY_WORDS:
            op = "deny"
        else:
            return False

        target_approval: Optional[dict[str, Any]] = None

        # 1. Explicit approval ID: e.g. "y A3" or "n #A3"
        if len(tokens) == 2 and re.match(r"^#?[Aa]\d+$", tokens[1]):
            target_approval = common.get_approval(tokens[1])
            if not target_approval:
                self._reply(msg_id, f"未找到审批编号 `{tokens[1]}`。", open_id)
                return True
        elif len(tokens) > 2:
            # Probably a normal sentence starting with "ok ..." or "no ..."
            return False
        else:
            # 2. Direct reply to an approval card message
            for parent_id in (event.get("reply_to"), event.get("root_id")):
                if parent_id:
                    found = common.find_approval_by_message_id(parent_id)
                    if found:
                        target_approval = found
                        break
            # 3. Standalone short y/ya/n when pending approval exists
            if not target_approval:
                pending = common.list_pending_approvals()
                if not pending:
                    return False
                target_approval = pending[0]

        ok, updated_row, feedback = self._apply_approval_decision(
            target_approval["approval_id"], op, decided_by=open_id
        )
        if ok and updated_row:
            common.sync_resolved_approval_to_feishu(
                self.cfg, updated_row, reply_fallback=False, timeout=6, logger=logger
            )
        self._reply(msg_id, feedback, open_id)
        return True

    def _on_card_action(self, event: dict[str, Any]) -> None:
        cfg = self._reload_cfg()
        operator_id = event.get("operator_id") or ""
        if operator_id not in set(cfg.get("allowed_open_ids") or []):
            logger.warning("ignored card action from unauthorized operator_id=%s", operator_id)
            return

        event_id = event.get("event_id") or ""
        if event_id and not common.mark_processed(f"card:{event_id}"):
            return

        raw_val = event.get("action_value")
        val: dict[str, Any] = {}
        if isinstance(raw_val, dict):
            val = raw_val
        elif isinstance(raw_val, str) and raw_val.strip():
            try:
                parsed = json.loads(raw_val)
                if isinstance(parsed, dict):
                    val = parsed
            except json.JSONDecodeError:
                pass

        op = str(val.get("op") or "").lower()
        approval_id = str(val.get("id") or "")
        if op not in ("approve", "always", "deny") or not approval_id:
            return

        logger.info("card action op=%s id=%s by=%s", op, approval_id, operator_id)
        _, row, _ = self._apply_approval_decision(approval_id, op, decided_by=operator_id)

        token = event.get("token") or ""
        if token and row:
            new_card = common.build_approval_card(
                approval_id=row["approval_id"],
                project_name=row["project_name"],
                conv_id=row["conv_id"],
                tool_name=row["tool_name"],
                reason_tag=row["reason_tag"],
                command_preview=row["command_preview"],
                cwd=row["cwd"],
                summary=row["summary"],
                resolved_status=row["status"],
                prefix_key=row["prefix_key"],
                decided_by=row.get("decided_by") or "",
            )
            common.update_lark_card_by_token(cfg, token, new_card, timeout=12, logger=logger)

    # ---------- Slash commands ----------

    def _resolve_target_conv(
        self, arg: str, event: Optional[dict[str, Any]] = None
    ) -> tuple[str, str, str]:
        """Resolve (conv_id, project_name, cwd) from explicit prefix, reply_to, pinned, or active."""
        cfg = self._reload_cfg()
        if arg:
            row = common.find_conv_by_prefix(arg)
            if row:
                return row["conv_id"], row["project_name"], row["cwd"]
            brain_cid = common.find_conv_id_in_brain(arg)
            if brain_cid:
                pname, cwd = common.get_active_project(cfg)
                return brain_cid, pname, cwd
            return "", "", ""

        if event:
            for parent_id in (event.get("reply_to"), event.get("root_id")):
                if parent_id:
                    mapped = common.lookup_message_map(parent_id)
                    if mapped:
                        return mapped["conv_id"], mapped["project_name"], mapped["cwd"]

        pinned = common.get_pinned_conv_id()
        if pinned:
            row = common.find_conv_by_prefix(pinned)
            if row:
                return row["conv_id"], row["project_name"], row["cwd"]
            pname, cwd = common.get_active_project(cfg)
            return pinned, pname, cwd

        active_cid = (common.kv_get("active_conv_id", "") or "").strip()
        if active_cid:
            row = common.find_conv_by_prefix(active_cid)
            if row:
                return row["conv_id"], row["project_name"], row["cwd"]
            pname, cwd = common.get_active_project(cfg)
            return active_cid, pname, cwd

        return "", "", ""

    def _handle_command(
        self, text: str, msg_id: str, open_id: str, event: Optional[dict[str, Any]] = None
    ) -> bool:
        parts = text.strip().split(maxsplit=2)
        cmd = parts[0].lower()
        arg1 = parts[1].strip() if len(parts) >= 2 else ""
        arg2 = parts[2].strip() if len(parts) >= 3 else ""
        rest = text.strip()[len(parts[0]) :].strip()

        if cmd in ("/help", "/h"):
            self._reply(msg_id, HELP_TEXT, open_id)
            return True

        if cmd == "/approvals":
            pending = common.list_pending_approvals()
            if not pending:
                self._reply(msg_id, "当前没有待审批的命令。", open_id)
                return True
            lines = ["**当前待审批命令**\n"]
            for r in pending:
                age = int(time.time() - r["created_at"])
                lines.append(
                    f"• `#{r['approval_id']}` **{r['project_name']}** ({age}s 前) `{r['tool_name']}`：{r['command_preview'][:80]}"
                )
            lines.append("\n回复 `y <编号>` 允许 / `ya <编号>` 同类免问 / `n <编号>` 拒绝。")
            self._reply(msg_id, "\n".join(lines), open_id)
            return True

        if cmd == "/approve":
            normalized = common.normalize_approve_mode(arg1)
            if normalized:
                common.kv_set("approve_mode", normalized)
                descs = {
                    "dual": "Mac 桌面弹窗 + 飞书卡片同步审批，任意一端先点即生效",
                    "local": "直接交由 Antigravity 本地原生终端/编辑器确认，不推飞书",
                    "feishu": "仅推飞书卡片与本地 CLI 审批，不弹 Mac 桌面弹窗",
                    "auto": "常规沙盒外命令自动放行（高危命令仍走双通道审批）",
                    "off": "关闭 agy-lark 审批拦截，全部交回 Antigravity 默认处理",
                }
                self._reply(
                    msg_id, f"✅ 终端审批模式已切换为 **{normalized}**（{descs[normalized]}）", open_id
                )
            else:
                self._reply(
                    msg_id,
                    f"当前终端审批模式：`{self._approve_mode()}`\n可选：`/approve dual` | `/approve local` | `/approve feishu` | `/approve auto` | `/approve off`",
                    open_id,
                )
            return True

        if cmd == "/allowlist":
            if arg1.lower() == "clear":
                n = common.clear_approved_prefixes()
                self._reply(msg_id, f"已清空 {n} 条「同类免问」白名单记录。", open_id)
                return True
            if arg1.lower() == "rm" and arg2:
                removed = common.remove_approved_prefix(arg2)
                self._reply(
                    msg_id,
                    f"已移除白名单：`{arg2}`" if removed else f"未找到白名单条目：`{arg2}`",
                    open_id,
                )
                return True
            items = common.list_approved_prefixes()
            if not items:
                self._reply(msg_id, "「同类免问」白名单为空。", open_id)
                return True
            lines = ["**「同类免问」白名单**\n"] + [f"• `{x}`" for x in items]
            lines.append("\n清理全部：`/allowlist clear`；移除单条：`/allowlist rm <前缀>`")
            self._reply(msg_id, "\n".join(lines), open_id)
            return True

        if cmd in ("/projects", "/p", "/ls"):
            cfg = self._reload_cfg()
            active_name, active_cwd = common.get_active_project(cfg)
            projects = common.discover_projects(cfg)
            lines = ["**可用项目列表**（`👉` 为当前项目）\n"]
            for name, path in sorted(projects.items()):
                mark = "👉 " if path == active_cwd else "• "
                tag = " *(已保存)*" if name in {k.lower() for k in (cfg.get("projects") or {})} else ""
                lines.append(f"{mark}**{name}**{tag} — `{path}`")
            if active_cwd not in projects.values():
                lines.append(f"👉 **{active_name}** — `{active_cwd}`")
            lines.append("\n用 `/use <名称或路径>` 切换，或直接 `@项目名 你的指令`。")
            self._reply(msg_id, "\n".join(lines), open_id)
            return True

        if cmd in ("/use", "/cd"):
            cfg = self._reload_cfg()
            if not rest:
                name, cwd = common.get_active_project(cfg)
                self._reply(msg_id, f"当前项目：**{name}** (`{cwd}`)\n用法：`/use <项目名或路径>`", open_id)
                return True
            resolved = common.resolve_project(cfg, rest)
            if not resolved:
                self._reply(
                    msg_id,
                    f"未找到项目或目录：`{rest}`\n请检查路径是否存在，或发 `/projects` 查看可用列表。",
                    open_id,
                )
                return True
            name, cwd = resolved
            common.kv_set("active_project", name)
            common.kv_set("active_cwd", cwd)
            last_conv = common.latest_conv_for_cwd(cwd)
            if last_conv:
                common.kv_set("active_conv_id", last_conv["conv_id"])
                conv_note = f"已自动关联最近会话 `#{last_conv['short_id']}`（发 `/new` 可新开会话）"
            else:
                common.kv_set("active_conv_id", "")
                conv_note = "下条消息将自动新开会话"
            self._reply(msg_id, f"✅ 已切换项目：**{name}**\n路径：`{cwd}`\n{conv_note}", open_id)
            return True

        if cmd == "/add":
            cfg = self._reload_cfg()
            if not arg1 or not arg2:
                self._reply(msg_id, "用法：`/add <项目别名> <目录路径>`\n例：`/add demo ~/Documents/my-demo`", open_id)
                return True
            p = Path(arg2).expanduser()
            if not p.is_dir():
                self._reply(msg_id, f"目录不存在：`{arg2}`", open_id)
                return True
            resolved = str(p.resolve())
            cfg.setdefault("projects", {})[arg1.lower()] = resolved
            common.save_config(cfg)
            self._reply(msg_id, f"✅ 已保存项目别名：**{arg1.lower()}** → `{resolved}`", open_id)
            return True

        if cmd == "/rm":
            cfg = self._reload_cfg()
            if not arg1:
                self._reply(msg_id, "用法：`/rm <项目别名>`", open_id)
                return True
            projects = cfg.get("projects") or {}
            match = next((k for k in projects if k.lower() == arg1.lower()), None)
            if not match:
                self._reply(msg_id, f"未找到已保存别名：`{arg1}`", open_id)
                return True
            del projects[match]
            common.save_config(cfg)
            self._reply(msg_id, f"已移除项目别名：**{match}**", open_id)
            return True

        if cmd == "/new":
            cfg = self._reload_cfg()
            name, cwd = common.get_active_project(cfg)
            common.kv_set("active_conv_id", "")
            if rest:
                self._dispatch_task(
                    prompt=rest,
                    conv_id="",
                    project_name=name,
                    cwd=cwd,
                    user_msg_id=msg_id,
                    open_id=open_id,
                )
            else:
                self._reply(msg_id, f"🆕 已准备好在 **{name}** 新开会话，直接发指令即可。", open_id)
            return True

        if cmd in ("/peek", "/peak"):
            cid, pname, cwd = self._resolve_target_conv(arg1, event)
            if not cid:
                hint = f"未找到匹配会话 `{arg1}`。" if arg1 else "当前没有可查看的会话，请先发 `/sessions` 查看短 ID。"
                self._reply(msg_id, hint, open_id)
                return True
            info = common.peek_conversation(cid)
            sid = common.short_id(cid)
            if not info["found"]:
                self._reply(
                    msg_id,
                    f"未找到会话 `#{sid}` 的本地 transcript 日志（可能已清理）。",
                    open_id,
                )
                return True

            state_labels = {
                "running_tool": "🟢 正在执行工具",
                "waiting_model": "🟡 等待模型响应",
                "idle_replied": "✅ 本轮已完成（空闲）",
                "empty": "⚪ 暂无步骤记录",
            }
            st_label = state_labels.get(info["state"], info["state"])
            age_str = common.fmt_age(info["last_activity_age_sec"])
            pinned_tag = " 📌" if cid == common.get_pinned_conv_id() else ""

            lines = [
                f"👀 **[{pname or 'workspace'} · #{sid}{pinned_tag}] 实时进度快照**",
                f"• 状态：{st_label}（最后活动 {age_str} · 本轮 {info['tool_calls_count']} 步工具）",
            ]
            if info["last_user_prompt"]:
                lines.append(f"• 当前任务：{info['last_user_prompt'][:120]}")

            pending_for_conv = [
                r for r in common.list_pending_approvals() if r.get("conv_id") == cid
            ]
            if pending_for_conv:
                ids = ", ".join(f"`#{r['approval_id']}`" for r in pending_for_conv)
                lines.append(f"• ⚠️ **等待审批**：{ids}")

            with self.running_guard:
                rt = self.running_tasks.get(cid)
                if rt:
                    el = int(time.time() - rt["started_at"])
                    lines.append(f"• 🔄 飞书桥接执行中：已运行 {el}s（`{rt['prompt'][:45]}`）")

            if info["active_tools"]:
                lines.append("• 进行中工具：" + "；".join(info["active_tools"][:3]))
            if info["recent_actions"]:
                lines.append("\n**最近动作**")
                for act in info["recent_actions"]:
                    lines.append(f"• {act}")

            if info["last_reply"]:
                excerpt = info["last_reply"]
                if len(excerpt) > 1200:
                    excerpt = excerpt[:1200].rstrip() + "\n…（已截断）"
                lines.append(f"\n**最新回复**\n{excerpt}")
            elif info["last_thinking"]:
                lines.append(f"\n**最新思考**\n{info['last_thinking'][:400]}")

            footer = "—\n只读秒查（不占用锁）· 回复本条可给该窗口发指令 · `/pin` 可固定主窗口"
            md = common.clean_markdown_for_lark(
                "\n".join(lines), max_chars=int(self.cfg.get("max_reply_chars", 3600)), footer=footer
            )
            bot_msg_id = self._reply(msg_id, md, open_id)
            if bot_msg_id and cwd:
                common.record_message_map(bot_msg_id, cid, pname or "workspace", cwd)
            return True

        if cmd == "/pin":
            cid, pname, cwd = self._resolve_target_conv(arg1, event)
            if not cid:
                hint = f"未找到匹配会话 `{arg1}`。" if arg1 else "用法：`/pin <会话短ID>`（先用 `/sessions` 查看，或直接回复某个窗口的消息发 `/pin`）"
                self._reply(msg_id, hint, open_id)
                return True
            common.set_pinned_conv_id(cid)
            if pname:
                common.kv_set("active_project", pname)
            if cwd:
                common.kv_set("active_cwd", cwd)
            common.kv_set("active_conv_id", cid)
            self._reply(
                msg_id,
                f"📌 已固定主窗口：`#{common.short_id(cid)}`（**{pname or 'workspace'}**）\n"
                "之后直接发消息都会精准发给该窗口，不再被其他窗口汇报切走（`/unpin` 解除固定）。",
                open_id,
            )
            return True

        if cmd == "/unpin":
            prev = common.get_pinned_conv_id()
            common.set_pinned_conv_id("")
            if prev:
                self._reply(msg_id, f"已取消固定窗口 `#{common.short_id(prev)}`。", open_id)
            else:
                self._reply(msg_id, "当前没有固定的窗口。", open_id)
            return True

        if cmd in ("/sessions", "/s"):
            rows = common.list_recent_conversations(10)
            if not rows:
                self._reply(msg_id, "暂无历史会话记录。", open_id)
                return True
            active_cid = common.kv_get("active_conv_id", "") or ""
            pinned_cid = common.get_pinned_conv_id()
            lines = ["**最近会话列表**\n"]
            for r in rows:
                if r["conv_id"] == pinned_cid:
                    mark = "📌 "
                elif r["conv_id"] == active_cid:
                    mark = "👉 "
                else:
                    mark = "• "
                ts = time.strftime("%m-%d %H:%M", time.localtime(r["updated_at"]))
                summary = (r["last_prompt"] or r["last_summary"] or "无摘要").replace("\n", " ")[:45]
                lines.append(f"{mark}`#{r['short_id']}` **{r['project_name']}** ({ts}) — {summary}")
            lines.append("\n用 `/peek <短ID>` 秒查进度 · `/pin <短ID>` 固定主窗口 · `/resume <短ID>` 切换。")
            self._reply(msg_id, "\n".join(lines), open_id)
            return True

        if cmd == "/resume":
            if not arg1:
                self._reply(msg_id, "用法：`/resume <会话短ID>`（先用 `/sessions` 查看）", open_id)
                return True
            row = common.find_conv_by_prefix(arg1)
            if not row:
                self._reply(msg_id, f"未找到匹配会话：`{arg1}`", open_id)
                return True
            common.kv_set("active_project", row["project_name"])
            common.kv_set("active_cwd", row["cwd"])
            common.kv_set("active_conv_id", row["conv_id"])
            self._reply(
                msg_id,
                f"✅ 已切换到会话 `#{row['short_id']}`\n项目：**{row['project_name']}** (`{row['cwd']}`)",
                open_id,
            )
            return True

        if cmd == "/status":
            cfg = self._reload_cfg()
            name, cwd = common.get_active_project(cfg)
            pinned_cid = common.get_pinned_conv_id()
            cid = pinned_cid or (common.kv_get("active_conv_id", "") or "")
            sid = f"`#{common.short_id(cid)}`" if cid else "（新会话）"
            pin_note = f"📌 `#{common.short_id(pinned_cid)}`" if pinned_cid else "未固定（`/pin <短ID>` 可固定）"
            model = self._model() or "默认"
            pending = common.list_pending_approvals()
            lines = [
                "**Antigravity Bridge 状态**",
                f"• 当前项目：**{name}** (`{cwd}`)",
                f"• 当前会话：{sid}",
                f"• 固定主窗：{pin_note}",
                f"• 终端审批：`{self._approve_mode()}`（待审批 {len(pending)} 条）",
                f"• 远程权限：`{self._perm_mode()}`",
                f"• 模型设置：`{model}`",
                f"• 终端汇报：`{self._notify_mode()}`",
            ]
            with self.running_guard:
                if self.running_tasks:
                    lines.append("\n**正在执行中的任务**")
                    now = time.time()
                    for t in self.running_tasks.values():
                        elapsed = int(now - t["started_at"])
                        tsid = f"#{common.short_id(t['conv_id'])}" if t.get("conv_id") else "新会话"
                        lines.append(
                            f"• **{t['project']}** `{tsid}` ({elapsed}s)：{t['prompt'][:50]}"
                        )
                else:
                    lines.append("• 当前无运行中任务")
            self._reply(msg_id, "\n".join(lines), open_id)
            return True

        if cmd == "/cancel":
            killed: list[str] = []
            with self.running_guard:
                targets: list[str] = []
                if arg1.lower() == "all":
                    targets = list(self.running_tasks.keys())
                elif arg1:
                    pref = arg1.strip().lstrip("#").lower()
                    targets = [
                        k for k, v in self.running_tasks.items()
                        if k.lower().startswith(pref) or (v.get("conv_id") or "").lower().startswith(pref)
                    ]
                else:
                    focus_cid = common.get_pinned_conv_id() or (common.kv_get("active_conv_id", "") or "")
                    if focus_cid and focus_cid in self.running_tasks:
                        targets = [focus_cid]
                    elif len(self.running_tasks) == 1:
                        targets = list(self.running_tasks.keys())
                    else:
                        targets = list(self.running_tasks.keys())
                for k in targets:
                    info = self.running_tasks.get(k)
                    if info and info.get("proc"):
                        proc = info["proc"]
                        info["canceled"] = True
                        try:
                            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                        except Exception:
                            proc.terminate()
                        tsid = common.short_id(info.get("conv_id") or k)
                        killed.append(f"{info['project']} #{tsid}")
            if killed:
                self._reply(msg_id, f"🛑 已发送中止信号：{', '.join(killed)}", open_id)
            else:
                self._reply(msg_id, "当前没有正在运行的任务。", open_id)
            return True

        if cmd == "/perm":
            if arg1.lower() in ("turbo", "auto"):
                common.kv_set("perm_mode", arg1.lower())
                desc = "全免审批（`--dangerously-skip-permissions`）" if arg1.lower() == "turbo" else "智能自动（`--mode auto`）"
                self._reply(msg_id, f"✅ 远程权限模式已切换为 **{arg1.lower()}**（{desc}）", open_id)
            else:
                self._reply(msg_id, f"当前远程权限模式：`{self._perm_mode()}`\n可选：`/perm turbo` 或 `/perm auto`", open_id)
            return True

        if cmd == "/model":
            if not arg1:
                self._reply(msg_id, f"当前模型设置：`{self._model() or '默认'}`\n用法：`/model <模型名>` 或 `/model default`", open_id)
            elif arg1.lower() == "default":
                common.kv_set("model", "")
                self._reply(msg_id, "✅ 已恢复使用 `agy` 默认模型。", open_id)
            else:
                common.kv_set("model", rest)
                self._reply(msg_id, f"✅ 已设置飞书执行模型为：`{rest}`", open_id)
            return True

        if cmd == "/notify":
            if arg1.lower() in ("tasks", "all", "off"):
                common.kv_set("notify_mode", arg1.lower())
                self._reply(msg_id, f"✅ 终端完成汇报策略已切换为：**{arg1.lower()}**", open_id)
            else:
                self._reply(msg_id, f"当前终端汇报策略：`{self._notify_mode()}`\n可选：`/notify tasks` | `/notify all` | `/notify off`", open_id)
            return True

        return False

    def _route_message(self, event: dict[str, Any], text: str) -> tuple[str, str, str, str]:
        """Return (prompt, conv_id, project_name, cwd)."""
        cfg = self._reload_cfg()

        m = re.match(r"^@([^\s]+)\s+(.+)$", text, re.DOTALL)
        if m:
            target, body = m.group(1), m.group(2).strip()
            resolved = common.resolve_project(cfg, target)
            if resolved:
                pname, cwd = resolved
                last = common.latest_conv_for_cwd(cwd)
                cid = last["conv_id"] if last else ""
                return body, cid, pname, cwd

        for parent_id in (event.get("reply_to"), event.get("root_id")):
            if parent_id:
                mapped = common.lookup_message_map(parent_id)
                if mapped and Path(mapped["cwd"]).is_dir():
                    return text, mapped["conv_id"], mapped["project_name"], mapped["cwd"]

        # 3. Pinned main conversation takes priority over drifting active_conv_id
        pinned_cid = common.get_pinned_conv_id()
        if pinned_cid:
            prow = common.find_conv_by_prefix(pinned_cid)
            if prow and Path(prow["cwd"]).is_dir():
                return text, prow["conv_id"], prow["project_name"], prow["cwd"]

        pname, cwd = common.get_active_project(cfg)
        active_cid = common.kv_get("active_conv_id", "") or ""
        if active_cid:
            row = common.find_conv_by_prefix(active_cid)
            if row and row["cwd"] == cwd:
                return text, row["conv_id"], pname, cwd
        return text, "", pname, cwd

    def _dispatch_task(
        self,
        prompt: str,
        conv_id: str,
        project_name: str,
        cwd: str,
        user_msg_id: str,
        open_id: str,
    ) -> None:
        t = threading.Thread(
            target=self._run_task,
            args=(prompt, conv_id, project_name, cwd, user_msg_id, open_id),
            daemon=True,
        )
        t.start()

    def _extract_agy_json(self, stdout: str) -> dict[str, Any]:
        lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
        for ln in reversed(lines):
            if ln.startswith("{") and ln.endswith("}"):
                try:
                    obj = json.loads(ln)
                    if isinstance(obj, dict) and ("response" in obj or "status" in obj or "conversation_id" in obj):
                        return obj
                except json.JSONDecodeError:
                    continue
        try:
            obj = json.loads(stdout.strip())
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        return {}

    def _run_task(
        self,
        prompt: str,
        conv_id: str,
        project_name: str,
        cwd: str,
        user_msg_id: str,
        open_id: str,
    ) -> None:
        try:
            self._run_task_inner(prompt, conv_id, project_name, cwd, user_msg_id, open_id)
        except Exception as exc:
            logger.exception("unhandled error in _run_task (conv=%s): %s", conv_id[:8], exc)
            try:
                self._reply(user_msg_id, f"⚠️ 执行任务时出现内部异常：`{exc}`", open_id)
            except Exception:
                pass

    def _run_task_inner(
        self,
        prompt: str,
        conv_id: str,
        project_name: str,
        cwd: str,
        user_msg_id: str,
        open_id: str,
    ) -> None:
        cfg = self._reload_cfg()
        lock = self._lock_for_session(conv_id, cwd, user_msg_id)
        queued = lock.locked()
        tag = f"#{common.short_id(conv_id)}" if conv_id else "新会话"
        ack_text = (
            f"🕒 **[{project_name} · {tag}]** 该会话前一任务仍在执行，已排队…（发 `/peek {common.short_id(conv_id)}` 可秒查进度，`/cancel` 可中止）"
            if queued
            else f"⏳ **[{project_name} · {tag}]** 已收到，执行中…"
        )
        self._reply(user_msg_id, ack_text, open_id)

        task_key = conv_id or f"new-{user_msg_id[-8:]}"
        with lock:
            agy_bin = cfg.get("agy_bin", "agy")
            cmd = [agy_bin]
            if conv_id:
                cmd += ["--resume", conv_id]
            cmd += ["-p", prompt, "--output-format", "json"]

            perm_mode = self._perm_mode()
            if perm_mode == "turbo":
                cmd.append("--dangerously-skip-permissions")
            else:
                cmd += ["--mode", "auto"]

            model = self._model()
            if model:
                cmd += ["--model", model]

            timeout_sec = int(cfg.get("task_timeout_sec", 1800))
            env = common.build_env({"AGY_LARK_BRIDGE": "1"})
            started = time.time()

            logger.info("running agy in %s (conv=%s, perm=%s): %s", cwd, conv_id[:8], perm_mode, prompt[:100])

            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            task_info: dict[str, Any] = {
                "proc": proc,
                "project": project_name,
                "conv_id": conv_id,
                "prompt": prompt,
                "started_at": started,
                "msg_id": user_msg_id,
                "canceled": False,
            }
            with self.running_guard:
                self.running_tasks[task_key] = task_info

            timed_out = False
            try:
                stdout, stderr = proc.communicate(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    proc.kill()
                stdout, stderr = proc.communicate()
            finally:
                with self.running_guard:
                    if self.running_tasks.get(task_key) is task_info:
                        del self.running_tasks[task_key]

            elapsed = time.time() - started
            parsed = self._extract_agy_json(stdout or "")
            new_conv_id = parsed.get("conversation_id") or conv_id
            status = (parsed.get("status") or "").upper()
            response_text = (parsed.get("response") or "").strip()
            error_text = (parsed.get("error") or "").strip()
            dur_str = f"{int(round(elapsed))}s" if elapsed < 60 else f"{int(elapsed)//60}m{int(elapsed)%60:02d}s"
            sid = common.short_id(new_conv_id) or "session"

            if new_conv_id:
                common.record_conversation(
                    conv_id=new_conv_id,
                    project_name=project_name,
                    cwd=cwd,
                    last_prompt=prompt,
                    last_summary=(response_text or error_text)[:240],
                )
                if not common.get_pinned_conv_id():
                    common.kv_set("active_project", project_name)
                    common.kv_set("active_cwd", cwd)
                    common.kv_set("active_conv_id", new_conv_id)

            if task_info.get("canceled"):
                reply_md = f"🛑 **[{project_name} · #{sid}]** 任务已手动中止（{dur_str}）"
            elif timed_out:
                reply_md = f"⏱️ **[{project_name} · #{sid}]** 执行超时（>{timeout_sec}s）已中止"
            elif proc.returncode != 0 or status == "ERROR":
                detail = error_text or response_text or (stderr or "").strip()[-800:] or f"exit code {proc.returncode}"
                reply_md = f"⚠️ **[{project_name} · #{sid}]** 执行失败（{dur_str}）\n\n{detail}"
            else:
                body = response_text or "（已完成，无文本输出）"
                reply_md = f"✅ **[{project_name} · #{sid}]**（{dur_str}）\n\n{body}"

            footer = "—\n直接回复本条可继续 · `/projects` 切项目 · `/new` 开新会话"
            reply_md = common.clean_markdown_for_lark(
                reply_md, max_chars=int(cfg.get("max_reply_chars", 3600)), footer=footer
            )
            bot_msg_id = self._reply(user_msg_id, reply_md, open_id)
            if bot_msg_id and new_conv_id:
                common.record_message_map(bot_msg_id, new_conv_id, project_name, cwd)
            logger.info(
                "finished agy conv=%s rc=%s dur=%.1fs bot_msg=%s",
                sid,
                proc.returncode,
                elapsed,
                bot_msg_id,
            )

    def _on_event(self, event: dict[str, Any]) -> None:
        cfg = self._reload_cfg()
        if event.get("sender_type") != "user":
            return
        if event.get("chat_type") != "p2p":
            return
        sender_id = event.get("sender_id") or ""
        if sender_id not in set(cfg.get("allowed_open_ids") or []):
            logger.warning("ignored message from unauthorized open_id=%s", sender_id)
            return

        msg_id = event.get("message_id") or ""
        if not msg_id or not common.mark_processed(msg_id):
            return

        try:
            create_ms = int(event.get("create_time") or "0")
            if create_ms and create_ms < self.started_at_ms - 30_000:
                logger.info("ignored stale message %s (age=%ds)", msg_id, (self.started_at_ms - create_ms) // 1000)
                return
        except ValueError:
            pass

        text = (event.get("content") or "").strip()
        if not text:
            return

        logger.info("inbound msg_id=%s from=%s text=%s", msg_id, sender_id, text[:120])

        if text.startswith("/"):
            if self._handle_command(text, msg_id, sender_id, event=event):
                return

        if self._try_handle_approval_text(event, text, msg_id, sender_id):
            return

        prompt, conv_id, project_name, cwd = self._route_message(event, text)
        self._dispatch_task(prompt, conv_id, project_name, cwd, msg_id, sender_id)

    # ---------- Event consumer loops ----------

    def _run_card_consumer(self) -> None:
        """Background consumer for Interactive Card button callbacks (optional until enabled in Feishu console)."""
        backoff = 5
        warned_unsubscribed = False
        while not self.stop_event.is_set():
            cfg = self._reload_cfg()
            lark_bin = cfg.get("lark_bin", "lark-cli")
            cmd = [lark_bin, "event", "consume", "card.action.trigger", "--as", "bot"]
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    env=common.build_env(),
                )
                self.card_consumer_proc = proc
            except Exception as exc:
                logger.warning("failed spawning card.action.trigger consumer: %s", exc)
                self.stop_event.wait(60)
                continue

            unsubscribed = threading.Event()
            ready_evt = threading.Event()

            def _drain_stderr() -> None:
                assert proc.stderr is not None
                for line in proc.stderr:
                    s = line.strip()
                    if not s:
                        continue
                    if "failed_precondition" in s or "not subscribed" in s:
                        unsubscribed.set()
                        if not warned_unsubscribed:
                            logger.info("[card-event] %s", s)
                    else:
                        logger.info("[card-event] %s", s)
                        if "[event] ready" in s:
                            ready_evt.set()

            err_t = threading.Thread(target=_drain_stderr, daemon=True)
            err_t.start()

            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    if self.stop_event.is_set():
                        break
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        evt = json.loads(s)
                    except json.JSONDecodeError:
                        continue
                    if evt.get("ok") is False and (evt.get("error") or {}).get("subtype") == "failed_precondition":
                        unsubscribed.set()
                        if not warned_unsubscribed:
                            hint = (evt.get("error") or {}).get("hint", "")
                            logger.info(
                                "[card-event] card.action.trigger not subscribed yet (text replies y/ya/n still work!). %s",
                                hint,
                            )
                        continue
                    backoff = 5
                    warned_unsubscribed = False
                    try:
                        self._on_card_action(evt)
                    except Exception as exc:
                        logger.exception("error handling card action: %s", exc)
            finally:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except Exception:
                    pass
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        proc.kill()
                self.card_consumer_proc = None

            if not self.stop_event.is_set():
                if unsubscribed.is_set():
                    warned_unsubscribed = True
                    # Retry lazily every 5 minutes until user enables callback in Feishu console
                    self.stop_event.wait(300)
                else:
                    if ready_evt.is_set():
                        backoff = 5
                    self.stop_event.wait(backoff)
                    backoff = min(backoff * 2, 60)

    def run_forever(self) -> None:
        card_thread = threading.Thread(target=self._run_card_consumer, daemon=True)
        card_thread.start()

        backoff = 2
        while not self.stop_event.is_set():
            cfg = self._reload_cfg()
            lark_bin = cfg.get("lark_bin", "lark-cli")
            cmd = [lark_bin, "event", "consume", "im.message.receive_v1", "--as", "bot"]
            logger.info("starting event consumer: %s", " ".join(cmd))

            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    env=common.build_env(),
                )
                self.consumer_proc = proc
            except Exception as exc:
                logger.error("failed to spawn lark-cli event consume: %s", exc)
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, 30)
                continue

            ready_evt = threading.Event()

            def _drain_stderr() -> None:
                assert proc.stderr is not None
                for line in proc.stderr:
                    s = line.strip()
                    if s:
                        logger.info("[lark-event] %s", s)
                        if "[event] ready" in s:
                            ready_evt.set()

            err_thread = threading.Thread(target=_drain_stderr, daemon=True)
            err_thread.start()

            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    if self.stop_event.is_set():
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        evt = json.loads(line)
                    except json.JSONDecodeError:
                        logger.warning("non-JSON event line: %s", line[:200])
                        continue
                    backoff = 2
                    try:
                        self._on_event(evt)
                    except Exception as exc:
                        logger.exception("error handling event: %s", exc)
            finally:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except Exception:
                    pass
                rc = proc.wait(timeout=5) if proc.poll() is None else proc.returncode
                logger.warning("lark-cli event consume exited with code %s", rc)
                self.consumer_proc = None

            if not self.stop_event.is_set():
                if ready_evt.is_set():
                    backoff = 2
                logger.info("reconnecting in %ds...", backoff)
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, 30)

    def shutdown(self) -> None:
        logger.info("shutting down bridge...")
        self.stop_event.set()
        for proc in (self.consumer_proc, self.card_consumer_proc):
            if proc and proc.poll() is None:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                    proc.terminate()
                except Exception:
                    pass


def main() -> None:
    common.ensure_dirs()
    lock_path = common.BASE_DIR / "bridge.lock"
    lock_fd = lock_path.open("w")
    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        logger.info("another agy-lark bridge instance is already running; exiting")
        sys.exit(0)

    lock_fd.write(str(os.getpid()))
    lock_fd.flush()

    bridge = Bridge()

    def _sig_handler(signum: int, _frame: Any) -> None:
        logger.info("received signal %d", signum)
        bridge.shutdown()

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    try:
        bridge.run_forever()
    finally:
        try:
            lock_fd.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
