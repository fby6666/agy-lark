#!/usr/bin/env python3
"""Shared config, SQLite state, project resolution, and Lark CLI helpers for agy-lark."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

BASE_DIR = Path(os.environ.get("AGY_LARK_HOME", str(Path.home() / ".agy-lark"))).expanduser()
CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "state.db"
LOG_DIR = BASE_DIR / "logs"

DEFAULT_PATH_ENV = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def ensure_dirs() -> None:
    BASE_DIR.mkdir(parents=True, exist_ok=True)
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


def build_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    env = os.environ.copy()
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
    tmp.replace(CONFIG_PATH)


def get_db() -> sqlite3.Connection:
    ensure_dirs()
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.executescript(
        """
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
        """
    )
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
        env=build_env(),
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
        env=build_env(),
    )
    if res2.returncode == 0:
        return _parse_lark_message_id(res2.stdout)
    if logger:
        logger.error("plain text send failed (%s): %s %s", res2.returncode, res2.stdout[:200], res2.stderr[:200])
    return None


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
        env=build_env(),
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
        env=build_env(),
    )
    if res2.returncode == 0:
        return _parse_lark_message_id(res2.stdout)

    if fallback_open_id:
        return send_lark_dm(cfg, fallback_open_id, markdown_text, timeout=timeout, logger=logger)
    return None
