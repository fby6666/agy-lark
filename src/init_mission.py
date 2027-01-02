#!/usr/bin/env python3
"""Initialize a new agy-lark Autonomous Watchdog mission directory.

Automatically inherits your Feishu open_id from `~/.agy-lark/config.json` (no duplicate setup!)
and defaults `brain_dir` to `~/.gemini/antigravity-cli/brain` (Antigravity CLI).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _load_agy_lark_defaults() -> dict:
    cfg_path = Path(os.environ.get("AGY_LARK_HOME", str(Path.home() / ".agy-lark"))).expanduser() / "config.json"
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def main() -> int:
    parser = argparse.ArgumentParser(description="Scaffold a new Watchdog mission directory.")
    parser.add_argument("--dir", required=True, help="Target gitignored mission dir (e.g. .worklog/watchdog-run1)")
    parser.add_argument("--name", default="Autonomous Watchdog", help="Human-readable mission name")
    parser.add_argument("--watchdog-cid", default="", help="Watchdog coordinator conversation ID")
    parser.add_argument("--workspace", default=os.getcwd(), help="Workspace root for relative artifact globs")
    parser.add_argument("--cutoff", default="", help="ISO-8601 cutoff time, e.g. 2027-01-03T09:00:00+08:00")
    parser.add_argument("--feishu-user-id", default="", help="Override Feishu open_id (defaults to ~/.agy-lark/config.json)")
    parser.add_argument("--quiet-start", type=int, default=0, help="Quiet hours start hour (default 0)")
    parser.add_argument("--quiet-end", type=int, default=8, help="Quiet hours end hour (default 8)")
    parser.add_argument("--no-quiet", action="store_true", help="Disable overnight quiet hours")
    parser.add_argument("--tz-offset", type=int, default=8, help="Timezone offset from UTC (default 8)")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing mission.json")
    args = parser.parse_args()

    agy_cfg = _load_agy_lark_defaults()
    mission_dir = os.path.abspath(args.dir)
    mission_path = os.path.join(mission_dir, "mission.json")
    dashboard_path = os.path.join(mission_dir, "DASHBOARD.md")
    pdf_dir = os.path.join(mission_dir, "pdfs")

    if os.path.exists(mission_path) and not args.overwrite:
        print(f"ERROR: {mission_path} already exists (pass --overwrite to replace).", file=sys.stderr)
        return 2

    tz = timezone(timedelta(hours=args.tz_offset))
    now_str = f"{datetime.now(tz).strftime('%Y-%m-%d %H:%M')} UTC{args.tz_offset:+d}"

    feishu_uid = (args.feishu_user_id or agy_cfg.get("notify_open_id") or "").strip()
    watchdog_cid = (
        args.watchdog_cid
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
        or "REPLACE_WITH_WATCHDOG_CONVERSATION_ID"
    )

    cli_brain = Path.home() / ".gemini" / "antigravity-cli" / "brain"
    default_brain = str(cli_brain if cli_brain.is_dir() else (Path.home() / ".gemini" / "antigravity" / "brain"))

    mission = {
        "schema_version": "2.2-agy-lark",
        "mission_name": args.name,
        "watchdog_cid": watchdog_cid,
        "workspace_root": os.path.abspath(args.workspace),
        "brain_dir": default_brain,
        "timezone_offset_hours": args.tz_offset,
        "watchdog_status": "STANDBY",
        "cutoff_iso": args.cutoff or None,
        "quiet_hours": {
            "enabled": not args.no_quiet,
            "start_hour": args.quiet_start,
            "end_hour": args.quiet_end,
        },
        "feishu": {
            "enabled": bool(feishu_uid),
            "target_open_id": feishu_uid,
            "pdf_dir": "pdfs",
        },
        "ssh_hosts": [],
        "rules": {
            "idle_min_threshold": 15,
            "max_consecutive_class_b_rounds": 2,
            "max_same_failure_retries": 2,
            "forbidden_shared_files": [],
        },
        "tracks": {},
    }

    os.makedirs(pdf_dir, exist_ok=True)
    with open(mission_path, "w", encoding="utf-8") as f:
        json.dump(mission, f, ensure_ascii=False, indent=2)
        f.write("\n")

    if not os.path.exists(dashboard_path) or args.overwrite:
        dashboard_md = (
            f"# {args.name} — Dashboard\n\n"
            f"- **Status**: `STANDBY`\n"
            f"- **Initialized**: {now_str}\n"
            f"- **Cutoff**: `{args.cutoff or 'open-ended'}`\n"
            f"- **Watchdog CID**: `{watchdog_cid}`\n"
            f"- **Feishu**: `{'enabled' if feishu_uid else 'disabled'}` (reuses `agy-lark` bridge — zero WebSocket conflict!)\n\n"
            "## Track Overview\n\n"
            "| Track | Role | Stage | Status | Latest Verified Metric | Next Action |\n"
            "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
            "| *(add tracks in mission.json)* | — | — | — | — | — |\n\n"
            "## Patrol Log\n\n"
            f"- **{now_str}**: Mission initialized in `STANDBY` mode.\n"
        )
        Path(dashboard_path).write_text(dashboard_md, encoding="utf-8")

    print(f"MISSION_CREATED: {mission_path}")
    print(f"DASHBOARD:       {dashboard_path}")
    print(f"PDF_DIR:         {pdf_dir}")
    if watchdog_cid and not watchdog_cid.startswith("REPLACE_WITH_"):
        print(f"TIP: In Feishu, send `/pin {watchdog_cid[:6]}` so your messages go straight to this Watchdog session!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
