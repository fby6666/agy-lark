#!/usr/bin/env python3
"""Antigravity PreToolUse hook: dual-channel Mac desktop + Feishu + local CLI approval."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

logger = common.setup_logger("pre_tool_hook", "pre_tool_hook.log")

POLL_INTERVAL_SEC = 0.2

# Static AppleScript: ALL dynamic text is passed via `on run argv` command-line arguments
# (after `--`), which macOS `osascript` decodes as native UTF-8 (unlike `system attribute`,
# which uses legacy MacRoman/non-UTF-8 encoding and garbles CJK text) while keeping
# quotes, backslashes, backticks, $, and newlines 100% safe from code injection.
MACOS_APPROVAL_APPLESCRIPT = """on run argv
    set dialogTitle to item 1 of argv
    set dialogBody to item 2 of argv
    set allowAlways to item 3 of argv
    set timeoutSec to (item 4 of argv) as integer
    if allowAlways is "1" then
        set btnList to {"拒绝", "同类免问", "允许本次"}
        set defaultBtn to "允许本次"
    else
        set btnList to {"拒绝", "允许本次"}
        set defaultBtn to "拒绝"
    end if
    try
        activate
        set res to display dialog dialogBody with title dialogTitle buttons btnList default button defaultBtn cancel button "拒绝" with icon caution giving up after timeoutSec
        if gave up of res then
            return "GAVE_UP"
        end if
        set picked to button returned of res
        if picked is "允许本次" then
            return "APPROVE"
        else if picked is "同类免问" then
            return "ALWAYS"
        else
            return "DENY"
        end if
    on error errMsg number errNum
        if errNum is -128 then
            return "DENY"
        else
            error errMsg number errNum
        end if
    end try
end run"""

SENSITIVE_HOME_FILES = {
    ".zshrc",
    ".bashrc",
    ".zprofile",
    ".bash_profile",
    ".profile",
    ".gitconfig",
    ".netrc",
}

SENSITIVE_HOME_DIRS = (
    ".ssh",
    ".aws",
    ".gnupg",
)

SENSITIVE_RELATIVE_FILES = (
    (".gemini", "antigravity-cli", "settings.json"),
    (".gemini", "config", "hooks.json"),
)

SHELL_PREFIX_KEYWORDS = {
    "if",
    "then",
    "else",
    "elif",
    "do",
    "while",
    "until",
    "time",
    "nohup",
    "env",
    "command",
    "builtin",
    "exec",
    "!",
}

SSH_VALUE_FLAGS = {"-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l", "-m", "-O", "-o", "-p", "-Q", "-R", "-S", "-W", "-w"}

SAFE_TMP_TARGET_RE = re.compile(r"^/(?:private/)?tmp/[A-Za-z0-9._-]{2,}[A-Za-z0-9._/*-]*$")
HEREDOC_START_RE = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")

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


SHELL_HEREDOC_KEEP_EXES = {"sh", "bash", "zsh", "dash", "ksh", "ssh"}
ENV_VALUE_FLAGS = {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}


def _line_without_quoted_strings(line: str) -> str:
    out: list[str] = []
    in_s = False
    in_d = False
    esc = False
    for ch in line:
        if esc:
            esc = False
            continue
        if ch == "\\" and not in_s:
            esc = True
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
            continue
        if ch == '"' and not in_s:
            in_d = not in_d
            continue
        if not in_s and not in_d:
            out.append(ch)
    return "".join(out)


def _line_feeds_shell_heredoc(unquoted_line: str) -> bool:
    for seg in split_shell_segments(unquoted_line):
        try:
            toks = shlex.split(seg, comments=True)
        except ValueError:
            toks = seg.split()
        for tok in toks:
            name = Path(tok).name.lower()
            if name in SHELL_HEREDOC_KEEP_EXES:
                return True
    return False


def strip_heredoc_bodies(cmd: str) -> str:
    """Remove non-shell heredoc bodies (e.g. `python3 - <<'PY'`) while preserving shell/ssh heredocs."""
    if "<<" not in (cmd or ""):
        return cmd or ""
    out_lines: list[str] = []
    # Queue of (delim, strip_tabs, keep_body)
    pending_delims: list[tuple[str, bool, bool]] = []
    for line in (cmd or "").splitlines():
        if pending_delims:
            delim, strip_tabs, keep_body = pending_delims[0]
            candidate = line.lstrip("\t").rstrip("\r") if strip_tabs else line.rstrip("\r")
            if candidate == delim or candidate.strip() == delim:
                pending_delims.pop(0)
                continue
            if keep_body:
                out_lines.append(line)
            continue
        out_lines.append(line)
        unquoted = _line_without_quoted_strings(line).replace("<<<", "   ")
        matches = list(HEREDOC_START_RE.finditer(unquoted))
        if matches:
            keep_body = _line_feeds_shell_heredoc(unquoted)
            for m in matches:
                pending_delims.append((m.group(3), m.group(1) == "-", keep_body))
    return "\n".join(out_lines)


def split_shell_segments(cmd: str) -> list[str]:
    """Split a shell command into top-level segments separated by &&, ||, &, ;, |, or newline."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(cmd)

    def _flush() -> None:
        seg = "".join(buf).strip()
        # Strip outer subshell / brace group delimiters like `(rm -rf ...)` or `{ rm -rf ...; }`
        while len(seg) >= 2 and ((seg[0] == "(" and seg[-1] == ")") or (seg[0] == "{" and seg[-1] == "}")):
            seg = seg[1:-1].strip()
        seg = seg.lstrip("({").rstrip(")}").strip()
        if seg:
            segments.append(seg)
        buf.clear()

    while i < n:
        ch = cmd[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if ch in (";", "\n"):
                _flush()
                i += 1
                continue
            if ch == "|":
                if i + 1 < n and cmd[i + 1] == "|":
                    _flush()
                    i += 2
                    continue
                _flush()
                i += 1
                continue
            if ch == "&":
                if i + 1 < n and cmd[i + 1] == "&":
                    _flush()
                    i += 2
                    continue
                prev_ch = cmd[i - 1] if i > 0 else ""
                next_ch = cmd[i + 1] if i + 1 < n else ""
                # Preserve fd redirections like 2>&1, >&2, &>, <&-
                if prev_ch in (">", "<") or next_ch == ">":
                    buf.append(ch)
                    i += 1
                    continue
                _flush()
                i += 1
                continue
        buf.append(ch)
        i += 1
    _flush()
    return segments


def _is_safe_tmp_target(path: str) -> bool:
    p = (path or "").strip()
    if not p or ".." in p or "$" in p or "`" in p or p in ("/tmp", "/tmp/", "/private/tmp", "/private/tmp/"):
        return False
    return bool(SAFE_TMP_TARGET_RE.match(p))


def _is_rm_rf_dangerous(args: list[str]) -> bool:
    has_r = False
    has_f = False
    targets: list[str] = []
    end_of_opts = False
    for tok in args:
        if not end_of_opts and tok == "--":
            end_of_opts = True
            continue
        if not end_of_opts and tok.startswith("--"):
            if tok == "--recursive":
                has_r = True
            elif tok == "--force":
                has_f = True
            continue
        if not end_of_opts and tok.startswith("-") and len(tok) > 1:
            flags = tok[1:]
            if "r" in flags or "R" in flags:
                has_r = True
            if "f" in flags:
                has_f = True
            continue
        targets.append(tok)

    if not (has_r and has_f):
        return False
    if not targets:
        return True
    return not all(_is_safe_tmp_target(t) for t in targets)


def _extract_ssh_remote_cmd(args: list[str]) -> str:
    idx = 0
    end_of_opts = False
    while idx < len(args):
        tok = args[idx]
        if not end_of_opts and tok == "--":
            end_of_opts = True
            idx += 1
            continue
        if not end_of_opts and tok in SSH_VALUE_FLAGS:
            idx += 2
            continue
        if not end_of_opts and tok.startswith("-") and len(tok) > 1:
            if tok[:2] in SSH_VALUE_FLAGS and len(tok) > 2:
                idx += 1
                continue
            idx += 1
            continue
        # First non-option token is destination host; everything after is remote command
        idx += 1
        return " ".join(args[idx:]).strip()
    return ""


def _is_segment_dangerous(seg: str, depth: int = 0) -> bool:
    if depth > 3 or not seg:
        return False
    try:
        tokens = shlex.split(seg, comments=True)
    except ValueError:
        tokens = seg.split()
    if not tokens:
        return False

    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            idx += 1
            continue
        if tok == "env":
            idx += 1
            while idx < len(tokens):
                et = tokens[idx]
                if et == "--":
                    idx += 1
                    break
                if et in ENV_VALUE_FLAGS:
                    idx += 2
                    continue
                if et.startswith("-") and len(et) > 1:
                    idx += 1
                    continue
                if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", et):
                    idx += 1
                    continue
                break
            continue
        if tok in SHELL_PREFIX_KEYWORDS:
            idx += 1
            continue
        break
    if idx >= len(tokens):
        return False

    exe = Path(tokens[idx]).name.lower()
    rest = tokens[idx + 1 :]

    if exe in ("sudo", "doas"):
        return True
    if exe in ("shutdown", "reboot", "halt", "poweroff"):
        return True
    if exe == "mkfs" or exe.startswith("mkfs."):
        return True
    if exe == "dd":
        return any(a.startswith("if=") or a.startswith("of=/dev/") for a in rest)
    if exe == "rm":
        return _is_rm_rf_dangerous(rest)
    if exe == "git" and rest:
        gi = 0
        while gi < len(rest) and rest[gi].startswith("-"):
            if rest[gi] in ("-C", "-c", "--git-dir", "--work-tree"):
                gi += 2
            else:
                gi += 1
        if gi < len(rest):
            sub = rest[gi]
            sub_args = rest[gi + 1 :]
            if sub == "push":
                for a in sub_args:
                    if a in ("--force", "--force-with-lease", "-f") or a.startswith("--force="):
                        return True
                    if a.startswith("-") and not a.startswith("--") and "f" in a[1:]:
                        return True
            elif sub == "reset" and "--hard" in sub_args:
                return True
            elif sub == "clean":
                for a in sub_args:
                    if a == "--force" or (a.startswith("-") and not a.startswith("--") and "f" in a[1:]):
                        return True
    if exe in ("sh", "bash", "zsh", "dash", "ksh") and len(rest) >= 2:
        for i, tok in enumerate(rest[:-1]):
            if tok == "--":
                break
            if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
                return is_hard_dangerous_cmd(rest[i + 1], _depth=depth + 1)
    if exe == "ssh" and rest:
        remote_cmd = _extract_ssh_remote_cmd(rest)
        if remote_cmd:
            return is_hard_dangerous_cmd(remote_cmd, _depth=depth + 1)
    return False


def is_hard_dangerous_cmd(cmd: str, _depth: int = 0) -> bool:
    """Structurally inspect shell commands for genuine destructive actions (zero heredoc/tmp false positives)."""
    if _depth > 3 or not (cmd or "").strip():
        return False
    stripped = strip_heredoc_bodies(cmd)
    for seg in split_shell_segments(stripped):
        if _is_segment_dangerous(seg, depth=_depth):
            return True
    return False


def is_sensitive_write_path(target: str) -> bool:
    if not target:
        return False
    try:
        t = Path(target).expanduser().resolve()
    except OSError:
        return False
    home = Path.home().resolve()
    if str(t).startswith("/etc/") or str(t).startswith("/private/etc/"):
        return True
    if t.parent == home and t.name in SENSITIVE_HOME_FILES:
        return True
    for d in SENSITIVE_HOME_DIRS:
        sd = (home / d).resolve()
        if t == sd or sd in t.parents:
            return True
    for rel_parts in SENSITIVE_RELATIVE_FILES:
        sf = home.joinpath(*rel_parts).resolve()
        if t == sf:
            return True
    # Protect agy-lark runtime scripts & config (~/.agy-lark) from self-modification in auto mode
    try:
        base_dir = common.BASE_DIR.resolve()
        if t == base_dir or base_dir in t.parents:
            return True
    except OSError:
        pass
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
        sensitive = is_sensitive_write_path(target)
        allowed_roots = list(workspace_paths) + [
            "/tmp",
            "/private/tmp",
            str(Path.home() / ".gemini" / "antigravity-cli" / "brain"),
            str(Path.home() / ".gemini" / "antigravity" / "brain"),
        ]
        if not sensitive and is_path_inside_roots(target, allowed_roots):
            return None
        parent_dir = str(Path(target).expanduser().parent)
        return {
            "tool_name": tool_name,
            "reason_tag": "敏感文件写入" if sensitive else "工作区外写文件",
            "command_preview": target,
            "summary": f"{tool_name} -> {Path(target).name}",
            "prefix_key": "" if sensitive else f"{tool_name}:{parent_dir}",
            "hard_danger": sensitive,
        }

    return None


def emit(obj: dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def _clean_env_text(text: str) -> str:
    return (text or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")


def can_show_desktop_dialog() -> bool:
    """Return True when running inside an active local macOS Aqua GUI session."""
    if sys.platform != "darwin":
        return False
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return False
    if not shutil.which("osascript"):
        return False
    try:
        res = subprocess.run(
            ["launchctl", "managername"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return res.returncode == 0 and res.stdout.strip() == "Aqua"
    except Exception:
        return False


def format_desktop_dialog(
    approval_id: str,
    project_name: str,
    tool_name: str,
    reason_tag: str,
    command_preview: str,
    cwd: str,
    summary: str = "",
    prefix_key: str = "",
    allow_always: bool = True,
) -> tuple[str, str]:
    title = _clean_env_text(f"Antigravity 审批 #{approval_id} · {project_name}")[:100]

    preview = _clean_env_text(command_preview).strip()
    preview_lines = preview.splitlines()
    if len(preview_lines) > 10:
        preview = "\n".join(preview_lines[:10]) + "\n... (已截断)"
    if len(preview) > 480:
        preview = preview[:480] + "\n... (已截断)"

    lines = [f"项目：{project_name}", f"工具：{tool_name}（{reason_tag}）"]
    if summary:
        lines.append(f"摘要：{_clean_env_text(summary)[:120]}")
    if cwd:
        lines.append(f"目录：{_clean_env_text(cwd)[:140]}")
    lines.append("")
    lines.append(preview or "(无命令预览)")
    lines.append("")
    if allow_always and prefix_key:
        lines.append(f"同类免问前缀：{prefix_key}")
    lines.append(f"也可在飞书卡片或终端 `agy-lark approve {approval_id} y|n` 处理。")
    body = _clean_env_text("\n".join(lines))
    return title, body


def spawn_desktop_dialog(
    *,
    approval_id: str,
    project_name: str,
    tool_name: str,
    reason_tag: str,
    command_preview: str,
    cwd: str,
    summary: str = "",
    prefix_key: str = "",
    allow_always: bool = True,
    timeout_sec: int = 285,
) -> Optional[subprocess.Popen[str]]:
    """Launch a non-blocking macOS approval dialog via osascript `on run argv` (UTF-8 & injection safe)."""
    title, body = format_desktop_dialog(
        approval_id=approval_id,
        project_name=project_name,
        tool_name=tool_name,
        reason_tag=reason_tag,
        command_preview=command_preview,
        cwd=cwd,
        summary=summary,
        prefix_key=prefix_key,
        allow_always=allow_always,
    )
    allow_always_str = "1" if (allow_always and prefix_key) else "0"
    timeout_str = str(max(1, int(timeout_sec)))
    try:
        return subprocess.Popen(
            [
                "osascript",
                "-e",
                MACOS_APPROVAL_APPLESCRIPT,
                "--",
                title,
                body,
                allow_always_str,
                timeout_str,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=common.build_env(),
        )
    except Exception as exc:
        logger.warning("failed spawning macOS desktop dialog for %s: %s", approval_id, exc)
        return None


def read_desktop_dialog_result(proc: subprocess.Popen[str]) -> Optional[str]:
    """Read exited osascript dialog output. Returns APPROVE/ALWAYS/DENY/GAVE_UP or None on error."""
    try:
        stdout, stderr = proc.communicate(timeout=1)
    except Exception as exc:
        logger.warning("failed reading desktop dialog output: %s", exc)
        return None
    out = (stdout or "").strip()
    if proc.returncode == 0 and out in ("APPROVE", "ALWAYS", "DENY", "GAVE_UP"):
        return out
    logger.warning(
        "desktop dialog exited rc=%s stdout=%r stderr=%r",
        proc.returncode,
        out[:120],
        (stderr or "").strip()[:200],
    )
    return None


def terminate_desktop_dialog(proc: Optional[subprocess.Popen[str]]) -> None:
    """Dismiss a still-open macOS approval dialog cleanly and close its pipes."""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except Exception:
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
    except Exception:
        pass
    finally:
        for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass


def _emit_resolution(status: str, approval_id: str, source_label: str) -> None:
    if status == "approved":
        emit({"decision": "allow", "reason": f"Approved via {source_label} (#{approval_id})"})
    elif status == "always":
        emit({"decision": "allow", "reason": f"Always-approved via {source_label} (#{approval_id})"})
    else:
        emit({"decision": "deny", "reason": f"Denied via {source_label} (#{approval_id})"})


def main() -> None:
    try:
        raw_in = sys.stdin.read()
        payload = json.loads(raw_in) if raw_in.strip() else {}
    except Exception as exc:
        logger.warning("invalid stdin payload: %s", exc)
        emit({})
        return

    desktop_proc: Optional[subprocess.Popen[str]] = None
    prev_sigterm = None
    prev_sigint = None

    def _cleanup_signal(_signum: int, _frame: Any) -> None:
        terminate_desktop_dialog(desktop_proc)
        raise SystemExit(0)

    try:
        # Headless bridge runs already run with user's chosen permission mode
        if os.environ.get("AGY_LARK_BRIDGE") == "1":
            emit({})
            return

        # Opportunistically register live Antigravity LS endpoint for instant Feishu injection
        try:
            _conv_id = payload.get("conversationId", "") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
            _ws = payload.get("workspacePaths") or []
            _cwd = payload.get("cwd") or (_ws[0] if _ws else "")
            if _conv_id:
                common.record_live_endpoint_from_env(_conv_id, _cwd)
        except Exception:
            pass

        cfg = common.load_config()
        approve_mode = common.get_approve_mode(cfg)
        if approve_mode == "off":
            emit({})
            return

        req = inspect_tool_call(payload)
        if not req:
            emit({})
            return

        if approve_mode == "local":
            logger.info("local approval mode -> delegating %s to terminal", req["tool_name"])
            emit({"decision": "ask", "reason": "Local approval mode (/approve local)"})
            return

        hard_danger = bool(req["hard_danger"])
        prefix_key = req["prefix_key"]

        # Mode: auto -> auto-approve non-dangerous commands without bothering desktop or Feishu
        if approve_mode == "auto" and not hard_danger:
            logger.info("auto-approved (%s): %s", req["reason_tag"], req["command_preview"][:100])
            emit({"decision": "allow", "reason": "Auto-approved by agy-lark (/approve auto)"})
            return

        # Previously always-approved prefix
        if not hard_danger and prefix_key and common.is_prefix_approved(prefix_key):
            logger.info("prefix-approved (%s): %s", prefix_key, req["command_preview"][:100])
            emit({"decision": "allow", "reason": f"Approved prefix: {prefix_key}"})
            return

        open_id = (cfg.get("notify_open_id") or "").strip()
        use_desktop = (
            approve_mode in ("dual", "auto")
            and bool(cfg.get("desktop_approval", True))
            and can_show_desktop_dialog()
        )
        if not open_id and not use_desktop:
            emit({})
            return

        conv_id = payload.get("conversationId", "")
        workspace_paths = payload.get("workspacePaths") or []
        cwd = payload.get("cwd") or (workspace_paths[0] if workspace_paths else "")
        project_name = common.project_name_for_cwd(cfg, cwd)
        approval_id = common.next_approval_id()
        timeout_sec = max(0.1, float(cfg.get("approval_timeout_sec", 285)))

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

        # Install signal handlers before spawning desktop dialog so Ctrl-C / SIGTERM cleans it up
        try:
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            prev_sigint = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGTERM, _cleanup_signal)
            signal.signal(signal.SIGINT, _cleanup_signal)
        except Exception:
            prev_sigterm = None
            prev_sigint = None

        if use_desktop:
            desktop_proc = spawn_desktop_dialog(
                approval_id=approval_id,
                project_name=project_name,
                tool_name=req["tool_name"],
                reason_tag=req["reason_tag"],
                command_preview=req["command_preview"],
                cwd=cwd,
                summary=req["summary"],
                prefix_key=prefix_key,
                allow_always=not hard_danger,
                timeout_sec=timeout_sec,
            )

        msg_id: Optional[str] = None
        if open_id:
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
                dual_channel=desktop_proc is not None,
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
            if msg_id:
                common.set_approval_message_id(approval_id, msg_id)

        if not msg_id and desktop_proc is None:
            logger.warning("no approval channel available for %s; falling back to terminal", approval_id)
            common.resolve_approval(approval_id, "expired", "send_failed")
            emit({"decision": "ask", "reason": "Failed to send Feishu approval; use terminal"})
            return

        logger.info(
            "waiting approval id=%s mode=%s desktop=%s msg_id=%s tool=%s cmd=%s",
            approval_id,
            approve_mode,
            desktop_proc is not None,
            msg_id or "-",
            req["tool_name"],
            req["command_preview"][:100],
        )

        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            # 1. Check if macOS desktop dialog finished first
            if desktop_proc is not None and desktop_proc.poll() is not None:
                res = read_desktop_dialog_result(desktop_proc)
                desktop_proc = None
                if res in ("APPROVE", "ALWAYS", "DENY"):
                    op = {"APPROVE": "approve", "ALWAYS": "always", "DENY": "deny"}[res]
                    won, updated_row, _ = common.apply_approval_decision(
                        approval_id, op, decided_by="local_desktop"
                    )
                    if won and updated_row:
                        logger.info(
                            "approval %s -> %s (local desktop)", approval_id, updated_row["status"]
                        )
                        common.sync_resolved_approval_to_feishu(
                            cfg, updated_row, timeout=6, logger=logger
                        )
                        _emit_resolution(updated_row["status"], approval_id, "local desktop")
                        return
                elif not msg_id:
                    reason_code = "timeout" if res == "GAVE_UP" else "desktop_failed"
                    common.resolve_approval(approval_id, "expired", reason_code)
                    logger.info(
                        "approval %s desktop ended (%s) with no Feishu channel; falling back to terminal",
                        approval_id,
                        reason_code,
                    )
                    emit(
                        {
                            "decision": "ask",
                            "reason": f"Desktop approval #{approval_id} unavailable; use terminal",
                        }
                    )
                    return

            # 2. Check if Feishu or local CLI resolved the approval in state.db
            row = common.get_approval(approval_id)
            if not row:
                break
            st = row["status"]
            if st in ("approved", "always", "denied"):
                terminate_desktop_dialog(desktop_proc)
                desktop_proc = None
                decided_by = row.get("decided_by") or ""
                if decided_by == "local_desktop":
                    src = "local desktop"
                elif decided_by == "local_cli":
                    src = "local CLI"
                else:
                    src = "Feishu"
                logger.info("approval %s -> %s (%s)", approval_id, st, src)
                _emit_resolution(st, approval_id, src)
                return

            time.sleep(POLL_INTERVAL_SEC)

        terminate_desktop_dialog(desktop_proc)
        desktop_proc = None
        if common.resolve_approval(approval_id, "expired", "timeout"):
            expired_row = common.get_approval(approval_id)
            if expired_row:
                common.sync_resolved_approval_to_feishu(
                    cfg, expired_row, reply_fallback=False, timeout=5, logger=logger
                )
        logger.info("approval %s timed out after %ds; falling back to terminal", approval_id, timeout_sec)
        emit({"decision": "ask", "reason": f"Approval #{approval_id} timed out"})
    except SystemExit:
        raise
    except Exception as exc:
        logger.exception("pre_tool_hook error: %s", exc)
        emit({})
    finally:
        terminate_desktop_dialog(desktop_proc)
        try:
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
        except Exception:
            pass


if __name__ == "__main__":
    main()
