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

HELP_TEXT = """**Antigravity 飞书操控指令（无需记对话号！）**

**零 ID 选窗口 & 实时直控**
• 发 **`在干嘛`** / **`看看窗口`** / `/live`：弹出**可视化窗口面板卡片**，显示电脑上开着哪些窗口、各自在干嘛，**点按钮一键切换或看进度**！
• 发 **`切1`**（或无待审批时直接发 `1`）：切到 1 号窗口并固定，之后直接打字就是跟它聊
• 发 **`#1 你的指令`**（或 `1: 你的指令`）：不切主窗，直接给 1 号窗口毫秒级发指令
• 发 **`看1`**（或 `?1`）：1 秒只读查看 1 号窗口详细进度
• 直接发消息：优先通过 `agentapi` **毫秒级直送活跃终端窗口**；回复机器人任意消息自动续接原窗口

**智能审批（默认 auto：常规放行，真高危才弹）**
• 收到审批卡片后：点按钮或回复 `y`（允许）/ `ya`（同类免问）/ `n`（拒绝）；多条待审可写 `y A2`
• `/approvals` · `/approve [auto|dual|local|feishu|off]` · `/allowlist [clear|rm <前缀>]`

**会话与多项目管理**
• `/peek [编号或短ID]` · `/pin [编号或短ID]` · `/unpin` · `/wake <编号或短ID> <指令>`
• `/sessions`（`/s`）· `/resume <编号或短ID>` · `/new [指令]` · `/cancel [短ID|all]`
• `/projects`（`/p`）· `/use <项目或路径>` · `/add <别名> <路径>` · `/rm <别名>` · `/status`

**汇报与执行偏好**
• `/report [smart|pdf|text]`：汇报样式（默认 `smart`：短文直发，长报告/表格自动发手机 TL;DR + A4 PDF）
• `/quiet [0-8|off]`：夜间免打扰时段（默认 0–8 点；你主动发消息或报错永远立即回）
• `/perm [turbo|auto]` · `/model [default|模型名]` · `/notify [tasks|all|off]`"""

APPROVE_WORDS = {"y", "yes", "ok", "allow", "允许", "同意", "通过", "放行", "批准"}
ALWAYS_WORDS = {"ya", "always", "all", "总是允许", "同类免问", "记住", "永久允许"}
DENY_WORDS = {"n", "no", "deny", "reject", "拒绝", "不同意", "拦截", "取消"}
WINDOW_PANEL_TRIGGERS = {
    "在干嘛",
    "干嘛呢",
    "看看窗口",
    "看窗口",
    "有哪些窗口",
    "窗口",
    "窗口列表",
    "面板",
    "看看进度",
    "进度",
}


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

    def _report_mode(self) -> str:
        return common.get_report_mode(self.cfg)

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
        if op == "select_win":
            cid = str(val.get("cid") or "").strip()
            if not cid:
                return
            slot_idx = val.get("idx")
            _, pname, cwd = self._resolve_target_conv(cid)
            common.set_pinned_conv_id(cid)
            if pname:
                common.kv_set("active_project", pname)
            if cwd:
                common.kv_set("active_cwd", cwd)
            common.kv_set("active_conv_id", cid)
            windows = common.build_window_dashboard(cfg, limit=6)
            token = event.get("token") or ""
            if token:
                common.update_lark_card_by_token(
                    cfg, token, common.build_window_dashboard_card(windows), timeout=10, logger=logger
                )
            matched = next((w for w in windows if w["conv_id"] == cid), None)
            label = f"[{matched['idx']}] {matched['project_name']}" if matched else f"#{common.short_id(cid)}"
            title_hint = f"（{matched['title']}）" if matched and matched.get("title") else ""
            common.send_lark_dm(
                cfg,
                operator_id,
                f"📌 已切到窗口 **{label}**{title_hint}。\n现在直接发消息就会实时送达这个窗口！",
                timeout=10,
                logger=logger,
            )
            logger.info("card select_win idx=%s cid=%s by=%s", slot_idx, common.short_id(cid), operator_id)
            return

        if op == "peek_win":
            cid = str(val.get("cid") or "").strip()
            if not cid:
                return
            _, pname, cwd = self._resolve_target_conv(cid)
            md = self._format_peek_markdown(cid, pname)
            bot_mid = common.send_lark_dm(cfg, operator_id, md, timeout=12, logger=logger)
            if bot_mid and cwd:
                common.record_message_map(bot_mid, cid, pname or "workspace", cwd)
            return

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
        """Resolve (conv_id, project_name, cwd) from slot number (1..9), prefix, reply_to, pinned, or active."""
        cfg = self._reload_cfg()
        if arg:
            slot = common.lookup_window_slot(arg)
            if slot and slot.get("conv_id"):
                cid = slot["conv_id"]
                cwd = slot.get("cwd") or ""
                pname = slot.get("project_name") or (common.project_name_for_cwd(cfg, cwd) if cwd else "")
                if not cwd:
                    pname_def, cwd = common.get_active_project(cfg)
                    pname = pname or pname_def
                return cid, pname, cwd
            row = common.find_conv_by_prefix(arg)
            if row:
                return row["conv_id"], row["project_name"], row["cwd"]
            ep = common.get_live_endpoint(arg.strip().lstrip("#"))
            if ep:
                ep_cwd = ep.get("cwd") or ""
                if ep_cwd and Path(ep_cwd).is_dir():
                    return ep["conv_id"], common.project_name_for_cwd(cfg, ep_cwd), ep_cwd
                pname_def, cwd_def = common.get_active_project(cfg)
                return ep["conv_id"], pname_def, cwd_def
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

    def _format_peek_markdown(self, cid: str, pname: str) -> str:
        info = common.peek_conversation(cid)
        sid = common.short_id(cid)
        if not info["found"]:
            return f"未找到会话 `#{sid}` 的本地 transcript 日志（可能已清理）。"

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

        footer = "—\n只读秒查（不占用锁）· 回复本条可给该窗口发指令 · 发 `看看窗口` 切窗口"
        return common.clean_markdown_for_lark(
            "\n".join(lines), max_chars=int(self.cfg.get("max_reply_chars", 3600)), footer=footer
        )

    def _send_window_dashboard(self, msg_id: str, open_id: str) -> None:
        cfg = self._reload_cfg()
        windows = common.build_window_dashboard(cfg, limit=6)
        if not windows:
            self._reply(msg_id, "当前未检测到打开或最近的 Antigravity 会话。", open_id)
            return
        card = common.build_window_dashboard_card(windows)
        fallback_lines = ["**🖥️ 电脑上的 Agent 窗口**\n"]
        for w in windows:
            pin = " 📌" if w.get("is_pinned") else ""
            fallback_lines.append(
                f"**[{w['idx']}] {w['state_icon']} {w['project_name']}** · {w['state_label']}（{w['age_str']}）{pin}\n"
                f"  主题：{w['title']}\n  动态：{w['work_now']}"
            )
        fallback_lines.append("\n回复 `切1` 切到 1 号窗口 · `#1 指令` 直接发给 1 号窗口 · `看1` 查进度。")
        common.send_lark_card(
            cfg, open_id, card, fallback_md="\n".join(fallback_lines), timeout=12, logger=logger
        )

    def _switch_to_window_slot(self, slot_num: str, msg_id: str, open_id: str) -> bool:
        slot = common.lookup_window_slot(slot_num)
        if not slot or not slot.get("conv_id"):
            return False
        cid = slot["conv_id"]
        _, pname, cwd = self._resolve_target_conv(cid)
        common.set_pinned_conv_id(cid)
        if pname:
            common.kv_set("active_project", pname)
        if cwd:
            common.kv_set("active_cwd", cwd)
        common.kv_set("active_conv_id", cid)
        title = slot.get("title") or f"#{common.short_id(cid)}"
        self._reply(
            msg_id,
            f"📌 已切到 **[{slot_num}] {pname or 'workspace'}**（{title}）。\n现在直接发消息就会实时送达该窗口！",
            open_id,
        )
        return True

    def _try_handle_window_shortcut(
        self, event: dict[str, Any], text: str, msg_id: str, open_id: str
    ) -> bool:
        """Handle natural mobile window queries & numbered shortcuts without needing any conversation ID."""
        stripped = text.strip()
        # If user explicitly replied/quoted a mapped conversation message, keep that reply inside that conversation
        replying_to_conv = False
        for parent_id in (event.get("reply_to"), event.get("root_id")):
            if parent_id and common.lookup_message_map(parent_id):
                replying_to_conv = True
                break

        # 1. Natural Chinese triggers -> visual window dashboard card (always allowed unless quoting a conv)
        if not replying_to_conv and stripped in WINDOW_PANEL_TRIGGERS:
            self._send_window_dashboard(msg_id, open_id)
            return True

        # 2. Switch to numbered window: explicit "切1"/"用2"/"选1"/"/1", or bare "1".."9" within 15m of dashboard
        m_sw = re.match(r"^(?:切|切换|用|选|/)([1-9])$", stripped)
        if m_sw:
            num = m_sw.group(1)
            if self._switch_to_window_slot(num, msg_id, open_id):
                return True
            self._reply(msg_id, f"未找到 `{num}` 号窗口，请先发 `看看窗口` 或 `/live` 刷新列表。", open_id)
            return True
        if not replying_to_conv and len(stripped) == 1 and stripped in "123456789":
            if common.lookup_window_slot(stripped, max_age_sec=900):
                return self._switch_to_window_slot(stripped, msg_id, open_id)
            return False

        # 3. Peek numbered window: "看1" / "?1" / "？1"
        m_pk = re.match(r"^(?:看|\?|？)([1-9])$", stripped)
        if m_pk:
            num = m_pk.group(1)
            slot = common.lookup_window_slot(num)
            if not slot or not slot.get("conv_id"):
                self._reply(msg_id, f"未找到 `{num}` 号窗口，请先发 `看看窗口` 刷新列表。", open_id)
                return True
            cid = slot["conv_id"]
            _, pname, cwd = self._resolve_target_conv(cid)
            pname = pname or slot.get("project_name") or "workspace"
            cwd = cwd or slot.get("cwd") or ""
            md = self._format_peek_markdown(cid, pname)
            bot_mid = self._reply(msg_id, md, open_id)
            if bot_mid and cwd:
                common.record_message_map(bot_mid, cid, pname, cwd)
            return True

        # 4. Direct one-shot command to numbered window: explicit "#1 帮我跑测试"
        m_cmd = re.match(r"^#([1-9])\s+(.+)$", stripped, re.DOTALL)
        if m_cmd:
            num = m_cmd.group(1)
            body = m_cmd.group(2).strip()
            slot = common.lookup_window_slot(num)
            if not slot or not slot.get("conv_id"):
                self._reply(msg_id, f"未找到 `{num}` 号窗口，请先发 `看看窗口` 刷新列表。", open_id)
                return True
            slot_cid = slot["conv_id"]
            resolved_cid, pname, cwd = self._resolve_target_conv(slot_cid)
            cid = resolved_cid or slot_cid
            pname_def, cwd_def = common.get_active_project(self._reload_cfg())
            pname = pname or slot.get("project_name") or pname_def
            cwd = cwd or slot.get("cwd") or cwd_def
            self._dispatch_message(body, cid, pname, cwd, msg_id, open_id)
            return True

        return False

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
                hint = f"未找到匹配会话 `{arg1}`。" if arg1 else "当前没有可查看的会话，请先发 `看看窗口` 或 `/live`。"
                self._reply(msg_id, hint, open_id)
                return True
            md = self._format_peek_markdown(cid, pname)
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
                self._reply(msg_id, "用法：`/resume <编号或会话短ID>`（先发 `看看窗口` 或 `/sessions`）", open_id)
                return True
            cid, pname, cwd = self._resolve_target_conv(arg1, event)
            if not cid:
                self._reply(msg_id, f"未找到匹配会话：`{arg1}`", open_id)
                return True
            common.kv_set("active_project", pname or "workspace")
            if cwd:
                common.kv_set("active_cwd", cwd)
            common.kv_set("active_conv_id", cid)
            self._reply(
                msg_id,
                f"✅ 已切换到会话 `#{common.short_id(cid)}`\n项目：**{pname or 'workspace'}** (`{cwd}`)",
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
                f"• 汇报样式：`{self._report_mode()}`（`smart`=长文自动转 A4 PDF）",
                f"• 夜间免打扰：{self._fmt_quiet_hours()}",
                f"• 远程权限：`{self._perm_mode()}` · 模型：`{model}` · 汇报策略：`{self._notify_mode()}`",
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

        if cmd == "/report":
            val = arg1.lower()
            if val in common.VALID_REPORT_MODES:
                common.kv_set("report_mode", val)
                descs = {
                    "smart": "短文直发聊天，长报告/含表格自动转 2–3 行 TL;DR + A4 PDF",
                    "pdf": "多行汇报优先输出 TL;DR + A4 PDF",
                    "text": "全部使用纯 Markdown 文本发送",
                }
                self._reply(msg_id, f"✅ 汇报样式已切换为 **{val}**（{descs[val]}）", open_id)
            else:
                self._reply(
                    msg_id,
                    f"当前汇报样式：`{self._report_mode()}`\n可选：`/report smart` | `/report pdf` | `/report text`",
                    open_id,
                )
            return True

        if cmd == "/quiet":
            val = arg1.strip().lower()
            if val == "off":
                common.kv_set("quiet_hours", "off")
                self._reply(msg_id, "✅ 已关闭夜间免打扰（所有日常汇报即时推送）。", open_id)
            elif re.match(r"^\d{1,2}\s*[-:]\s*\d{1,2}$", val):
                common.kv_set("quiet_hours", val)
                self._reply(msg_id, f"✅ 夜间免打扰已设为 **{self._fmt_quiet_hours()}**（你主动发消息或报错永远绕过免打扰）。", open_id)
            else:
                self._reply(
                    msg_id,
                    f"当前夜间免打扰：**{self._fmt_quiet_hours()}**\n用法：`/quiet 0-8` 或 `/quiet off`",
                    open_id,
                )
            return True

        if cmd in ("/live", "/w", "/watch", "/windows"):
            self._send_window_dashboard(msg_id, open_id)
            return True

        if cmd == "/wake":
            if not arg1 or not arg2:
                self._reply(msg_id, "用法：`/wake <会话短ID> <你的指令>`\n先发 `/live` 或 `/sessions` 查看短 ID。", open_id)
                return True
            cid, pname, cwd = self._resolve_target_conv(arg1, event)
            if not cid:
                self._reply(msg_id, f"未找到会话 `{arg1}`。", open_id)
                return True
            ok, reason, live = common.inject_live_message(
                cid,
                arg2,
                title=f"[飞书唤醒] {pname or 'workspace'}",
                user_msg_id=msg_id,
                open_id=open_id,
                logger=logger,
            )
            sid = common.short_id(cid)
            if ok:
                rs = (live or {}).get("run_state", "")
                st_cn = "执行中（已入队）" if rs == "RUN_STATE_RUNNING" else "空闲（已唤醒）"
                bot_mid = self._reply(
                    msg_id,
                    f"⚡ **[{pname or 'workspace'} · #{sid}]** 已即时送达活跃窗口（原状态：{st_cn}），完成后自动汇报。\n`/peek {sid}` 可随时看实时进展。",
                    open_id,
                )
                if bot_mid and cwd:
                    common.record_message_map(bot_mid, cid, pname or "workspace", cwd)
            else:
                self._reply(msg_id, f"⚠️ 会话 `#{sid}` 当前不在线（{reason}），已改用后台 `agy --resume` 执行…", open_id)
                self._dispatch_task(arg2, cid, pname or "workspace", cwd or str(Path.home()), msg_id, open_id)
            return True

        return False

    def _fmt_quiet_hours(self) -> str:
        qh = common.get_quiet_hours(self.cfg)
        if not qh.get("enabled"):
            return "已关闭"
        return f"{int(qh['start_hour']):02d}:00–{int(qh['end_hour']):02d}:00"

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
            ep = common.get_live_endpoint(pinned_cid)
            if ep:
                ep_cwd = ep.get("cwd") or ""
                if ep_cwd and Path(ep_cwd).is_dir():
                    return text, pinned_cid, common.project_name_for_cwd(cfg, ep_cwd), ep_cwd
            # Fresh Watchdog / live session pinned via brain/ or open presence lock before appearing in conversations table
            if ep or common.find_transcript_path(pinned_cid) or pinned_cid in common.discover_open_session_ids():
                pname, cwd = common.get_active_project(cfg)
                return text, pinned_cid, pname, cwd

        pname, cwd = common.get_active_project(cfg)
        active_cid = common.kv_get("active_conv_id", "") or ""
        if active_cid:
            row = common.find_conv_by_prefix(active_cid)
            if row and row["cwd"] == cwd:
                return text, row["conv_id"], pname, cwd
        return text, "", pname, cwd

    def _dispatch_message(
        self,
        prompt: str,
        conv_id: str,
        project_name: str,
        cwd: str,
        user_msg_id: str,
        open_id: str,
    ) -> None:
        """Prefer instant `agentapi send-message` into a live terminal session; fall back to headless `agy -p`."""
        def _worker() -> None:
            try:
                if conv_id:
                    ok, _reason, live = common.inject_live_message(
                        conv_id,
                        prompt,
                        title=f"[飞书指令] {project_name}",
                        user_msg_id=user_msg_id,
                        open_id=open_id,
                        logger=logger,
                    )
                    if ok:
                        sid = common.short_id(conv_id)
                        rs = (live or {}).get("run_state", "")
                        st_cn = "执行中（已实时插入）" if rs == "RUN_STATE_RUNNING" else "空闲（已即时唤醒）"
                        bot_mid = self._reply(
                            user_msg_id,
                            f"⚡ **[{project_name} · #{sid}]** 已秒级送达活跃窗口（{st_cn}），完成后自动汇报。\n发 `/peek {sid}` 可随时看进展。",
                            open_id,
                        )
                        if bot_mid and cwd:
                            common.record_message_map(bot_mid, conv_id, project_name, cwd)
                        logger.info("live-injected msg into conv=%s state=%s", sid, rs)
                        return
                self._run_task(prompt, conv_id, project_name, cwd, user_msg_id, open_id)
            except Exception as exc:
                logger.exception("error in _dispatch_message: %s", exc)

        threading.Thread(target=_worker, daemon=True).start()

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

            done_evt = threading.Event()
            heartbeat_sec = int(cfg.get("headless_heartbeat_sec", 45))

            def _heartbeat() -> None:
                if heartbeat_sec <= 0 or not conv_id:
                    return
                if not done_evt.wait(heartbeat_sec):
                    info = common.peek_conversation(conv_id)
                    if info.get("found"):
                        recent = info.get("recent_actions") or []
                        act_line = f"\n最近动作：{recent[-1]}" if recent else ""
                        self._reply(
                            user_msg_id,
                            f"🔄 **[{project_name} · #{common.short_id(conv_id)}]** 仍在执行中（已 {heartbeat_sec}s，本轮 {info.get('tool_calls_count', 0)} 步工具）{act_line}",
                            open_id,
                        )

            hb_thread = threading.Thread(target=_heartbeat, daemon=True)
            hb_thread.start()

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
                done_evt.set()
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

            footer = "—\n回复本条继续 · `/live` 活跃窗 · `/new` 开新会话"
            if task_info.get("canceled"):
                header = f"🛑 **[{project_name} · #{sid}]** 任务已手动中止（{dur_str}）"
                body = ""
            elif timed_out:
                header = f"⏱️ **[{project_name} · #{sid}]** 执行超时（>{timeout_sec}s）已中止"
                body = ""
            elif proc.returncode != 0 or status == "ERROR":
                header = f"⚠️ **[{project_name} · #{sid}]** 执行失败（{dur_str}）"
                body = error_text or response_text or (stderr or "").strip()[-800:] or f"exit code {proc.returncode}"
            else:
                header = f"✅ **[{project_name} · #{sid}]**（{dur_str}）"
                body = response_text or "（已完成，无文本输出）"

            bot_msg_id = common.send_smart_lark_report(
                cfg,
                open_id,
                header,
                body,
                title=f"{project_name} #{sid} 回复",
                reply_to=user_msg_id,
                footer=footer,
                force_text=not body,
                logger=logger,
            )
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

        if self._try_handle_window_shortcut(event, text, msg_id, sender_id):
            return

        prompt, conv_id, project_name, cwd = self._route_message(event, text)
        self._dispatch_message(prompt, conv_id, project_name, cwd, msg_id, sender_id)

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
                    env=common.build_env(strip_proxy=True),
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
                    env=common.build_env(strip_proxy=True),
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
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=2)
                        except Exception:
                            pass
                logger.warning("lark-cli event consume exited with code %s", proc.returncode)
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
