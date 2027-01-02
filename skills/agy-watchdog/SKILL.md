---
name: agy-watchdog
description: >-
  Orchestrates unattended multi-session autonomous monitoring across parallel
  Antigravity CLI (agy) conversations with goal-driven Stage-Gate progression,
  fresh-context forensic review, SSH GPU/hung-process probing, safety interlocks,
  and mobile-friendly Feishu TL;DR + A4 PDF reporting integrated cleanly with
  agy-lark (zero WebSocket conflict). Use when the user asks to monitor,
  periodically wake, review, or coordinate multiple agent sessions overnight,
  over a weekend, or during long unattended runs.
---

# `agy-watchdog` — Unattended Multi-Session Watchdog (Integrated with `agy-lark`)

Coordinate multiple parallel Antigravity CLI (`agy`) conversations unattended without prematurely freezing unfinished tracks, interrupting healthy long-running jobs, causing cross-track file/GPU collisions, or flooding mobile Feishu with walls of text.

> **Zero WebSocket Conflict**: Unlike standalone bridges, `agy-watchdog` **reuses `agy-lark`'s persistent `launchd`/`systemd` daemon**! Simply pin the Watchdog conversation in Feishu (`/pin <short_id>`), and every Feishu message from the user is instantaneously injected into this live Watchdog session via `agentapi send-message`.

## Core Principles

1. **Never disturb active work**: If a track has `RUN_STATE_RUNNING`, a pending background task/timer, or healthy remote SSH GPU processes, record telemetry only — do not wake it.
2. **Goal-driven freezing (never trust self-declared `[DONE]`)**: A worker's `[DONE]` / `[WATCHDOG_DONE]` tag is only a *request*. If the quantitative target is not met, spawn a fresh-context **Forensic Reviewer** (`invoke_subagent(TypeName="research")`) inspecting raw disk artifacts before deciding `PROCEED` vs `CONVERGED_FREEZE`.
3. **Forensic evidence overrides opinions**: Every verdict must cite raw on-disk metrics, logs, failure traces, and source code.
4. **Strict write-scope & hardware safety**: Give each track exclusive write paths and GPU/port lanes. Lock physical-hardware or human-gated tracks with `auto_wake_enabled: false`.
5. **Mobile-friendly Feishu delivery**: Short answers (`<= 4` lines, no tables) go as `--short`; progress digests, tables, and reviews go as a **2–3 line plain-language TL;DR + styled A4 PDF** via `~/.agy-lark/feishu_media.py`. Respect overnight quiet hours (`00:00–08:00`), except when the user messages first or on critical failure.

## Bundled Toolkit (Installed under `~/.agy-lark/`)

- `~/.agy-lark/init_mission.py` — Scaffold gitignored mission dir (`mission.json`, `DASHBOARD.md`, `pdfs/`), auto-inheriting Feishu config from `~/.agy-lark/config.json`.
- `~/.agy-lark/watchdog_probe.py` — Read-only live probe (`ConversationService` RPC + `transcript.jsonl` + dynamic artifact globs + SSH GPU/disk/`SUSPECT_HUNG` checks + `AUTO_REVIVED` detection).
- `~/.agy-lark/wake_session.py` — Safe cross-session wakeup via `agentapi send-message` (heredoc safe + `auto_wake_enabled` safety interlock).
- `~/.agy-lark/feishu_media.py` — Send short text, Antigravity-Preview A4 PDF (WeasyPrint or zero-dep headless Chrome), image, file, or MP4 video with automatic proxy stripping & `/tmp/feishu_stage_*` cleanup.
- References: [forensic_review_protocol.md](./references/forensic_review_protocol.md) · [report_style_guide.md](./references/report_style_guide.md)

## Workflow

### Phase 1: Mission Setup (`STANDBY`)

Store mission state in a **gitignored** scratch path (e.g., `.worklog/watchdog-<tag>/`), never in tracked repo files.

1. **Discover active Antigravity sessions**:
   ```bash
   python3 ~/.agy-lark/watchdog_probe.py --list-convs --limit 20
   ```
2. **Scaffold the mission folder**:
   ```bash
   python3 ~/.agy-lark/init_mission.py \
     --dir "<mission_dir>" \
     --name "<Mission Name>" \
     --workspace "<workspace_root>" \
     --cutoff "2027-01-03T09:00:00+08:00"
   ```
3. **Configure `tracks` & `ssh_hosts` in `<mission_dir>/mission.json`**:
   - Assign `cid`, `name`, `role` (`executor` | `manual_only` | `advisor_readonly`), `auto_wake_enabled`, `write_scope`, `compute_lane`, `stages`, `ssh_hints`, `artifact_globs`.
   - Lock manual/hardware tracks with `auto_wake_enabled: false`.
4. **Verify read-only telemetry**:
   ```bash
   python3 ~/.agy-lark/watchdog_probe.py --mission "<mission_dir>/mission.json"
   ```
5. **Confirm mission plan with the user** and tell them they can send `/pin <watchdog_short_id>` in Feishu so all Feishu messages route instantaneously to this Watchdog session.

### Phase 2: Arm Patrol Cadence

1. Schedule recurring patrols with the `schedule` tool (never a shell `sleep` loop), e.g., `CronExpression: "0 */2 * * *"` with `MaxIterations` slightly past `cutoff_iso`.
2. Update `watchdog_status` to `"ARMED"` in `mission.json`.
3. Do NOT start a second `lark-cli event consume` daemon — `agy-lark`'s `launchd` bridge already forwards Feishu messages straight into this pinned Watchdog session!

### Phase 3: Each Patrol Tick

1. Run read-only probe:
   ```bash
   python3 ~/.agy-lark/watchdog_probe.py --mission "<mission_dir>/mission.json"
   ```
2. Re-activate any `AUTO_REVIVED` track (previously frozen track restarted by the user).
3. Check SSH GPU VRAM, disk headroom, and `SUSPECT_HUNG` processes before waking compute-heavy tracks.
4. For every `IDLE_READY` track (`auto_wake_enabled: true`, idle ≥ threshold, no active work):
   - Follow [forensic_review_protocol.md](./references/forensic_review_protocol.md): spawn a fresh `invoke_subagent(TypeName="research")` Forensic Reviewer whenever targets are unmet (even if worker wrote `[DONE]`).
   - Wake with `wake_session.py` + single-quoted heredoc (`<<'EOF'`):
     ```bash
     python3 ~/.agy-lark/wake_session.py \
       --mission "<mission_dir>/mission.json" \
       --track "<TRACK_KEY>" \
       --title "[Watchdog] Stage N Next Step" <<'EOF'
     <Structured wakeup prompt with verified facts, write scope, compute lane, and 2 verification questions>
     EOF
     ```
5. Update `mission.json` and `DASHBOARD.md`.
6. Notify via `~/.agy-lark/feishu_media.py` (skip routine pushes during `quiet_hours`; always send on critical failure, breakthrough, or user-initiated Feishu query):
   ```bash
   python3 ~/.agy-lark/feishu_media.py \
     --mission "<mission_dir>/mission.json" \
     --pdf-title "<Patrol Digest Title>" \
     --tldr "<2-3 line plain-language TL;DR>" <<'EOF'
   <Clean executive Markdown report>
   EOF
   ```

### Phase 4: Cutoff & Handover

When `cutoff_reached` becomes `true`:
1. Do not launch new multi-hour runs; let healthy jobs finish and record PIDs/ETAs.
2. Mark `watchdog_status: "COMPLETED"`, update Final Handover in `DASHBOARD.md`, send the Final Wrap-Up PDF via `feishu_media.py`, and cancel the remaining patrol schedule (`manage_task`).
