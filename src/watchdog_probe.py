#!/usr/bin/env python3
"""Read-only live telemetry probe for agy-lark Autonomous Watchdog missions.

Adapted for both Antigravity CLI (`~/.gemini/antigravity-cli/`) and IDE (`~/.gemini/antigravity/`),
and automatically falls back to `agy-lark`'s registered live LS endpoints in `~/.agy-lark/state.db`
when run outside an Antigravity shell.

Modes:
  1. Discover recent Antigravity conversations:
       watchdog_probe.py --list-convs [--limit 20]
  2. Probe a configured mission:
       watchdog_probe.py --mission <path/to/mission.json> [--json] [--no-ssh]
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

DEFAULT_DONE_MARKERS = ["[DONE]", "[WATCHDOG_DONE]", "[HOLIDAY_DONE]"]


def _clean_env() -> dict[str, str]:
    return common.build_env(strip_proxy=True)


def run_cmd(cmd: list[str], timeout: int = 15) -> tuple[int, str, str]:
    try:
        p = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            env=_clean_env(),
        )
        return p.returncode, p.stdout, p.stderr
    except Exception as exc:
        return -1, "", str(exc)


def list_conversations(limit: int, tz: timezone, as_json: bool) -> int:
    rows = common.list_live_conversations(limit=limit, timeout=4.0)
    formatted = []
    for r in rows:
        ut = r.get("update_time", "")
        ut_local = ut
        if ut:
            ts = common.parse_iso_ts(ut)
            if ts is not None:
                ut_local = datetime.fromtimestamp(ts, tz).strftime("%m-%d %H:%M")
        formatted.append(
            {
                "cid": r["conv_id"],
                "runState": r["run_state"],
                "updated": ut_local,
                "title": r["title"],
            }
        )
    if as_json:
        print(json.dumps(formatted, ensure_ascii=False, indent=2))
        return 0
    if not formatted:
        print("ERROR: no live Antigravity LS endpoint reachable (run inside agy or trigger a hook first)", file=sys.stderr)
        return 1
    print(f"=== RECENT ANTIGRAVITY CONVERSATIONS ({len(formatted)}) ===")
    for r in formatted:
        print(f"  {r['cid']} | {r['runState']:<17} | {r['updated']:<11} | {r['title']}")
    return 0


def _resolve_transcript_path(brain_dir: str, cid: str) -> str:
    if brain_dir:
        candidate = os.path.join(os.path.expanduser(brain_dir), cid, ".system_generated", "logs", "transcript.jsonl")
        if os.path.isfile(candidate):
            return candidate
    found = common.find_transcript_path(cid)
    return str(found) if found else ""


def inspect_transcript(brain_dir: str, cid: str, done_markers: list[str]) -> dict[str, Any]:
    tpath = _resolve_transcript_path(brain_dir, cid)
    if not tpath or not os.path.exists(tpath):
        return {
            "lines": 0,
            "pending_tasks": [],
            "last_planner": "",
            "has_done_request": False,
        }
    with open(tpath, "r", encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()

    started: dict[str, str] = {}
    completed: set[str] = set()
    last_planner = ""

    for raw in lines[-120:]:
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        typ = obj.get("type", "")
        content = obj.get("content", "")
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        m_start = re.search(
            r"Tool is running as a background task with task id:\s*([^\s]+)\s*Task Description:\s*(.*)",
            content,
            re.S,
        )
        if m_start:
            tid = m_start.group(1).strip()
            desc = " ".join(m_start.group(2).split())[:160]
            started[tid] = desc
        for m_done in re.finditer(r"sender=([^\s]+/task-\d+)", content):
            completed.add(m_done.group(1))
        for m_done2 in re.finditer(
            r'Task id "([^"]+)"[^\n]*(?:completed|finished|exited|cancelled|fired)',
            content,
            re.I,
        ):
            completed.add(m_done2.group(1))
        if typ == "PLANNER_RESPONSE" and content.strip():
            last_planner = " ".join(content.split())[:380]

    pending = [{"task_id": k, "desc": v} for k, v in started.items() if k not in completed]
    markers = done_markers or DEFAULT_DONE_MARKERS
    has_done = any(m in last_planner for m in markers)
    return {
        "lines": len(lines),
        "pending_tasks": pending,
        "last_planner": last_planner,
        "has_done_request": has_done,
    }


def scan_latest_artifacts(patterns: list[str], base_root: str, tz: timezone, limit: int = 2) -> list[dict[str, str]]:
    candidates: list[tuple[float, str]] = []
    for pat in patterns:
        full_pat = pat if os.path.isabs(pat) else os.path.join(base_root, pat)
        for p in glob.glob(full_pat):
            try:
                candidates.append((os.path.getmtime(p), p))
            except OSError:
                continue
    candidates.sort(reverse=True)
    out = []
    for mtime, p in candidates[:limit]:
        rel = os.path.relpath(p, base_root) if base_root and p.startswith(os.path.abspath(base_root)) else p
        ts = datetime.fromtimestamp(mtime, tz).strftime("%m-%d %H:%M")
        snippet = ""
        if p.endswith(".json"):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f)
                m = d.get("metrics", {}) if isinstance(d, dict) and isinstance(d.get("metrics"), dict) else {}
                parts = []
                if isinstance(d, dict):
                    for k in ("passed", "gate_passed", "core_success_rate", "success_rate", "score", "accuracy", "pass_rate"):
                        if k in d:
                            parts.append(f"{k}={d[k]}")
                for k in ("sr", "n", "official_score", "accuracy", "loss"):
                    if k in m:
                        parts.append(f"{k}={m[k]}")
                snippet = ", ".join(parts[:6])
            except Exception:
                snippet = "(unreadable json)"
        elif p.endswith((".log", ".txt")):
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    tail = f.read().splitlines()[-3:]
                snippet = " | ".join(line.strip()[:80] for line in tail if line.strip())
            except Exception:
                snippet = "(unreadable log)"
        out.append({"path": rel, "mtime": ts, "summary": snippet[:180]})
    return out


def probe_ssh_host(cfg: dict[str, Any]) -> dict[str, Any]:
    name = cfg.get("name") or cfg.get("target", "ssh-host")
    target = cfg.get("target", "")
    if not target:
        return {"name": name, "ok": False, "error": "missing target"}

    check_gpus = bool(cfg.get("check_gpus", True))
    disk_paths = cfg.get("check_disk_paths", ["/"])
    user = str(cfg.get("user", "")).strip()
    hung_min_s = int(cfg.get("hung_min_seconds", 10800))
    hung_max_cpu = float(cfg.get("hung_max_cpu", 0.5))
    ignore_subs = [
        s.lower()
        for s in cfg.get("hung_ignore_substrings", ["uvicorn", "sglang", "vllm", "resource_tracker", "compile_worker"])
    ]

    script_parts = []
    if check_gpus:
        script_parts.append(
            'echo "===GPUS==="\n'
            "if command -v nvidia-smi >/dev/null 2>&1; then "
            "nvidia-smi --query-gpu=index,memory.used,memory.free,memory.total,utilization.gpu --format=csv,noheader,nounits; "
            "fi"
        )
    if disk_paths:
        safe_paths = " ".join(shlex.quote(str(p)) for p in disk_paths)
        script_parts.append(f'echo "===DISK==="\ndf -h {safe_paths} 2>/dev/null | tail -n +2')
    ps_scope = f"-u {shlex.quote(user)}" if user else "-e"
    script_parts.append(
        'echo "===PROCS==="\n'
        f"ps {ps_scope} -o pid,etimes,pcpu,pmem,cmd --sort=-etimes "
        '| grep -Ev "(sshd|bash|ps -|nvidia-smi|/usr/lib/systemd|\\(sd-pam\\)|grep -Ev)" | head -n 60'
    )
    remote_script = "\n".join(script_parts)

    cmd = ["ssh"]
    ident = str(cfg.get("identity_file", "")).strip()
    if ident:
        cmd.extend(["-i", os.path.expanduser(ident)])
    cmd.extend(["-o", "ConnectTimeout=8", "-o", "BatchMode=yes", "--", target, remote_script])

    rc, out, err = run_cmd(cmd, timeout=20)
    if rc != 0:
        return {"name": name, "target": target, "ok": False, "error": err.strip()[:300]}

    res: dict[str, Any] = {"name": name, "target": target, "ok": True, "gpus": [], "disk": [], "procs": [], "suspect_hung": []}
    sec = None
    for line in out.splitlines():
        s = line.strip()
        if s in ("===GPUS===", "===DISK===", "===PROCS==="):
            sec = s.strip("=")
            continue
        if not s:
            continue
        if sec == "GPUS":
            parts = [p.strip() for p in s.split(",")]
            if len(parts) == 5:
                try:
                    res["gpus"].append(
                        {
                            "id": int(parts[0]),
                            "used_mib": int(parts[1]),
                            "free_mib": int(parts[2]),
                            "total_mib": int(parts[3]),
                            "util_pct": int(parts[4]),
                        }
                    )
                except ValueError:
                    pass
        elif sec == "DISK":
            res["disk"].append(s)
        elif sec == "PROCS":
            if s.startswith("PID "):
                continue
            parts = s.split(None, 4)
            if len(parts) == 5:
                try:
                    rec = {
                        "pid": int(parts[0]),
                        "etimes": int(parts[1]),
                        "pcpu": float(parts[2]),
                        "pmem": float(parts[3]),
                        "cmd": parts[4][:220],
                    }
                    res["procs"].append(rec)
                    cmd_l = rec["cmd"].lower()
                    if rec["etimes"] > hung_min_s and rec["pcpu"] < hung_max_cpu and not any(ig in cmd_l for ig in ignore_subs):
                        res["suspect_hung"].append(rec)
                except ValueError:
                    pass
    return res


def is_in_quiet_hours(now: datetime, qh: dict[str, Any]) -> bool:
    if not isinstance(qh, dict) or not qh.get("enabled", False):
        return False
    start = int(qh.get("start_hour", 0)) % 24
    end = int(qh.get("end_hour", 8)) % 24
    if start == end:
        return False
    h = now.hour
    if start < end:
        return start <= h < end
    return h >= start or h < end


def normalize_tracks(tracks_cfg: Any) -> list[tuple[str, dict[str, Any]]]:
    if isinstance(tracks_cfg, dict):
        return [(k, v) for k, v in tracks_cfg.items() if isinstance(v, dict)]
    if isinstance(tracks_cfg, list):
        return [(str(t.get("key") or f"TRACK_{i}"), t) for i, t in enumerate(tracks_cfg) if isinstance(t, dict)]
    return []


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only live telemetry probe for agy-lark Watchdog.")
    parser.add_argument("--mission", default="", help="Path to mission.json")
    parser.add_argument("--list-convs", action="store_true", help="List recent live Antigravity conversations")
    parser.add_argument("--limit", type=int, default=20, help="Max conversations for --list-convs")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    parser.add_argument("--no-ssh", action="store_true", help="Skip SSH host probes")
    args = parser.parse_args()

    if args.list_convs:
        return list_conversations(args.limit, timezone(timedelta(hours=8)), args.json)

    if not args.mission:
        parser.error("either --mission <path/to/mission.json> or --list-convs is required")

    with open(args.mission, "r", encoding="utf-8") as f:
        mission = json.load(f)

    tz_offset = int(mission.get("timezone_offset_hours", 8))
    tz = timezone(timedelta(hours=tz_offset))
    now = datetime.now(tz)
    brain_dir = os.path.expanduser(mission.get("brain_dir") or "~/.gemini/antigravity-cli/brain")
    default_workspace = mission.get("workspace_root", os.getcwd())
    idle_threshold = float((mission.get("rules") or {}).get("idle_min_threshold", 15))

    cutoff_reached = False
    cutoff_iso = mission.get("cutoff_iso")
    if cutoff_iso:
        ts_cut = common.parse_iso_ts(str(cutoff_iso))
        if ts_cut is not None:
            cutoff_reached = now.timestamp() >= ts_cut

    in_quiet = is_in_quiet_hours(now, mission.get("quiet_hours", {}))

    ssh_results = []
    if not args.no_ssh:
        for hcfg in mission.get("ssh_hosts", []) or []:
            ssh_results.append(probe_ssh_host(hcfg))

    tracks_out = []
    for key, t in normalize_tracks(mission.get("tracks", {})):
        cid = str(t.get("cid", "")).strip()
        if not cid or cid.startswith("REPLACE_WITH_"):
            tracks_out.append(
                {
                    "key": key,
                    "cid": cid,
                    "name": t.get("name", key),
                    "role": t.get("role", "executor"),
                    "prev_status": t.get("status", "UNKNOWN"),
                    "auto_wake_enabled": bool(t.get("auto_wake_enabled", True)),
                    "current_stage": t.get("current_stage", ""),
                    "tag": "UNCONFIGURED",
                    "runState": "UNCONFIGURED",
                    "updated": "",
                    "idle_min": None,
                    "transcript_lines": 0,
                    "delta_lines": 0,
                    "has_done_request": False,
                    "pending_tasks": [],
                    "matched_ssh_procs": [],
                    "has_active_work": False,
                    "auto_revived": False,
                    "latest_artifacts": [],
                    "last_planner": "",
                }
            )
            continue

        live = common.probe_live_session(cid, timeout=3.0)
        rs = live["run_state"] if live else "UNKNOWN"
        ut = live["update_time"] if live else ""
        idle_min = None
        ut_local = ut
        if ut:
            ts_ut = common.parse_iso_ts(ut)
            if ts_ut is not None:
                dt = datetime.fromtimestamp(ts_ut, tz)
                ut_local = dt.strftime("%m-%d %H:%M")
                idle_min = round((now.timestamp() - ts_ut) / 60.0, 1)

        tr = inspect_transcript(brain_dir, cid, t.get("done_markers", DEFAULT_DONE_MARKERS))
        ssh_hints = [h.lower() for h in (t.get("ssh_hints") or [])]
        matched_ssh = []
        for hr in ssh_results:
            if not hr.get("ok"):
                continue
            for pr in hr.get("procs", []):
                if ssh_hints and any(h in pr["cmd"].lower() for h in ssh_hints):
                    matched_ssh.append(
                        {
                            "host": hr["name"],
                            "pid": pr["pid"],
                            "etimes": pr["etimes"],
                            "pcpu": pr["pcpu"],
                            "cmd": pr["cmd"][:120],
                        }
                    )

        has_active_work = rs == "RUN_STATE_RUNNING" or len(matched_ssh) > 0 or len(tr["pending_tasks"]) > 0
        prev_status = t.get("status", "UNKNOWN")
        prev_lines = int(t.get("last_transcript_lines", 0) or 0)
        auto_revived = prev_status == "CONVERGED_FREEZE" and (
            rs == "RUN_STATE_RUNNING" or tr["lines"] > prev_lines + 2 or len(tr["pending_tasks"]) > 0
        )

        base_root = t.get("workspace_root") or default_workspace
        artifacts = scan_latest_artifacts(t.get("artifact_globs") or [], base_root, tz, limit=2)
        auto_wake = bool(t.get("auto_wake_enabled", True))
        role = t.get("role", "executor")

        if auto_revived:
            tag = "AUTO_REVIVED"
        elif has_active_work:
            tag = "ACTIVE"
        elif prev_status == "CONVERGED_FREEZE":
            tag = "FROZEN"
        elif role == "advisor_readonly":
            tag = "ADVISOR_RO"
        elif not auto_wake:
            tag = "MANUAL_ONLY"
        elif idle_min is not None and idle_min < idle_threshold:
            tag = "RECENT_IDLE"
        else:
            tag = "IDLE_READY"

        tracks_out.append(
            {
                "key": key,
                "cid": cid,
                "name": t.get("name", key),
                "role": role,
                "prev_status": prev_status,
                "auto_wake_enabled": auto_wake,
                "current_stage": t.get("current_stage", ""),
                "tag": tag,
                "auto_revived": auto_revived,
                "runState": rs,
                "updated": ut_local,
                "idle_min": idle_min,
                "transcript_lines": tr["lines"],
                "delta_lines": tr["lines"] - prev_lines,
                "has_done_request": tr["has_done_request"],
                "pending_tasks": tr["pending_tasks"],
                "matched_ssh_procs": matched_ssh,
                "has_active_work": has_active_work,
                "latest_artifacts": artifacts,
                "last_planner": tr["last_planner"],
            }
        )

    report = {
        "probe_version": "2.2-agy-lark",
        "mission_name": mission.get("mission_name", "Autonomous Watchdog"),
        "timestamp": now.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "watchdog_status": mission.get("watchdog_status", "UNKNOWN"),
        "cutoff_iso": cutoff_iso,
        "cutoff_reached": cutoff_reached,
        "in_quiet_hours": in_quiet,
        "tracks": tracks_out,
        "ssh_hosts": ssh_results,
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(
        f"=== WATCHDOG PROBE ({report['mission_name']}) @ {report['timestamp']} "
        f"| mode={report['watchdog_status']} | cutoff={cutoff_reached} | quiet={in_quiet} ==="
    )
    if not tracks_out:
        print("  (no tracks configured in mission.json)")
    for tr in tracks_out:
        done_flag = " [DONE_REQ]" if tr["has_done_request"] else ""
        stage_s = f" stage={tr['current_stage']}" if tr["current_stage"] else ""
        print(
            f"[{tr['key']:<16}] {tr['tag']:<12} | {tr['runState']:<17} | upd={tr['updated']} (idle={tr['idle_min']}m) "
            f"| lines={tr['transcript_lines']}(+{tr['delta_lines']}) | pend={len(tr['pending_tasks'])} "
            f"| ssh={len(tr['matched_ssh_procs'])}{stage_s}{done_flag}"
        )
        for pt in tr["pending_tasks"][:2]:
            print(f"    pending: {pt['task_id']} :: {pt['desc'][:125]}")
        for mp in tr["matched_ssh_procs"][:3]:
            print(f"    ssh[{mp['host']}]: pid={mp['pid']} t={mp['etimes']}s cpu={mp['pcpu']}% {mp['cmd'][:100]}")
        for art in tr["latest_artifacts"]:
            print(f"    artifact ({art['mtime']}): {art['path']} -> {art['summary']}")
        if tr["last_planner"]:
            print(f"    last: {tr['last_planner'][:190]}")

    for hr in ssh_results:
        print(f"\n=== SSH HOST: {hr['name']} ({hr.get('target', '')}) ===")
        if hr.get("ok"):
            if hr["gpus"]:
                gpu_line = " | ".join(f"G{g['id']}:{g['free_mib']//1024}G_free({g['util_pct']}%)" for g in hr["gpus"])
                print("  GPUs:", gpu_line)
            for dl in hr["disk"]:
                print("  Disk:", dl)
            if hr["suspect_hung"]:
                print("  SUSPECT_HUNG:")
                for h in hr["suspect_hung"]:
                    print(f"    pid={h['pid']} t={h['etimes']}s cpu={h['pcpu']}% cmd={h['cmd'][:120]}")
        else:
            print("  SSH ERROR:", hr.get("error"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
