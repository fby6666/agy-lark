#!/usr/bin/env python3
"""Antigravity PreToolUse hook: routes terminal approval prompts to Feishu cards/replies."""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

logger = common.setup_logger("pre_tool_hook", "pre_tool_hook.log")

HARD_DANGER_PATTERNS = [
    re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f\b"),
    re.compile(r"\brm\s+-[a-zA-Z]*f[a-zA-Z]*r\b"),
    re.compile(r"\bgit\s+push\b[^\n]*(--force|-f\b)"),
    re.compile(r"\bgit\s+reset\s+--hard\b"),
    re.compile(r"\bsudo\b"),
    re.compile(r"\bmkfs\b|\bdd\s+if="),
    re.compile(r"\b(shutdown|reboot|halt)\b"),
]

TWO_TOKEN_CLIS = {
    "git",
    "gh",
    "lark-cli",
    "docker",
    "kubectl",
    "launchctl",
    "systemctl",
    "brew",
    "npm",
    "pnpm",
    "pip",
    "pip3",
    "uv",
    "cargo",
    "agy",
}


def is_hard_dangerous_cmd(cmd: str) -> bool:
    for pat in HARD_DANGER_PATTERNS:
        if pat.search(cmd or ""):
            return True
    return False


def extract_command_prefix(cmd: str) -> str:
    raw = (cmd or "").strip()
    if not raw:
        return ""
    # Split on chained command separators so prefix reflects the first command
    first_seg = re.split(r"&&|\|\||;|\n|\|", raw, maxsplit=1)[0].strip()
    try:
        tokens = shlex.split(first_seg)
    except ValueError:
        tokens = first_seg.split()
    # Skip leading env assignments (FOO=bar)
    idx = 0
    while idx < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return ""
    exe = Path(tokens[idx]).name
    if exe in TWO_TOKEN_CLIS and idx + 1 < len(tokens) and not tokens[idx + 1].startswith("-"):
        return f"run_command:{exe} {tokens[idx + 1]}"
    return f"run_command:{exe}"


def is_path_inside_roots(target: str, roots: list[str]) -> bool:
    if not target:
        return True
    try:
        t = Path(target).expanduser().resolve()
    except OSError:
        return False
    for r in roots:
        if not r:
            continue
        try:
            rp = Path(r).expanduser().resolve()
            if t == rp or rp in t.parents:
                return True
        except OSError:
            continue
    return False


def inspect_tool_call(payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Return approval request metadata if this tool call should be gated, else None."""
    tool_call = payload.get("toolCall") or {}
    tool_name = tool_call.get("name") or ""
    args = tool_call.get("args") or {}
    workspace_paths = payload.get("workspacePaths") or []

    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        bypass = bool(args.get("BypassSandbox"))
        danger = is_hard_dangerous_cmd(cmd)
        if not bypass and not danger:
            return None
        reason_tag = "高危命令" if danger else "沙盒外执行"
        prefix_key = "" if danger else extract_command_prefix(cmd)
        return {
            "tool_name": tool_name,
            "reason_tag": reason_tag,
            "command_preview": cmd,
            "summary": str(args.get("toolSummary") or ""),
            "prefix_key": prefix_key,
            "hard_danger": danger,
        }

    if tool_name in ("write_file", "edit_file"):
        target = str(args.get("Path") or "")
        allowed_roots = list(workspace_paths) + [
            "/tmp",
            "/private/tmp",
            str(Path.home() / ".gemini" / "antigravity-cli" / "brain"),
        ]
        if is_path_inside_roots(target, allowed_roots):
            return None
        parent_dir = str(Path(target).expanduser().parent)
        return {
            "tool_name": tool_name,
            "reason_tag": "工作区外写文件",
            "command_preview": target,
            "summary": f"{tool_name} -> {Path(target).name}",
            "prefix_key": f"{tool_name}:{parent_dir}",
            "hard_danger": False,
        }

    return None


def emit(obj: dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def main() -> None:
    try:
        raw_in = sys.stdin.read()
        payload = json.loads(raw_in) if raw_in.strip() else {}
    except Exception as exc:
        logger.warning("invalid stdin payload: %s", exc)
        emit({})
        return

    try:
        # Headless bridge runs already run with user's chosen permission mode
        if os.environ.get("AGY_LARK_BRIDGE") == "1":
            emit({})
            return

        cfg = common.load_config()
        approve_mode = common.kv_get(
            "approve_mode", cfg.get("default_approve_mode", "feishu")
        ) or "feishu"
        if approve_mode == "off":
            emit({})
            return

        req = inspect_tool_call(payload)
        if not req:
            emit({})
            return

        hard_danger = bool(req["hard_danger"])
        prefix_key = req["prefix_key"]

        # Mode: auto -> auto-approve non-dangerous commands without bothering Feishu or terminal
        if approve_mode == "auto" and not hard_danger:
            logger.info("auto-approved (%s): %s", req["reason_tag"], req["command_preview"][:100])
            emit({"decision": "allow", "reason": "Auto-approved by agy-lark (/approve auto)"})
            return

        # Previously always-approved prefix
        if not hard_danger and prefix_key and common.is_prefix_approved(prefix_key):
            logger.info("prefix-approved (%s): %s", prefix_key, req["command_preview"][:100])
            emit({"decision": "allow", "reason": f"Approved prefix: {prefix_key}"})
            return

        open_id = cfg.get("notify_open_id")
        if not open_id:
            emit({})
            return

        conv_id = payload.get("conversationId", "")
        workspace_paths = payload.get("workspacePaths") or []
        cwd = payload.get("cwd") or (workspace_paths[0] if workspace_paths else "")
        project_name = common.project_name_for_cwd(cfg, cwd)
        approval_id = common.next_approval_id()

        common.create_approval(
            approval_id=approval_id,
            conv_id=conv_id,
            project_name=project_name,
            cwd=cwd,
            tool_name=req["tool_name"],
            prefix_key=prefix_key,
            summary=req["summary"],
            command_preview=req["command_preview"],
            reason_tag=req["reason_tag"],
        )

        card = common.build_approval_card(
            approval_id=approval_id,
            project_name=project_name,
            conv_id=conv_id,
            tool_name=req["tool_name"],
            reason_tag=req["reason_tag"],
            command_preview=req["command_preview"],
            cwd=cwd,
            summary=req["summary"],
            prefix_key=prefix_key,
            allow_always=not hard_danger,
        )
        fallback_md = (
            f"🔐 **[{project_name} · #{common.short_id(conv_id) or 'local'}] 需要审批 #{approval_id}**\n"
            f"工具：`{req['tool_name']}`（{req['reason_tag']}）\n"
            f"```bash\n{req['command_preview'][:600]}\n```\n"
            f"回复 `y` 允许 / `ya` 同类免问 / `n` 拒绝"
        )

        msg_id = common.send_lark_card(
            cfg, open_id, card, fallback_md=fallback_md, timeout=12, logger=logger
        )
        if not msg_id:
            logger.warning("failed sending approval card %s; falling back to terminal", approval_id)
            common.resolve_approval(approval_id, "expired", "send_failed")
            emit({"decision": "ask", "reason": "Failed to send Feishu approval; use terminal"})
            return

        common.set_approval_message_id(approval_id, msg_id)
        logger.info(
            "waiting Feishu approval id=%s msg_id=%s tool=%s cmd=%s",
            approval_id,
            msg_id,
            req["tool_name"],
            req["command_preview"][:100],
        )

        timeout_sec = int(cfg.get("approval_timeout_sec", 285))
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            row = common.get_approval(approval_id)
            if not row:
                break
            st = row["status"]
            if st == "approved":
                logger.info("approval %s -> approved", approval_id)
                emit({"decision": "allow", "reason": f"Approved via Feishu (#{approval_id})"})
                return
            if st == "always":
                logger.info("approval %s -> always (%s)", approval_id, prefix_key)
                emit(
                    {
                        "decision": "allow",
                        "reason": f"Always-approved via Feishu (#{approval_id})",
                    }
                )
                return
            if st == "denied":
                logger.info("approval %s -> denied", approval_id)
                emit({"decision": "deny", "reason": f"Denied via Feishu (#{approval_id})"})
                return
            time.sleep(0.4)

        common.resolve_approval(approval_id, "expired", "timeout")
        logger.info("approval %s timed out after %ds; falling back to terminal", approval_id, timeout_sec)
        emit({"decision": "ask", "reason": f"Feishu approval #{approval_id} timed out"})
    except Exception as exc:
        logger.exception("pre_tool_hook error: %s", exc)
        emit({})


if __name__ == "__main__":
    main()
