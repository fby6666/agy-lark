#!/usr/bin/env python3
"""Safe cross-session wakeup wrapper around `agentapi send-message`.

Supports both Antigravity CLI (`~/.gemini/antigravity-cli/bin/agentapi`) and IDE,
automatically resolving live LS endpoints from env or `~/.agy-lark/state.db`.
Enforces `auto_wake_enabled` interlock when `--mission` and `--track` are provided.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402


def resolve_target(args: argparse.Namespace) -> tuple[str, str]:
    if args.mission and args.track:
        with open(args.mission, "r", encoding="utf-8") as f:
            mission = json.load(f)
        tracks = mission.get("tracks", {})
        track = None
        if isinstance(tracks, dict):
            track = tracks.get(args.track)
        elif isinstance(tracks, list):
            for t in tracks:
                if isinstance(t, dict) and t.get("key") == args.track:
                    track = t
                    break
        if not track:
            raise ValueError(f"track {args.track!r} not found in {args.mission}")
        if not track.get("auto_wake_enabled", True) and not args.force:
            raise PermissionError(
                f"SAFETY BLOCK: track {args.track!r} ({track.get('name', '')}) has auto_wake_enabled=false. "
                "Refusing to wake without explicit --force."
            )
        cid = str(track.get("cid", "")).strip()
        label = f"{args.track} ({track.get('name', '')})"
        return cid, label

    if args.cid:
        return args.cid.strip(), args.cid.strip()

    raise ValueError("specify either (--mission <path> --track <KEY>) or --cid <conversation_id>")


def main() -> int:
    parser = argparse.ArgumentParser(description="Safe cross-session wakeup via agentapi send-message.")
    parser.add_argument("--mission", default="", help="Path to mission.json (enables safety interlock)")
    parser.add_argument("--track", default="", help="Track key inside mission.json")
    parser.add_argument("--cid", default="", help="Explicit target conversation ID")
    parser.add_argument("--title", default="[Watchdog] Automated Wakeup", help="Message title in target session")
    parser.add_argument("--file", default="", help="Read message body from file instead of stdin")
    parser.add_argument("--force", action="store_true", help="Override auto_wake_enabled=false interlock")
    parser.add_argument("--dry-run", action="store_true", help="Print resolved payload without sending")
    parser.add_argument("message", nargs="*", help="Optional inline message body (defaults to stdin)")
    args = parser.parse_args()

    try:
        cid, label = resolve_target(args)
    except PermissionError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if not cid or cid.startswith("REPLACE_WITH_"):
        print(f"ERROR: invalid target conversation ID: {cid!r}", file=sys.stderr)
        return 2

    if args.file:
        body = Path(args.file).read_text(encoding="utf-8")
    elif args.message:
        body = " ".join(args.message)
    else:
        body = sys.stdin.read()

    body = body.strip()
    if not body:
        print("ERROR: empty wakeup message body", file=sys.stderr)
        return 2

    if args.dry_run:
        print(f"DRY_RUN target={label}")
        print(f"DRY_RUN cid={cid}")
        print(f"DRY_RUN title={args.title}")
        print("--- BODY ---")
        print(body)
        return 0

    ok, err, _live = common.inject_live_message(cid, body, title=args.title)
    if not ok:
        print(f"ERROR: wake failed for {label}: {err}", file=sys.stderr)
        return 1

    print(f"WOKEN: {label} (cid={cid[:8]}, bytes={len(body.encode('utf-8'))})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
