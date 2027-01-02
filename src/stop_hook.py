#!/usr/bin/env python3
"""Antigravity Stop hook: pushes concise task completion reports to Feishu/Lark via lark-cli."""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

logger = common.setup_logger("stop_hook", "stop_hook.log")


def parse_iso_ts(ts: str) -> Optional[float]:
    return common.parse_iso_ts(ts)


def extract_user_text(raw: str) -> str:
    if not raw:
        return ""
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", raw, re.DOTALL)
    text = m.group(1) if m else raw
    text = re.sub(r"\s+", " ", text).strip()
    return text


def inspect_transcript(transcript_path: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "tool_calls": 0,
        "duration_sec": 0.0,
        "final_text": "",
        "user_prompt": "",
    }
    p = Path(transcript_path) if transcript_path else None
    if not p or not p.is_file():
        return result

    steps: list[dict[str, Any]] = []
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    steps.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError as exc:
        logger.warning("failed reading transcript %s: %s", transcript_path, exc)
        return result

    last_user_idx = -1
    for i in range(len(steps) - 1, -1, -1):
        if steps[i].get("type") == "USER_INPUT":
            last_user_idx = i
            break

    turn_steps = steps[last_user_idx:] if last_user_idx >= 0 else steps
    if not turn_steps:
        return result

    if last_user_idx >= 0:
        result["user_prompt"] = extract_user_text(turn_steps[0].get("content", ""))

    t_start = parse_iso_ts(turn_steps[0].get("created_at", ""))
    t_end = parse_iso_ts(turn_steps[-1].get("created_at", ""))
    if t_start is not None:
        end_ts = t_end if t_end is not None else datetime.now(timezone.utc).timestamp()
        result["duration_sec"] = max(0.0, end_ts - t_start)

    tool_calls = 0
    final_text = ""
    for step in turn_steps:
        if step.get("type") == "PLANNER_RESPONSE":
            tcs = step.get("tool_calls") or []
            tool_calls += len(tcs)
            content = (step.get("content") or "").strip()
            if content:
                final_text = content

    result["tool_calls"] = tool_calls
    result["final_text"] = final_text
    return result


def fmt_duration(seconds: float) -> str:
    sec = int(round(seconds))
    if sec < 60:
        return f"{sec}s"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m{rem:02d}s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h{mins:02d}m"


def main() -> None:
    try:
        raw_in = sys.stdin.read()
        payload = json.loads(raw_in) if raw_in.strip() else {}
    except Exception as exc:
        logger.warning("invalid stdin payload: %s", exc)
        print("{}")
        return

    try:
        if os.environ.get("AGY_LARK_BRIDGE") == "1":
            print("{}")
            return

        cfg = common.load_config()
        notify_mode = common.kv_get("notify_mode", cfg.get("default_notify_mode", "tasks"))

        reason = payload.get("terminationReason", "")
        fully_idle = payload.get("fullyIdle", True)
        error_msg = (payload.get("error") or "").strip()

        conv_id = payload.get("conversationId", "")
        root_conv_id = payload.get("rootConversationId", "")
        workspace_paths = payload.get("workspacePaths") or []
        cwd = payload.get("cwd") or (workspace_paths[0] if workspace_paths else "")

        # Always refresh live Antigravity LS endpoint (even when notify_mode == "off")
        try:
            if conv_id and (not root_conv_id or conv_id == root_conv_id):
                common.record_live_endpoint_from_env(conv_id, cwd)
        except Exception:
            pass

        if reason == "USER_CANCELED":
            print("{}")
            return
        if not fully_idle and reason != "ERROR":
            print("{}")
            return

        # Skip subagent stop notifications so background subagents don't spam Feishu or hijack focus
        if root_conv_id and conv_id and conv_id != root_conv_id:
            logger.info("skip subagent notify conv=%s root=%s", common.short_id(conv_id), common.short_id(root_conv_id))
            print("{}")
            return

        feishu_inj = common.pop_recent_injection(conv_id) if conv_id else None
        if notify_mode == "off" and not feishu_inj:
            print("{}")
            return

        project_name = common.project_name_for_cwd(cfg, cwd)
        transcript_path = payload.get("transcriptPath", "")

        info = inspect_transcript(transcript_path)
        tool_calls = info["tool_calls"]
        duration_sec = info["duration_sec"]
        final_text = info["final_text"]
        user_prompt = info["user_prompt"] or extract_user_text(payload.get("lastUserInput", ""))

        min_tools = int(cfg.get("stop_hook_min_tool_calls", 1))
        min_dur = float(cfg.get("stop_hook_min_duration_sec", 15))
        is_error = reason == "ERROR" or bool(error_msg)

        if conv_id and cwd:
            common.record_conversation(
                conv_id=conv_id,
                project_name=project_name,
                cwd=cwd,
                last_prompt=user_prompt,
                last_summary=final_text[:240],
            )

        if not feishu_inj and not is_error:
            if common.is_in_quiet_hours(cfg):
                logger.info("skip routine notify conv=%s during quiet hours", common.short_id(conv_id))
                print("{}")
                return
            if notify_mode == "tasks" and tool_calls < min_tools and duration_sec < min_dur:
                logger.info(
                    "skip notify conv=%s (tools=%d < %d, dur=%.1fs < %.1fs)",
                    common.short_id(conv_id),
                    tool_calls,
                    min_tools,
                    duration_sec,
                    min_dur,
                )
                print("{}")
                return

        if not final_text and not is_error:
            print("{}")
            return

        sid = common.short_id(conv_id) or "local"
        meta_parts = []
        if tool_calls > 0:
            meta_parts.append(f"{tool_calls} 步工具")
        if duration_sec >= 1:
            meta_parts.append(fmt_duration(duration_sec))
        meta = f"（{' · '.join(meta_parts)}）" if meta_parts else ""

        if is_error:
            header = f"⚠️ **[{project_name} · #{sid}]** 任务中断（{reason or 'ERROR'}）{meta}"
            body = error_msg or final_text or "执行出现异常，请检查终端日志。"
        else:
            header = f"✅ **[{project_name} · #{sid}]** 任务完成{meta}"
            body = final_text

        prompt_line = ""
        if user_prompt and not feishu_inj:
            preview = user_prompt[:80] + ("…" if len(user_prompt) > 80 else "")
            prompt_line = f"> {preview}\n\n"

        footer = "—\n回复本条继续 · `/peek` 秒查 · `/live` 活跃窗 · `/help`"
        open_id = (feishu_inj or {}).get("open_id") or cfg.get("notify_open_id")
        reply_to = (feishu_inj or {}).get("user_msg_id") or ""
        if open_id:
            sent_msg_id = common.send_smart_lark_report(
                cfg,
                open_id,
                header,
                body,
                title=f"{project_name} #{sid} 汇报",
                reply_to=reply_to,
                prompt_quote=prompt_line,
                footer=footer,
                render_timeout=8,
                upload_timeout=10,
                logger=logger,
            )
            if sent_msg_id and conv_id:
                common.record_message_map(sent_msg_id, conv_id, project_name, cwd)
                pinned = common.get_pinned_conv_id()
                cur_active = common.kv_get("active_conv_id", "") or ""
                # Only initialize active focus if no session is pinned and active_conv_id is unset;
                # otherwise preserve the user's chosen/pinned target so multi-window reports never hijack focus.
                if not pinned and not cur_active:
                    common.kv_set("active_project", project_name)
                    common.kv_set("active_cwd", cwd)
                    common.kv_set("active_conv_id", conv_id)
                logger.info(
                    "sent report conv=%s project=%s msg_id=%s pinned=%s inj=%s",
                    sid,
                    project_name,
                    sent_msg_id,
                    common.short_id(pinned) if pinned else "-",
                    bool(feishu_inj),
                )
    except Exception as exc:
        logger.exception("stop_hook error: %s", exc)

    print("{}")


if __name__ == "__main__":
    main()
