#!/usr/bin/env python3
"""Shared config, SQLite state, project resolution, approval cards, and Lark CLI helpers."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

BASE_DIR = Path(os.environ.get("AGY_LARK_HOME", str(Path.home() / ".agy-lark"))).expanduser()
CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "state.db"
LOG_DIR = BASE_DIR / "logs"

DEFAULT_PATH_ENV = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def ensure_dirs() -> None:
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(BASE_DIR, 0o700)
    except OSError:
        pass
    LOG_DIR.mkdir(parents=True, exist_ok=True)


def setup_logger(name: str, filename: str) -> logging.Logger:
    ensure_dirs()
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    handler = logging.FileHandler(LOG_DIR / filename, encoding="utf-8")
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return logger


def build_env(extra: Optional[dict[str, str]] = None, strip_proxy: bool = False) -> dict[str, str]:
    env = os.environ.copy()
    if strip_proxy:
        for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
            env.pop(k, None)
    cur_path = env.get("PATH", "")
    parts = [p for p in DEFAULT_PATH_ENV.split(":") if p not in cur_path.split(":")]
    env["PATH"] = ":".join(parts + ([cur_path] if cur_path else []))
    env.setdefault("HOME", str(Path.home()))
    env.setdefault("LANG", "en_US.UTF-8")
    if extra:
        env.update(extra)
    return env


def load_config() -> dict[str, Any]:
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg: dict[str, Any]) -> None:
    ensure_dirs()
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(CONFIG_PATH)


_DB_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[str] = set()

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS conversations (
    conv_id TEXT PRIMARY KEY,
    short_id TEXT NOT NULL,
    project_name TEXT NOT NULL,
    cwd TEXT NOT NULL,
    last_prompt TEXT DEFAULT '',
    last_summary TEXT DEFAULT '',
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conv_updated ON conversations(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_conv_short ON conversations(short_id);

CREATE TABLE IF NOT EXISTS message_map (
    message_id TEXT PRIMARY KEY,
    conv_id TEXT NOT NULL,
    project_name TEXT NOT NULL,
    cwd TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS processed_messages (
    message_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    conv_id TEXT DEFAULT '',
    project_name TEXT NOT NULL,
    cwd TEXT DEFAULT '',
    tool_name TEXT NOT NULL,
    prefix_key TEXT NOT NULL,
    summary TEXT DEFAULT '',
    command_preview TEXT DEFAULT '',
    reason_tag TEXT DEFAULT '',
    message_id TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    decided_by TEXT DEFAULT '',
    created_at REAL NOT NULL,
    decided_at REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_approvals_msg ON approvals(message_id);

CREATE TABLE IF NOT EXISTS approved_prefixes (
    prefix_key TEXT PRIMARY KEY,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS live_endpoints (
    conv_id TEXT PRIMARY KEY,
    ls_address TEXT NOT NULL,
    csrf_token TEXT NOT NULL,
    agentapi_bin TEXT DEFAULT '',
    cwd TEXT DEFAULT '',
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_live_ep_updated ON live_endpoints(updated_at DESC);
"""


def _ensure_db_initialized(db_key: str) -> None:
    with _DB_INIT_LOCK:
        if db_key in _INITIALIZED_DBS and Path(db_key).is_file():
            return
        last_exc: Optional[Exception] = None
        for attempt in range(5):
            conn = sqlite3.connect(db_key, timeout=10.0)
            try:
                conn.execute("PRAGMA busy_timeout=5000;")
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.executescript(_SCHEMA_SQL)
                conn.commit()
                for suffix in ("", "-wal", "-shm"):
                    p = db_key + suffix
                    if os.path.exists(p):
                        try:
                            os.chmod(p, 0o600)
                        except OSError:
                            pass
                _INITIALIZED_DBS.add(db_key)
                return
            except sqlite3.OperationalError as exc:
                last_exc = exc
                if "locked" in str(exc).lower() and attempt < 4:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
            finally:
                conn.close()
        if last_exc:
            raise last_exc


def get_db() -> sqlite3.Connection:
    ensure_dirs()
    db_key = str(DB_PATH)
    _ensure_db_initialized(db_key)
    conn = sqlite3.connect(db_key, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def kv_get(key: str, default: Optional[str] = None) -> Optional[str]:
    with get_db() as conn:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def kv_set(key: str, value: str) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def short_id(conv_id: str) -> str:
    return (conv_id or "")[:6]


def record_conversation(
    conv_id: str,
    project_name: str,
    cwd: str,
    last_prompt: str = "",
    last_summary: str = "",
) -> None:
    if not conv_id:
        return
    now = time.time()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO conversations(conv_id, short_id, project_name, cwd, last_prompt, last_summary, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(conv_id) DO UPDATE SET
                project_name = excluded.project_name,
                cwd = excluded.cwd,
                last_prompt = CASE WHEN excluded.last_prompt != '' THEN excluded.last_prompt ELSE conversations.last_prompt END,
                last_summary = CASE WHEN excluded.last_summary != '' THEN excluded.last_summary ELSE conversations.last_summary END,
                updated_at = excluded.updated_at
            """,
            (
                conv_id,
                short_id(conv_id),
                project_name,
                cwd,
                last_prompt[:200],
                last_summary[:300],
                now,
            ),
        )


def record_message_map(message_id: str, conv_id: str, project_name: str, cwd: str) -> None:
    if not message_id or not conv_id:
        return
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO message_map(message_id, conv_id, project_name, cwd, created_at)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                conv_id = excluded.conv_id,
                project_name = excluded.project_name,
                cwd = excluded.cwd
            """,
            (message_id, conv_id, project_name, cwd, time.time()),
        )


def lookup_message_map(message_id: str) -> Optional[dict[str, str]]:
    if not message_id:
        return None
    with get_db() as conn:
        row = conn.execute(
            "SELECT conv_id, project_name, cwd FROM message_map WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        return dict(row) if row else None


def mark_processed(message_id: str) -> bool:
    """Return True if newly marked, False if already processed."""
    with get_db() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO processed_messages(message_id, created_at) VALUES(?, ?)",
            (message_id, time.time()),
        )
        return cur.rowcount > 0


# ---------- Remote approval helpers ----------


VALID_APPROVE_MODES = ("dual", "feishu", "local", "auto", "off")
APPROVE_MODE_ALIASES = {"feishu_only": "feishu"}


def normalize_approve_mode(raw: Optional[str]) -> Optional[str]:
    val = (raw or "").strip().lower()
    if not val:
        return None
    val = APPROVE_MODE_ALIASES.get(val, val)
    return val if val in VALID_APPROVE_MODES else None


def get_approve_mode(cfg: dict[str, Any]) -> str:
    """Resolve effective approval mode.

    Default is 'auto' (auto-approve routine BypassSandbox / non-sensitive writes,
    while still gating genuine hard-danger commands & sensitive files via dual channel).
    Explicit kv override or explicit config values ('dual', 'feishu_only', 'local', 'off') are honored.
    """
    explicit = normalize_approve_mode(kv_get("approve_mode"))
    if explicit:
        return explicit
    raw_default = (cfg.get("default_approve_mode") or "auto").strip().lower()
    if raw_default == "feishu_only":
        return "feishu"
    if raw_default == "feishu":
        return "dual"
    return normalize_approve_mode(raw_default) or "auto"


def next_approval_id() -> str:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM kv WHERE key = 'approval_seq'").fetchone()
        seq = int(row["value"]) + 1 if row else 1
        conn.execute(
            "INSERT INTO kv(key, value) VALUES('approval_seq', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(seq),),
        )
        return f"A{seq}"


def create_approval(
    approval_id: str,
    conv_id: str,
    project_name: str,
    cwd: str,
    tool_name: str,
    prefix_key: str,
    summary: str,
    command_preview: str,
    reason_tag: str,
) -> None:
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO approvals(
                approval_id, conv_id, project_name, cwd, tool_name, prefix_key,
                summary, command_preview, reason_tag, status, created_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                approval_id,
                conv_id,
                project_name,
                cwd,
                tool_name,
                prefix_key,
                summary[:200],
                command_preview[:1200],
                reason_tag,
                time.time(),
            ),
        )


def set_approval_message_id(approval_id: str, message_id: str) -> None:
    if not message_id:
        return
    with get_db() as conn:
        conn.execute(
            "UPDATE approvals SET message_id = ? WHERE approval_id = ?",
            (message_id, approval_id),
        )


def get_approval(approval_id: str) -> Optional[dict[str, Any]]:
    aid = approval_id.strip().lstrip("#").upper()
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM approvals WHERE upper(approval_id) = ?", (aid,)
        ).fetchone()
        return dict(row) if row else None


def find_approval_by_message_id(message_id: str) -> Optional[dict[str, Any]]:
    if not message_id:
        return None
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM approvals WHERE message_id = ? ORDER BY created_at DESC LIMIT 1",
            (message_id,),
        ).fetchone()
        return dict(row) if row else None


def list_pending_approvals(max_age_sec: int = 360) -> list[dict[str, Any]]:
    cutoff = time.time() - max_age_sec
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM approvals WHERE status = 'pending' AND created_at >= ? ORDER BY created_at DESC",
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]


def resolve_approval(approval_id: str, status: str, decided_by: str = "") -> bool:
    """Atomically resolve a pending approval. Returns True if transitioned from pending."""
    aid = approval_id.strip().lstrip("#").upper()
    with get_db() as conn:
        cur = conn.execute(
            """
            UPDATE approvals
            SET status = ?, decided_by = ?, decided_at = ?
            WHERE upper(approval_id) = ? AND status = 'pending'
            """,
            (status, decided_by, time.time(), aid),
        )
        return cur.rowcount > 0


def is_prefix_approved(prefix_key: str) -> bool:
    if not prefix_key:
        return False
    with get_db() as conn:
        row = conn.execute(
            "SELECT 1 FROM approved_prefixes WHERE prefix_key = ?", (prefix_key,)
        ).fetchone()
        return row is not None


def add_approved_prefix(prefix_key: str) -> None:
    if not prefix_key:
        return
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO approved_prefixes(prefix_key, created_at) VALUES(?, ?)",
            (prefix_key, time.time()),
        )


def remove_approved_prefix(prefix_key: str) -> bool:
    with get_db() as conn:
        cur = conn.execute(
            "DELETE FROM approved_prefixes WHERE prefix_key = ?", (prefix_key,)
        )
        return cur.rowcount > 0


def clear_approved_prefixes() -> int:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM approved_prefixes")
        return cur.rowcount


def list_approved_prefixes() -> list[str]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT prefix_key FROM approved_prefixes ORDER BY created_at DESC"
        ).fetchall()
        return [r["prefix_key"] for r in rows]


def _decided_by_label(decided_by: str) -> str:
    if decided_by == "local_desktop":
        return "本地桌面"
    if decided_by == "local_cli":
        return "本地终端"
    return ""


def format_approval_status_text(row: dict[str, Any]) -> str:
    aid = row.get("approval_id", "")
    project_name = row.get("project_name", "")
    status = row.get("status", "")
    prefix_key = row.get("prefix_key") or ""
    src = _decided_by_label(row.get("decided_by") or "")
    where = f"在{src}" if src else ""

    if status == "approved":
        return f"✅ 已{where}批准 `#{aid}`（{project_name}）"
    if status == "always":
        if prefix_key:
            return f"🔓 已{where}批准 `#{aid}`，并将 `{prefix_key}` 加入同类免审批白名单"
        return f"✅ 已{where}批准 `#{aid}`（{project_name}）"
    if status == "denied":
        return f"❌ 已{where}拒绝 `#{aid}`（{project_name}）"
    if status == "expired":
        return f"⏱️ 审批 `#{aid}` 已超时（{project_name}）"
    return f"审批 `#{aid}` 状态：`{status}`"


def apply_approval_decision(
    approval_id: str,
    op: str,
    decided_by: str,
) -> tuple[bool, Optional[dict[str, Any]], str]:
    """Atomically apply approve/always/deny to a pending approval across any channel."""
    row = get_approval(approval_id)
    if not row:
        return False, None, f"未找到审批编号 `#{approval_id}`。"
    if row["status"] != "pending":
        return False, row, f"审批 `#{row['approval_id']}` 已处理过（状态：`{row['status']}`）。"

    prefix_key = row.get("prefix_key") or ""
    if op == "approve":
        status = "approved"
    elif op == "always":
        status = "always" if prefix_key else "approved"
    else:
        status = "denied"

    ok = resolve_approval(row["approval_id"], status, decided_by=decided_by)
    if not ok:
        latest = get_approval(row["approval_id"]) or row
        return False, latest, f"审批 `#{row['approval_id']}` 已被其他操作处理。"

    if status == "always" and prefix_key:
        add_approved_prefix(prefix_key)

    updated_row = get_approval(row["approval_id"]) or row
    if op == "always" and not prefix_key:
        src = _decided_by_label(decided_by)
        where = f"在{src}" if src else ""
        msg = f"✅ 已{where}批准 `#{row['approval_id']}`（高危命令不加入白名单，仅放行本次）"
    else:
        msg = format_approval_status_text(updated_row)
    return True, updated_row, msg


def build_approval_card(
    approval_id: str,
    project_name: str,
    conv_id: str,
    tool_name: str,
    reason_tag: str,
    command_preview: str,
    cwd: str,
    summary: str = "",
    resolved_status: Optional[str] = None,
    prefix_key: str = "",
    allow_always: bool = True,
    decided_by: str = "",
    dual_channel: bool = False,
) -> dict[str, Any]:
    sid = short_id(conv_id) or "local"
    preview = (command_preview or "").strip()
    if len(preview) > 650:
        preview = preview[:650] + "\n... (已截断)"
    # Escape triple backticks inside preview
    safe_preview = preview.replace("```", "'''")

    info_lines = [f"**工具**：`{tool_name}`（{reason_tag}）"]
    if summary:
        info_lines.append(f"**摘要**：{summary}")
    if cwd:
        info_lines.append(f"**目录**：`{cwd}`")
    info_lines.append(f"```bash\n{safe_preview}\n```")
    body_md = "\n".join(info_lines)

    src = _decided_by_label(decided_by)
    where = f"在{src}" if src else ""

    if resolved_status == "approved":
        template = "green"
        title = f"✅ [{project_name} · #{sid}] 已{where}批准 #{approval_id}"
        footer_md = f"<font color='green'>已{where}放行本次执行</font>"
        buttons = []
    elif resolved_status == "always":
        template = "blue"
        title = f"🔓 [{project_name} · #{sid}] 已{where}批准并记住 #{approval_id}"
        footer_md = f"<font color='blue'>已{where}放行并将 `{prefix_key}` 加入同类免审批白名单</font>"
        buttons = []
    elif resolved_status == "denied":
        template = "red"
        title = f"❌ [{project_name} · #{sid}] 已{where}拒绝 #{approval_id}"
        footer_md = f"<font color='red'>已{where}拦截本次执行</font>"
        buttons = []
    elif resolved_status == "expired":
        template = "grey"
        title = f"⏱️ [{project_name} · #{sid}] 审批已超时 #{approval_id}"
        footer_md = "<font color='grey'>已回退至终端弹窗</font>"
        buttons = []
    else:
        template = "orange"
        title = f"🔐 [{project_name} · #{sid}] 需要审批 #{approval_id}"
        cols = [
            {
                "tag": "column",
                "width": "auto",
                "elements": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "✅ 允许本次"},
                        "type": "primary",
                        "behaviors": [
                            {"type": "callback", "value": {"op": "approve", "id": approval_id}}
                        ],
                    }
                ],
            }
        ]
        if allow_always and prefix_key:
            cols.append(
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "🔓 同类免问"},
                            "type": "default",
                            "behaviors": [
                                {"type": "callback", "value": {"op": "always", "id": approval_id}}
                            ],
                        }
                    ],
                }
            )
        cols.append(
            {
                "tag": "column",
                "width": "auto",
                "elements": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "❌ 拒绝"},
                        "type": "danger",
                        "behaviors": [
                            {"type": "callback", "value": {"op": "deny", "id": approval_id}}
                        ],
                    }
                ],
            }
        )
        buttons = [
            {
                "tag": "column_set",
                "flex_mode": "none",
                "horizontal_spacing": "8px",
                "columns": cols,
            }
        ]
        hint_always = " / `ya`（同类免问）" if (allow_always and prefix_key) else ""
        dual_hint = "；也可直接在 Mac 桌面弹窗或 `agy-lark approve` 处理" if dual_channel else ""
        footer_md = (
            f"<font color='grey'>点按钮或直接回复 `y`（允许）{hint_always} / `n`（拒绝）"
            f"{dual_hint}；5 分钟未响应自动回退终端</font>"
        )

    elements: list[dict[str, Any]] = [{"tag": "markdown", "content": body_md}]
    elements.extend(buttons)
    elements.append({"tag": "markdown", "content": footer_md})

    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": title},
        },
        "body": {"elements": elements},
    }


def find_conv_by_prefix(prefix: str) -> Optional[dict[str, Any]]:
    prefix = prefix.strip().lstrip("#").lower()
    if not prefix:
        return None
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM conversations WHERE lower(conv_id) LIKE ? ORDER BY updated_at DESC LIMIT 1",
            (prefix + "%",),
        ).fetchone()
        return dict(row) if row else None


def latest_conv_for_cwd(cwd: str) -> Optional[dict[str, Any]]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM conversations WHERE cwd = ? ORDER BY updated_at DESC LIMIT 1",
            (cwd,),
        ).fetchone()
        return dict(row) if row else None


def list_recent_conversations(limit: int = 10) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM conversations ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def discover_projects(cfg: dict[str, Any]) -> dict[str, str]:
    """Return merged dict of {alias_lower: abs_path} from config + git repos under scan roots."""
    projects: dict[str, str] = {}
    for name, path in (cfg.get("projects") or {}).items():
        p = Path(path).expanduser()
        if p.is_dir():
            projects[name.lower()] = str(p.resolve())

    known_paths = set(projects.values())
    for root in cfg.get("project_scan_roots") or []:
        root_path = Path(root).expanduser()
        if not root_path.is_dir():
            continue
        try:
            for child in sorted(root_path.iterdir()):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                resolved = str(child.resolve())
                if resolved in known_paths:
                    continue
                if (child / ".git").exists():
                    key = child.name.lower()
                    if key not in projects:
                        projects[key] = resolved
                        known_paths.add(resolved)
        except OSError:
            continue
    return projects


def resolve_project(cfg: dict[str, Any], target: str) -> Optional[tuple[str, str]]:
    """Resolve an alias or filesystem path to (project_name, abs_path)."""
    raw = target.strip()
    if not raw:
        return None

    for name, path in (cfg.get("projects") or {}).items():
        if name.lower() == raw.lower():
            p = Path(path).expanduser()
            if p.is_dir():
                return name, str(p.resolve())

    discovered = discover_projects(cfg)
    if raw.lower() in discovered:
        resolved = discovered[raw.lower()]
        return Path(resolved).name, resolved

    candidate = Path(raw).expanduser()
    if candidate.is_dir():
        resolved = str(candidate.resolve())
        return project_name_for_cwd(cfg, resolved), resolved

    for root in cfg.get("project_scan_roots") or []:
        sub = Path(root).expanduser() / raw
        if sub.is_dir():
            resolved = str(sub.resolve())
            return project_name_for_cwd(cfg, resolved), resolved

    return None


def project_name_for_cwd(cfg: dict[str, Any], cwd: str) -> str:
    if not cwd:
        return "workspace"
    try:
        resolved = str(Path(cwd).expanduser().resolve())
    except OSError:
        resolved = cwd
    for name, path in (cfg.get("projects") or {}).items():
        try:
            if str(Path(path).expanduser().resolve()) == resolved:
                return name
        except OSError:
            continue
    return Path(resolved).name or resolved


def get_active_project(cfg: dict[str, Any]) -> tuple[str, str]:
    saved_cwd = kv_get("active_cwd")
    saved_name = kv_get("active_project")
    if saved_cwd and Path(saved_cwd).is_dir():
        return saved_name or project_name_for_cwd(cfg, saved_cwd), saved_cwd

    default_name = cfg.get("default_project", "")
    if default_name:
        resolved = resolve_project(cfg, default_name)
        if resolved:
            return resolved

    discovered = discover_projects(cfg)
    if discovered:
        first_name, first_path = next(iter(discovered.items()))
        return first_name, first_path

    return "home", str(Path.home())


def clean_markdown_for_lark(text: str, max_chars: int = 3600, footer: str = "") -> str:
    text = (text or "").strip()
    text = re.sub(r"\[([^\]]+)\]\(file://[^)]+\)", r"`\1`", text)
    text = re.sub(r"\n{3,}", "\n\n", text)

    budget = max_chars - len(footer) - 60
    if len(text) > budget:
        text = text[: max(budget, 400)].rstrip() + "\n\n…（输出较长已截断，完整记录在本地会话中）"
    if footer:
        return f"{text}\n\n{footer}"
    return text


def _parse_lark_message_id(stdout: str) -> Optional[str]:
    if not stdout:
        return None
    try:
        data = json.loads(stdout)
        return (data.get("data") or {}).get("message_id")
    except Exception:
        m = re.search(r'"message_id"\s*:\s*"(om_[^"]+)"', stdout)
        return m.group(1) if m else None


def send_lark_dm(
    cfg: dict[str, Any],
    open_id: str,
    markdown_text: str,
    timeout: int = 15,
    logger: Optional[logging.Logger] = None,
) -> Optional[str]:
    lark_bin = cfg.get("lark_bin", "lark-cli")
    cmd = [
        lark_bin,
        "im",
        "+messages-send",
        "--as",
        "bot",
        "--user-id",
        open_id,
        "--markdown",
        "-",
    ]
    res = subprocess.run(
        cmd,
        input=markdown_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        env=build_env(strip_proxy=True),
    )
    if res.returncode == 0:
        return _parse_lark_message_id(res.stdout)
    if logger:
        logger.warning("markdown send failed (%s): %s; falling back to plain text", res.returncode, res.stderr[:300])

    cmd_txt = [
        lark_bin,
        "im",
        "+messages-send",
        "--as",
        "bot",
        "--user-id",
        open_id,
        "--text",
        "-",
    ]
    res2 = subprocess.run(
        cmd_txt,
        input=markdown_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        env=build_env(strip_proxy=True),
    )
    if res2.returncode == 0:
        return _parse_lark_message_id(res2.stdout)
    if logger:
        logger.error("plain text send failed (%s): %s %s", res2.returncode, res2.stdout[:200], res2.stderr[:200])
    return None


def send_lark_card(
    cfg: dict[str, Any],
    open_id: str,
    card_dict: dict[str, Any],
    fallback_md: str = "",
    timeout: int = 15,
    logger: Optional[logging.Logger] = None,
) -> Optional[str]:
    lark_bin = cfg.get("lark_bin", "lark-cli")
    cmd = [
        lark_bin,
        "im",
        "+messages-send",
        "--as",
        "bot",
        "--user-id",
        open_id,
        "--msg-type",
        "interactive",
        "--content",
        "-",
    ]
    res = subprocess.run(
        cmd,
        input=json.dumps(card_dict, ensure_ascii=False),
        text=True,
        capture_output=True,
        timeout=timeout,
        env=build_env(strip_proxy=True),
    )
    if res.returncode == 0:
        return _parse_lark_message_id(res.stdout)
    if logger:
        logger.warning("interactive card send failed (%s): %s %s", res.returncode, res.stdout[:200], res.stderr[:200])
    if fallback_md:
        return send_lark_dm(cfg, open_id, fallback_md, timeout=timeout, logger=logger)
    return None


def _lark_api_ok(
    res: subprocess.CompletedProcess[str],
    op_name: str,
    logger: Optional[logging.Logger] = None,
) -> bool:
    if res.returncode != 0:
        if logger:
            logger.warning(
                "%s failed (%s): %s %s",
                op_name,
                res.returncode,
                res.stdout[:200],
                res.stderr[:200],
            )
        return False
    out = (res.stdout or "").strip()
    if out.startswith("{"):
        try:
            data = json.loads(out)
            if isinstance(data, dict) and (data.get("code", 0) != 0 or data.get("ok") is False):
                if logger:
                    logger.warning(
                        "%s API error (code=%s): %s",
                        op_name,
                        data.get("code"),
                        out[:200],
                    )
                return False
        except json.JSONDecodeError:
            pass
    return True


def update_lark_card_by_token(
    cfg: dict[str, Any],
    token: str,
    card_dict: dict[str, Any],
    timeout: int = 12,
    logger: Optional[logging.Logger] = None,
) -> bool:
    if not token:
        return False
    lark_bin = cfg.get("lark_bin", "lark-cli")
    payload = {"token": token, "card": card_dict}
    cmd = [
        lark_bin,
        "api",
        "POST",
        "/open-apis/interactive/v1/card/update",
        "--as",
        "bot",
        "--data",
        "-",
    ]
    res = subprocess.run(
        cmd,
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        capture_output=True,
        timeout=timeout,
        env=build_env(strip_proxy=True),
    )
    return _lark_api_ok(res, "card update", logger=logger)


def reply_lark_msg(
    cfg: dict[str, Any],
    message_id: str,
    markdown_text: str,
    fallback_open_id: Optional[str] = None,
    timeout: int = 15,
    logger: Optional[logging.Logger] = None,
) -> Optional[str]:
    lark_bin = cfg.get("lark_bin", "lark-cli")
    cmd = [
        lark_bin,
        "im",
        "+messages-reply",
        "--as",
        "bot",
        "--message-id",
        message_id,
        "--markdown",
        "-",
    ]
    res = subprocess.run(
        cmd,
        input=markdown_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        env=build_env(strip_proxy=True),
    )
    if res.returncode == 0:
        return _parse_lark_message_id(res.stdout)
    if logger:
        logger.warning("markdown reply failed (%s): %s; trying plain text reply", res.returncode, res.stderr[:300])

    cmd_txt = [
        lark_bin,
        "im",
        "+messages-reply",
        "--as",
        "bot",
        "--message-id",
        message_id,
        "--text",
        "-",
    ]
    res2 = subprocess.run(
        cmd_txt,
        input=markdown_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        env=build_env(strip_proxy=True),
    )
    if res2.returncode == 0:
        return _parse_lark_message_id(res2.stdout)

    if fallback_open_id:
        return send_lark_dm(cfg, fallback_open_id, markdown_text, timeout=timeout, logger=logger)
    return None


def update_lark_card_by_message_id(
    cfg: dict[str, Any],
    message_id: str,
    card_dict: dict[str, Any],
    timeout: int = 8,
    logger: Optional[logging.Logger] = None,
) -> bool:
    if not message_id:
        return False
    lark_bin = cfg.get("lark_bin", "lark-cli")
    payload = {"content": json.dumps(card_dict, ensure_ascii=False)}
    cmd = [
        lark_bin,
        "api",
        "PATCH",
        f"/open-apis/im/v1/messages/{message_id}",
        "--as",
        "bot",
        "--data",
        "-",
    ]
    try:
        res = subprocess.run(
            cmd,
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            capture_output=True,
            timeout=timeout,
            env=build_env(strip_proxy=True),
        )
    except Exception as exc:
        if logger:
            logger.warning("card patch error (%s): %s", message_id, exc)
        return False
    return _lark_api_ok(res, "card patch", logger=logger)


def sync_resolved_approval_to_feishu(
    cfg: dict[str, Any],
    row: dict[str, Any],
    *,
    reply_fallback: bool = True,
    timeout: int = 8,
    logger: Optional[logging.Logger] = None,
) -> bool:
    """Best-effort update of the Feishu approval card (or thread reply fallback)."""
    msg_id = (row.get("message_id") or "").strip()
    if not msg_id:
        return False
    try:
        card = build_approval_card(
            approval_id=row["approval_id"],
            project_name=row["project_name"],
            conv_id=row.get("conv_id") or "",
            tool_name=row["tool_name"],
            reason_tag=row.get("reason_tag") or "",
            command_preview=row.get("command_preview") or "",
            cwd=row.get("cwd") or "",
            summary=row.get("summary") or "",
            resolved_status=row["status"],
            prefix_key=row.get("prefix_key") or "",
            decided_by=row.get("decided_by") or "",
        )
        if update_lark_card_by_message_id(cfg, msg_id, card, timeout=timeout, logger=logger):
            return True
        if reply_fallback:
            reply_id = reply_lark_msg(
                cfg,
                msg_id,
                format_approval_status_text(row),
                fallback_open_id=None,
                timeout=timeout,
                logger=logger,
            )
            return bool(reply_id)
    except Exception as exc:
        if logger:
            logger.warning("sync resolved approval %s to Feishu failed: %s", row.get("approval_id"), exc)
    return False


# ---------- Local CLI helpers for `agy-lark approve` / `agy-lark mode` ----------

_CLI_OP_MAP = {
    "y": "approve",
    "yes": "approve",
    "ok": "approve",
    "allow": "approve",
    "approve": "approve",
    "ya": "always",
    "always": "always",
    "n": "deny",
    "no": "deny",
    "deny": "deny",
    "reject": "deny",
}


def cli_approve(args: list[str], cfg: Optional[dict[str, Any]] = None) -> tuple[int, str]:
    """Handle `agy-lark approve [id] [y|ya|n]` from a local terminal."""
    if not args or args[0] in ("list", "ls", "-l", "--list"):
        pending = list_pending_approvals()
        if not pending:
            return 0, "当前没有待审批命令。"
        lines = ["当前待审批命令："]
        now = time.time()
        for r in pending:
            age = max(0, int(now - r["created_at"]))
            preview = (r.get("command_preview") or "").replace("\n", " ")[:90]
            lines.append(
                f"  #{r['approval_id']}  [{r['project_name']}] ({age}s) {r['tool_name']} ({r.get('reason_tag', '')}): {preview}"
            )
        lines.append("\n用法: agy-lark approve <id> [y|ya|n]  或  agy-lark approve <y|ya|n>")
        return 0, "\n".join(lines)

    if len(args) == 1:
        tok = args[0].strip()
        if tok.lower() in _CLI_OP_MAP:
            op = _CLI_OP_MAP[tok.lower()]
            pending = list_pending_approvals()
            if not pending:
                return 1, "当前没有待审批命令。"
            aid = pending[0]["approval_id"]
        elif re.match(r"^#?[Aa]\d+$", tok):
            aid = tok
            op = "approve"
        else:
            return 2, "用法: agy-lark approve [<id>] [y|ya|n]"
    elif len(args) == 2:
        a0, a1 = args[0].strip(), args[1].strip()
        if re.match(r"^#?[Aa]\d+$", a0) and a1.lower() in _CLI_OP_MAP:
            aid = a0
            op = _CLI_OP_MAP[a1.lower()]
        elif a0.lower() in _CLI_OP_MAP and re.match(r"^#?[Aa]\d+$", a1):
            op = _CLI_OP_MAP[a0.lower()]
            aid = a1
        else:
            return 2, "用法: agy-lark approve [<id>] [y|ya|n]"
    else:
        return 2, "用法: agy-lark approve [<id>] [y|ya|n]"

    ok, updated_row, msg = apply_approval_decision(aid, op, decided_by="local_cli")
    if ok and updated_row:
        try:
            loaded_cfg = cfg if cfg is not None else load_config()
            sync_resolved_approval_to_feishu(loaded_cfg, updated_row, timeout=6)
        except Exception:
            pass
        return 0, msg
    return 1, msg


def cli_approve_mode(args: list[str], cfg: Optional[dict[str, Any]] = None) -> tuple[int, str]:
    """Handle `agy-lark mode [dual|local|feishu|auto|off]` from a local terminal."""
    loaded_cfg = cfg if cfg is not None else load_config()
    if not args:
        return (
            0,
            f"当前审批模式: {get_approve_mode(loaded_cfg)}\n可选: dual | local | feishu | auto | off",
        )
    normalized = normalize_approve_mode(args[0])
    if not normalized:
        return 2, f"无效审批模式: {args[0]}\n可选: dual | local | feishu | auto | off"
    kv_set("approve_mode", normalized)
    return 0, f"✅ 审批模式已切换为: {normalized}"


# ---------- Pinned session & instant read-only /peek helpers ----------


def get_pinned_conv_id() -> str:
    return (kv_get("pinned_conv_id", "") or "").strip()


def set_pinned_conv_id(conv_id: str) -> None:
    kv_set("pinned_conv_id", (conv_id or "").strip())


def _default_brain_roots() -> list[Path]:
    home = Path.home()
    return [
        home / ".gemini" / "antigravity-cli" / "brain",
        home / ".gemini" / "antigravity" / "brain",
        home / ".gemini" / "antigravity-ide" / "brain",
    ]


def find_conv_id_in_brain(prefix: str, brain_roots: Optional[list[Path]] = None) -> Optional[str]:
    pref = (prefix or "").strip().lstrip("#").lower()
    if not pref:
        return None
    matches: list[tuple[float, str]] = []
    for root in brain_roots or _default_brain_roots():
        if not root.is_dir():
            continue
        try:
            for child in root.iterdir():
                if child.is_dir() and child.name.lower().startswith(pref):
                    tp = child / ".system_generated" / "logs" / "transcript.jsonl"
                    mtime = tp.stat().st_mtime if tp.is_file() else child.stat().st_mtime
                    matches.append((mtime, child.name))
        except OSError:
            continue
    if not matches:
        return None
    matches.sort(reverse=True)
    return matches[0][1]


def find_transcript_path(conv_id: str, brain_roots: Optional[list[Path]] = None) -> Optional[Path]:
    cid = (conv_id or "").strip()
    if not cid:
        return None
    for root in brain_roots or _default_brain_roots():
        tp = root / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if tp.is_file():
            return tp
    return None


def parse_iso_ts(ts: str) -> Optional[float]:
    """Parse RFC3339/ISO-8601 timestamps safely on Python 3.9+ (including nanosecond precision)."""
    raw = (ts or "").strip()
    if not raw:
        return None
    norm = raw.replace("Z", "+00:00")
    # Python 3.9 fromisoformat only accepts 3 or 6 fractional digits; truncate/pad to 6
    m = re.match(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})\.(\d+)([+-]\d{2}:\d{2})?$", norm)
    if m:
        frac = (m.group(2)[:6]).ljust(6, "0")
        norm = f"{m.group(1)}.{frac}{m.group(3) or ''}"
    try:
        return datetime.fromisoformat(norm).timestamp()
    except Exception:
        return None


def _parse_iso_ts(ts: str) -> Optional[float]:
    return parse_iso_ts(ts)


def _extract_user_req_text(raw: str) -> str:
    if not raw:
        return ""
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", raw, re.DOTALL)
    text = m.group(1) if m else raw
    return re.sub(r"\s+", " ", text).strip()


def _format_tool_call_brief(tc: dict[str, Any]) -> str:
    name = str(tc.get("name") or "tool")
    args = tc.get("args") or {}
    if isinstance(args, dict):
        summary = str(args.get("toolSummary") or "").strip().strip('"')
        cmd = str(args.get("CommandLine") or "").strip().strip('"')
        path = str(args.get("Path") or "").strip().strip('"')
        role = str(args.get("Role") or "").strip().strip('"')
        detail = summary or (cmd[:70] if cmd else "") or (Path(path).name if path else "") or role
        if detail:
            return f"`{name}`: {detail}"
    return f"`{name}`"


def peek_conversation(
    conv_id: str,
    brain_roots: Optional[list[Path]] = None,
    max_tail_bytes: int = 512 * 1024,
) -> dict[str, Any]:
    """Read-only fast inspection of a conversation's local transcript.jsonl (no agy --resume, no lock)."""
    result: dict[str, Any] = {
        "found": False,
        "conv_id": conv_id,
        "transcript_path": "",
        "state": "empty",
        "last_user_prompt": "",
        "tool_calls_count": 0,
        "active_tools": [],
        "recent_actions": [],
        "last_reply": "",
        "last_thinking": "",
        "last_activity_age_sec": None,
    }
    tp = find_transcript_path(conv_id, brain_roots=brain_roots)
    if not tp:
        return result

    result["found"] = True
    result["transcript_path"] = str(tp)

    try:
        size = tp.stat().st_size
        with tp.open("rb") as f:
            if size > max_tail_bytes:
                f.seek(size - max_tail_bytes)
                raw_bytes = f.read()
                nl = raw_bytes.find(b"\n")
                if nl >= 0:
                    raw_bytes = raw_bytes[nl + 1 :]
            else:
                raw_bytes = f.read()
        lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    except OSError:
        return result

    steps: list[dict[str, Any]] = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                steps.append(obj)
        except json.JSONDecodeError:
            continue

    if not steps:
        return result

    last_ts = _parse_iso_ts(str(steps[-1].get("created_at") or ""))
    try:
        mtime = tp.stat().st_mtime
        ref_ts = max(last_ts or 0.0, mtime)
        result["last_activity_age_sec"] = max(0.0, time.time() - ref_ts)
    except OSError:
        if last_ts is not None:
            result["last_activity_age_sec"] = max(0.0, time.time() - last_ts)

    last_user_idx = -1
    for i in range(len(steps) - 1, -1, -1):
        if steps[i].get("type") == "USER_INPUT":
            last_user_idx = i
            break

    turn_steps = steps[last_user_idx:] if last_user_idx >= 0 else steps
    if last_user_idx >= 0:
        result["last_user_prompt"] = _extract_user_req_text(str(turn_steps[0].get("content") or ""))

    tool_calls_count = 0
    recent_actions: list[str] = []
    last_reply = ""
    last_thinking = ""
    last_planner_idx = -1
    last_planner_tcs: list[dict[str, Any]] = []

    for idx, step in enumerate(turn_steps):
        if step.get("type") == "PLANNER_RESPONSE":
            last_planner_idx = idx
            tcs = step.get("tool_calls") or []
            last_planner_tcs = tcs if isinstance(tcs, list) else []
            tool_calls_count += len(last_planner_tcs)
            ts_str = ""
            parsed_ts = _parse_iso_ts(str(step.get("created_at") or ""))
            if parsed_ts is not None:
                ts_str = time.strftime("%H:%M:%S", time.localtime(parsed_ts))
            for tc in last_planner_tcs:
                if isinstance(tc, dict):
                    prefix_t = f"[{ts_str}] " if ts_str else ""
                    recent_actions.append(prefix_t + _format_tool_call_brief(tc))
            content = str(step.get("content") or "").strip()
            if content:
                last_reply = content
            thinking = str(step.get("thinking") or "").strip()
            if thinking:
                last_thinking = thinking

    # Fallback: if current turn has no reply yet, check prior steps for context
    if not last_reply:
        for step in reversed(steps):
            if step.get("type") == "PLANNER_RESPONSE":
                c = str(step.get("content") or "").strip()
                if c:
                    last_reply = c
                    break

    # Determine live execution state
    after_last_planner = turn_steps[last_planner_idx + 1 :] if last_planner_idx >= 0 else []
    pending_tool_results = max(0, len(last_planner_tcs) - len(after_last_planner))
    any_unfinished_generic = any(
        s.get("type") == "GENERIC" and str(s.get("status") or "").upper() not in ("DONE", "ERROR")
        for s in after_last_planner
    )

    if last_planner_tcs and (pending_tool_results > 0 or any_unfinished_generic):
        result["state"] = "running_tool"
        result["active_tools"] = [_format_tool_call_brief(tc) for tc in last_planner_tcs if isinstance(tc, dict)]
    elif last_planner_idx == -1 or (last_planner_tcs and not str(turn_steps[last_planner_idx].get("content") or "").strip()):
        result["state"] = "waiting_model"
    else:
        result["state"] = "idle_replied"

    result["tool_calls_count"] = tool_calls_count
    result["recent_actions"] = recent_actions[-5:]
    result["last_reply"] = last_reply
    result["last_thinking"] = last_thinking
    return result


def fmt_age(seconds: Optional[float]) -> str:
    if seconds is None:
        return "未知"
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}s 前"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m{rem:02d}s 前"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h{mins:02d}m 前"


# ---------- Report mode, quiet hours, and smart PDF/text delivery ----------


VALID_REPORT_MODES = ("smart", "pdf", "text")


def get_report_mode(cfg: dict[str, Any]) -> str:
    explicit = (kv_get("report_mode") or "").strip().lower()
    if explicit in VALID_REPORT_MODES:
        return explicit
    raw = str(cfg.get("default_report_mode", "smart") or "smart").strip().lower()
    return raw if raw in VALID_REPORT_MODES else "smart"


def get_quiet_hours(cfg: dict[str, Any]) -> dict[str, Any]:
    explicit = (kv_get("quiet_hours") or "").strip().lower()
    if explicit == "off":
        return {"enabled": False, "start_hour": 0, "end_hour": 8}
    m = re.match(r"^(\d{1,2})\s*[-:]\s*(\d{1,2})$", explicit)
    if m:
        return {"enabled": True, "start_hour": int(m.group(1)) % 24, "end_hour": int(m.group(2)) % 24}

    qh = cfg.get("quiet_hours")
    if isinstance(qh, dict):
        return {
            "enabled": bool(qh.get("enabled", True)),
            "start_hour": int(qh.get("start_hour", 0)) % 24,
            "end_hour": int(qh.get("end_hour", 8)) % 24,
        }
    return {"enabled": True, "start_hour": 0, "end_hour": 8}


def is_in_quiet_hours(cfg: dict[str, Any], now_dt: Optional[datetime] = None) -> bool:
    qh = get_quiet_hours(cfg)
    if not qh.get("enabled"):
        return False
    tz_offset = int(cfg.get("timezone_offset_hours", 8))
    now = now_dt or datetime.now(timezone(timedelta(hours=tz_offset)))
    start = int(qh.get("start_hour", 0)) % 24
    end = int(qh.get("end_hour", 8)) % 24
    if start == end:
        return False
    h = now.hour
    if start < end:
        return start <= h < end
    return h >= start or h < end


def _prune_old_pdfs(pdf_dir: Path, keep: int = 50) -> None:
    try:
        files = sorted(pdf_dir.glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[keep:]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def send_smart_lark_report(
    cfg: dict[str, Any],
    open_id: str,
    header: str,
    body_md: str,
    *,
    title: str = "",
    reply_to: str = "",
    prompt_quote: str = "",
    footer: str = "",
    force_text: bool = False,
    render_timeout: int = 10,
    upload_timeout: int = 15,
    logger: Optional[logging.Logger] = None,
) -> Optional[str]:
    """Deliver concise text for short outputs, or mobile TL;DR + styled A4 PDF for long/table reports."""
    import feishu_media

    report_mode = "text" if force_text else get_report_mode(cfg)
    max_chat_chars = int(cfg.get("smart_pdf_threshold_chars", 680))
    max_chat_lines = int(cfg.get("smart_pdf_threshold_lines", 12))
    tz_offset = int(cfg.get("timezone_offset_hours", 8))
    clean_body = (body_md or "").strip()

    def _send_text(text: str, timeout: int = 10) -> Optional[str]:
        if reply_to:
            return reply_lark_msg(cfg, reply_to, text, fallback_open_id=open_id, timeout=timeout, logger=logger)
        return send_lark_dm(cfg, open_id, text, timeout=timeout, logger=logger)

    if feishu_media.should_send_as_pdf(
        clean_body,
        report_mode=report_mode,
        max_chat_chars=max_chat_chars,
        max_chat_lines=max_chat_lines,
    ):
        pdf_dir = BASE_DIR / "pdfs"
        pdf_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone(timedelta(hours=tz_offset))).strftime("%Y%m%d_%H%M%S")
        pdf_title = title or re.sub(r"[*`#✅⚠️🛑⏱️]", "", header).strip()[:60] or "Antigravity Report"
        pdf_path = pdf_dir / f"{ts}_{feishu_media.slugify(pdf_title)}.pdf"
        full_doc_md = f"{prompt_quote}{clean_body}" if prompt_quote else clean_body
        rendered = feishu_media.render_markdown_to_pdf(
            full_doc_md,
            title=pdf_title,
            out_pdf_path=str(pdf_path),
            brand="agy-lark",
            tz_offset_hours=tz_offset,
            timeout=render_timeout,
            logger=logger,
        )
        if rendered:
            tldr = feishu_media.build_mobile_tldr(clean_body, max_lines=3, max_chars=240)
            chat_parts = [header]
            if prompt_quote:
                chat_parts.append(prompt_quote.strip())
            if tldr:
                chat_parts.append(tldr)
            chat_parts.append("📎 完整排版报告见下方 PDF（`/report text` 可切纯文本）")
            chat_msg = clean_markdown_for_lark(
                "\n\n".join(chat_parts),
                max_chars=1200,
                footer=footer,
            )
            bot_msg_id = _send_text(chat_msg, timeout=10)
            pdf_msg_id = feishu_media.stage_and_send_media(
                cfg.get("lark_bin", "lark-cli"),
                user_id=open_id,
                flag="--file",
                src_path=rendered,
                timeout=upload_timeout,
                env=build_env(strip_proxy=True),
                logger=logger,
            )
            _prune_old_pdfs(pdf_dir, keep=50)
            if pdf_msg_id:
                return bot_msg_id
            # PDF upload failed: gracefully send full text fallback so report is never lost
            if logger:
                logger.warning("PDF upload failed after TL;DR; sending full Markdown text fallback")

    full_md = f"{header}\n{prompt_quote}{clean_body}" if prompt_quote else f"{header}\n\n{clean_body}"
    full_md = clean_markdown_for_lark(
        full_md, max_chars=int(cfg.get("max_reply_chars", 3600)), footer=footer
    )
    return _send_text(full_md, timeout=12)


# ---------- Live Antigravity LS endpoint registry & instant agentapi injection ----------


def resolve_agentapi_bin(preferred: str = "") -> str:
    candidates = [
        preferred,
        os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", ""),
        shutil.which("agentapi") or "",
        str(Path.home() / ".gemini" / "antigravity-cli" / "bin" / "agentapi"),
        str(Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi"),
    ]
    for cand in candidates:
        c = (cand or "").strip()
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return "agentapi"


def record_live_endpoint(
    conv_id: str,
    ls_address: str,
    csrf_token: str,
    agentapi_bin: str = "",
    cwd: str = "",
) -> None:
    if not conv_id or not ls_address or not csrf_token:
        return
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO live_endpoints(conv_id, ls_address, csrf_token, agentapi_bin, cwd, updated_at)
            VALUES(?, ?, ?, ?, ?, ?)
            ON CONFLICT(conv_id) DO UPDATE SET
                ls_address = excluded.ls_address,
                csrf_token = excluded.csrf_token,
                agentapi_bin = CASE WHEN excluded.agentapi_bin != '' THEN excluded.agentapi_bin ELSE live_endpoints.agentapi_bin END,
                cwd = CASE WHEN excluded.cwd != '' THEN excluded.cwd ELSE live_endpoints.cwd END,
                updated_at = excluded.updated_at
            """,
            (conv_id, ls_address, csrf_token, agentapi_bin or "", cwd or "", time.time()),
        )


def record_live_endpoint_from_env(conv_id: str = "", cwd: str = "") -> bool:
    cid = (conv_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")).strip()
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not cid or not addr or not csrf:
        return False
    agentapi_exe = resolve_agentapi_bin(os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", ""))
    record_live_endpoint(cid, addr, csrf, agentapi_bin=agentapi_exe, cwd=cwd)
    return True


def get_live_endpoint(conv_id: str) -> Optional[dict[str, Any]]:
    if not conv_id:
        return None
    with get_db() as conn:
        row = conn.execute("SELECT * FROM live_endpoints WHERE conv_id = ?", (conv_id,)).fetchone()
        return dict(row) if row else None


def list_recent_live_endpoints(limit: int = 12) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM live_endpoints ORDER BY updated_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


def call_conv_service(
    ls_address: str,
    csrf_token: str,
    method: str,
    payload: dict[str, Any],
    timeout: float = 2.5,
) -> dict[str, Any]:
    if not ls_address or not csrf_token:
        return {"error": "missing ls_address or csrf_token"}
    req = urllib.request.Request(
        f"http://{ls_address}/product.v1.ConversationService/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_token,
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"error": str(exc)}


def _candidate_endpoints_for_conv(conv_id: str) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen_addrs: set[str] = set()

    def _add(ep: Optional[dict[str, Any]]) -> None:
        if not ep:
            return
        addr = str(ep.get("ls_address") or "").strip()
        csrf = str(ep.get("csrf_token") or "").strip()
        if not addr or not csrf or addr in seen_addrs:
            return
        seen_addrs.add(addr)
        candidates.append(ep)

    _add(get_live_endpoint(conv_id))
    env_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    env_csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if env_addr and env_csrf:
        _add(
            {
                "conv_id": conv_id,
                "ls_address": env_addr,
                "csrf_token": env_csrf,
                "agentapi_bin": resolve_agentapi_bin(),
            }
        )
    for ep in list_recent_live_endpoints(limit=8):
        _add(ep)
    return candidates


def probe_live_session(conv_id: str, timeout: float = 2.5) -> Optional[dict[str, Any]]:
    """Return live endpoint + real-time runState for conv_id if its Antigravity LS is alive, else None."""
    if not conv_id:
        return None
    for ep in _candidate_endpoints_for_conv(conv_id):
        resp = call_conv_service(
            ep["ls_address"],
            ep["csrf_token"],
            "GetConversation",
            {"conversationId": conv_id},
            timeout=timeout,
        )
        if "error" in resp:
            continue
        conv = resp.get("conversation", resp) if isinstance(resp, dict) else {}
        st = conv.get("state", {}) if isinstance(conv, dict) else {}
        ann = conv.get("annotations", {}) if isinstance(conv, dict) else {}
        rs = st.get("runState", "")
        if not rs:
            continue
        return {
            "conv_id": conv_id,
            "ls_address": ep["ls_address"],
            "csrf_token": ep["csrf_token"],
            "agentapi_bin": resolve_agentapi_bin(ep.get("agentapi_bin", "")),
            "run_state": rs,
            "update_time": st.get("updateTime", ""),
            "title": ann.get("title") or st.get("title") or "",
        }
    return None


def list_live_conversations(limit: int = 12, timeout: float = 2.5) -> list[dict[str, Any]]:
    """Query live Antigravity LS instances (from env or state.db) for real-time conversation status."""
    endpoints = _candidate_endpoints_for_conv("")
    seen_cids: dict[str, dict[str, Any]] = {}
    for ep in endpoints:
        resp = call_conv_service(
            ep["ls_address"],
            ep["csrf_token"],
            "ListConversations",
            {"pageSize": limit},
            timeout=timeout,
        )
        if "error" in resp:
            continue
        for c in resp.get("conversations", [])[:limit]:
            cid = c.get("id", "")
            if not cid:
                continue
            st = c.get("state", {}) if isinstance(c.get("state"), dict) else {}
            ann = c.get("annotations", {}) if isinstance(c.get("annotations"), dict) else {}
            rec = {
                "conv_id": cid,
                "short_id": short_id(cid),
                "run_state": st.get("runState", "UNKNOWN"),
                "update_time": st.get("updateTime", ""),
                "title": str(ann.get("title") or st.get("title") or "(untitled)")[:80],
                "ls_address": ep["ls_address"],
            }
            prev = seen_cids.get(cid)
            if not prev or rec["update_time"] > prev["update_time"]:
                seen_cids[cid] = rec
    rows = sorted(seen_cids.values(), key=lambda x: x.get("update_time") or "", reverse=True)
    return rows[:limit]


def mark_feishu_injection(conv_id: str, user_msg_id: str = "", open_id: str = "") -> None:
    if not conv_id:
        return
    kv_set(
        f"injected:{conv_id}",
        json.dumps({"ts": time.time(), "user_msg_id": user_msg_id, "open_id": open_id}),
    )


def pop_recent_injection(conv_id: str, max_age_sec: int = 3600) -> Optional[dict[str, Any]]:
    if not conv_id:
        return None
    raw = kv_get(f"injected:{conv_id}", "")
    if not raw:
        return None
    kv_set(f"injected:{conv_id}", "")
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and (time.time() - float(data.get("ts", 0))) <= max_age_sec:
            return data
    except Exception:
        pass
    return None


def inject_live_message(
    conv_id: str,
    content: str,
    *,
    title: str = "[飞书指令]",
    user_msg_id: str = "",
    open_id: str = "",
    timeout: float = 10.0,
    logger: Optional[logging.Logger] = None,
) -> tuple[bool, str, Optional[dict[str, Any]]]:
    """Asynchronously inject a message into a live Antigravity conversation via `agentapi send-message`."""
    live = probe_live_session(conv_id)
    if not live:
        return False, "no live Antigravity session endpoint", None

    agentapi = live["agentapi_bin"]
    env = build_env(
        {
            "ANTIGRAVITY_LS_ADDRESS": live["ls_address"],
            "ANTIGRAVITY_CSRF_TOKEN": live["csrf_token"],
        },
        strip_proxy=True,
    )
    cmd = [agentapi, "send-message", f"--title={title}", conv_id, content]
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            env=env,
        )
    except Exception as exc:
        if logger:
            logger.warning("agentapi send-message exception for %s: %s", short_id(conv_id), exc)
        return False, str(exc), live

    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()[:200]
        if logger:
            logger.warning("agentapi send-message failed (%s) for %s: %s", res.returncode, short_id(conv_id), err)
        return False, err, live

    # Only mark user-initiated Feishu injection (not internal Watchdog wakeups) so quiet hours stay respected
    if user_msg_id or open_id:
        mark_feishu_injection(conv_id, user_msg_id=user_msg_id, open_id=open_id)
    return True, "ok", live


# ---------- Zero-ID Mobile Window Dashboard (presence lock + live LS + transcript) ----------


def _default_presence_roots() -> list[Path]:
    home = Path.home()
    return [
        home / ".gemini" / "antigravity-cli" / "presence",
        home / ".gemini" / "antigravity" / "presence",
        home / ".gemini" / "antigravity-ide" / "presence",
    ]


def _is_presence_lock_held(lock_file: Path) -> bool:
    """Check if another process holds a lock on `lock_file` without ever taking an exclusive lock."""
    fd = -1
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(lock_file), flags)
        # On macOS/Darwin, F_GETLK probes BSD flock locks zero-lock without acquiring anything
        if sys.platform == "darwin":
            try:
                flock_struct = struct.pack("qqihh", 0, 0, 0, fcntl.F_RDLCK, os.SEEK_SET)
                res = fcntl.fcntl(fd, fcntl.F_GETLK, flock_struct)
                _, _, _, l_type, _ = struct.unpack("qqihh", res)
                return l_type != fcntl.F_UNLCK
            except OSError:
                pass
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
    except OSError:
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def discover_open_session_ids(presence_roots: Optional[list[Path]] = None) -> set[str]:
    """Detect currently open Antigravity terminal/IDE windows via lock probe on presence/*.lock."""
    open_ids: set[str] = set()
    roots = _default_presence_roots() if presence_roots is None else presence_roots
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for lock_file in root.glob("*.lock"):
                cid = lock_file.stem
                if cid and _is_presence_lock_held(lock_file):
                    open_ids.add(cid)
        except OSError:
            continue
    return open_ids


def _recent_brain_cids(limit: int = 12, brain_roots: Optional[list[Path]] = None) -> list[tuple[float, str]]:
    found: dict[str, float] = {}
    roots = _default_brain_roots() if brain_roots is None else brain_roots
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for child in root.iterdir():
                if not child.is_dir():
                    continue
                tp = child / ".system_generated" / "logs" / "transcript.jsonl"
                if tp.is_file():
                    try:
                        mt = tp.stat().st_mtime
                        if mt > found.get(child.name, 0.0):
                            found[child.name] = mt
                    except OSError:
                        continue
        except OSError:
            continue
    items = sorted(((mt, cid) for cid, mt in found.items()), reverse=True)
    return items[:limit]


def save_window_slots(windows: list[dict[str, Any]]) -> None:
    slots: dict[str, dict[str, str]] = {}
    for w in windows:
        slots[str(w["idx"])] = {
            "conv_id": w["conv_id"],
            "project_name": w["project_name"],
            "cwd": w["cwd"],
            "title": w["title"],
        }
    payload = {"saved_at": time.time(), "slots": slots}
    kv_set("window_slots", json.dumps(payload, ensure_ascii=False))


def lookup_window_slot(slot_str: str, max_age_sec: Optional[float] = None) -> Optional[dict[str, str]]:
    key = (slot_str or "").strip().lstrip("#")
    if not key.isdigit() or key == "0":
        return None
    raw = kv_get("window_slots", "") or ""
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return None
        if "slots" in parsed and isinstance(parsed["slots"], dict):
            saved_at = float(parsed.get("saved_at", 0.0))
            if max_age_sec is not None and (time.time() - saved_at) > max_age_sec:
                return None
            slots = parsed["slots"]
        else:
            slots = parsed
        if key in slots and isinstance(slots[key], dict):
            return slots[key]
    except Exception:
        pass
    return None


def _safe_card_snippet(text: str, max_len: int) -> str:
    s = re.sub(r"\s+", " ", text or "").strip()
    s = s.replace("<", "＜").replace(">", "＞")
    if len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    # Close unbalanced inline backticks so Card 2.0 markdown stays valid
    if s.count("`") % 2 == 1:
        s = s.rstrip("…") + "`…" if s.endswith("…") else s + "`"
    return s


def build_window_dashboard(
    cfg: dict[str, Any],
    limit: int = 6,
    *,
    presence_roots: Optional[list[Path]] = None,
    brain_roots: Optional[list[Path]] = None,
    live_convs: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Build a unified, numbered list of open & recent Antigravity windows with live task summaries."""
    now = time.time()
    open_ids = discover_open_session_ids(presence_roots=presence_roots)
    live_list = list_live_conversations(limit=max(limit * 2, 12)) if live_convs is None else live_convs
    live_by_cid = {r["conv_id"]: r for r in live_list if r.get("conv_id")}

    db_convs = {r["conv_id"]: r for r in list_recent_conversations(limit=15)}
    db_eps = {r["conv_id"]: r for r in list_recent_live_endpoints(limit=15)}
    brain_recent = _recent_brain_cids(limit=max(limit * 2, 12), brain_roots=brain_roots)
    brain_mtime = {cid: mt for mt, cid in brain_recent}

    candidate_cids: list[str] = []
    seen: set[str] = set()
    max_candidates = max(limit * 2 + 4, 14)

    def _add(cid: str) -> None:
        if cid and cid not in seen and len(candidate_cids) < max_candidates:
            seen.add(cid)
            candidate_cids.append(cid)

    # 1. Open terminal windows first (sorted by latest transcript activity)
    for cid in sorted(open_ids, key=lambda c: brain_mtime.get(c, 0.0), reverse=True):
        _add(cid)
    # 2. Live LS top-level conversations
    for r in live_list:
        _add(r.get("conv_id", ""))
    # 3. Recently recorded top-level DB conversations (never pollute list with background subagents)
    for cid in db_convs:
        _add(cid)
    if not candidate_cids:
        for _, cid in brain_recent:
            _add(cid)

    pinned_cid = get_pinned_conv_id()
    active_cid = (kv_get("active_conv_id", "") or "").strip()
    entries: list[dict[str, Any]] = []

    for cid in candidate_cids:
        is_open = cid in open_ids
        live_rec = live_by_cid.get(cid) or {}
        db_rec = db_convs.get(cid) or {}
        ep_rec = db_eps.get(cid) or {}
        peek = peek_conversation(cid, brain_roots=brain_roots)

        if not is_open and not live_rec and not peek.get("found") and not db_rec:
            continue

        cwd = str(db_rec.get("cwd") or ep_rec.get("cwd") or "")
        project_name = str(db_rec.get("project_name") or (project_name_for_cwd(cfg, cwd) if cwd else "workspace"))

        ls_state = str(live_rec.get("run_state") or "")
        peek_state = str(peek.get("state") or "empty")
        # Trust peek's in-flight state ONLY when window is actually open and LS does not say IDLE
        if ls_state == "RUN_STATE_RUNNING" or (
            is_open and ls_state != "RUN_STATE_IDLE" and peek_state == "running_tool"
        ):
            state_key = "running"
            state_icon = "🟢"
            state_label = "干活中"
        elif is_open and ls_state != "RUN_STATE_IDLE" and peek_state == "waiting_model":
            state_key = "waiting"
            state_icon = "🟡"
            state_label = "思考中"
        elif is_open:
            state_key = "open_idle"
            state_icon = "⚪"
            state_label = "开着(空闲)"
        else:
            state_key = "closed"
            state_icon = "⚫"
            state_label = "已关闭"

        raw_title = str(live_rec.get("title") or "").strip()
        if raw_title == "(untitled)":
            raw_title = ""
        user_task = str(peek.get("last_user_prompt") or db_rec.get("last_prompt") or "").strip()
        has_distinct_title = bool(raw_title)
        title = _safe_card_snippet(raw_title or user_task or f"会话 #{short_id(cid)}", 44)

        if state_key == "running" and peek.get("active_tools"):
            work_now = "正在执行：" + peek["active_tools"][0]
        elif peek.get("recent_actions"):
            work_now = "最近动作：" + peek["recent_actions"][-1]
        elif peek.get("last_reply"):
            first_line = next((ln.strip() for ln in peek["last_reply"].splitlines() if ln.strip()), "")
            work_now = "最新进展：" + first_line
        elif db_rec.get("last_summary"):
            work_now = "最近摘要：" + str(db_rec["last_summary"]).replace("\n", " ")
        else:
            work_now = "暂无动作记录"

        age_sec = peek.get("last_activity_age_sec")
        if age_sec is None and live_rec.get("update_time"):
            ts_val = parse_iso_ts(live_rec["update_time"])
            if ts_val is not None:
                age_sec = max(0.0, now - ts_val)
        if age_sec is None and db_rec.get("updated_at"):
            age_sec = max(0.0, now - float(db_rec["updated_at"]))

        sort_ts = now - (age_sec if age_sec is not None else 1e9)
        entries.append(
            {
                "conv_id": cid,
                "short_id": short_id(cid),
                "is_open": is_open,
                "is_pinned": cid == pinned_cid,
                "is_active": cid == active_cid,
                "state_key": state_key,
                "state_icon": state_icon,
                "state_label": state_label,
                "project_name": project_name,
                "cwd": cwd,
                "title": title,
                "user_task": _safe_card_snippet(user_task, 76) if has_distinct_title and user_task else "",
                "work_now": _safe_card_snippet(work_now, 92),
                "age_sec": age_sec,
                "age_str": fmt_age(age_sec),
                "_sort_key": (1 if is_open else 0, 1 if state_key == "running" else 0, sort_ts),
            }
        )

    entries.sort(key=lambda x: x["_sort_key"], reverse=True)
    selected = entries[:limit]
    for idx, item in enumerate(selected, start=1):
        item["idx"] = idx
        item.pop("_sort_key", None)
    if selected:
        save_window_slots(selected)
    return selected


def build_window_dashboard_card(windows: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a mobile-friendly Feishu Interactive Card 2.0 with one-tap Switch & Peek buttons."""
    open_cnt = sum(1 for w in windows if w.get("is_open"))
    title = f"🖥️ 电脑上的 Agent 窗口（当前打开 {open_cnt} 个）"
    elements: list[dict[str, Any]] = []

    if not windows:
        elements.append({"tag": "markdown", "content": "当前未检测到打开或最近的 Antigravity 会话。"})
    else:
        for i, w in enumerate(windows):
            idx = w["idx"]
            cid = w["conv_id"]
            pin_badge = " 📌" if w.get("is_pinned") else ""
            lines = [
                f"**[{idx}] {w['state_icon']} {w['project_name']}** · {w['state_label']}（{w['age_str']}）{pin_badge}",
                f"**主题**：{w['title']}",
            ]
            if w.get("user_task") and w["user_task"] != w["title"]:
                lines.append(f"**任务**：{w['user_task'][:72]}")
            lines.append(f"**动态**：{w['work_now']}")
            elements.append({"tag": "markdown", "content": "\n".join(lines)})

            select_label = f"✅ 当前主窗 [{idx}]" if w.get("is_pinned") else f"📌 切到窗口 [{idx}]"
            select_type = "default" if w.get("is_pinned") else "primary"
            elements.append(
                {
                    "tag": "column_set",
                    "flex_mode": "none",
                    "horizontal_spacing": "8px",
                    "columns": [
                        {
                            "tag": "column",
                            "width": "auto",
                            "elements": [
                                {
                                    "tag": "button",
                                    "text": {"tag": "plain_text", "content": select_label},
                                    "type": select_type,
                                    "behaviors": [
                                        {
                                            "type": "callback",
                                            "value": {"op": "select_win", "cid": cid, "idx": idx},
                                        }
                                    ],
                                }
                            ],
                        },
                        {
                            "tag": "column",
                            "width": "auto",
                            "elements": [
                                {
                                    "tag": "button",
                                    "text": {"tag": "plain_text", "content": f"👀 看进度 [{idx}]"},
                                    "type": "default",
                                    "behaviors": [
                                        {
                                            "type": "callback",
                                            "value": {"op": "peek_win", "cid": cid, "idx": idx},
                                        }
                                    ],
                                }
                            ],
                        },
                    ],
                }
            )
            if i < len(windows) - 1:
                elements.append({"tag": "hr"})

    elements.append(
        {
            "tag": "markdown",
            "content": (
                "<font color='grey'>无需记对话号！直接点按钮切换，或回复：\n"
                "• `切1` / `1` — 切到 1 号窗口，之后直接发消息即可\n"
                "• `#1 你的指令` — 不切主窗，直接给 1 号窗口下指令\n"
                "• `看1` — 秒查 1 号窗口详细进度</font>"
            ),
        }
    )

    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": title},
        },
        "body": {"elements": elements},
    }
