# Forensic Review Protocol & Goal-Driven Freeze Rules

Use this protocol whenever an `auto_wake_enabled: true` execution track enters `IDLE_READY` (idle past the configured threshold with no active session turn, pending background task, or healthy remote SSH job).

---

## 1. Goal-Driven Freeze Truth Table

> **Core rule**: `[DONE]` or `[WATCHDOG_DONE]` in a worker's reply is only a *request to close*, never an automatic freeze trigger.

| Track Situation | Independent Review Required? | Allowed Verdicts & Actions |
| :--- | :---: | :--- |
| **Current stage hard target met, no next stage** | Lightweight verification (read raw JSON/metrics + test output) | Verified → **`CONVERGED_FREEZE`** (lock in verified gains) |
| **Current stage hard target met, next stage exists** | Yes (verify metrics + check next-stage prerequisites & infra headroom) | Verified → **`STAGE_ADVANCE`** (unlock next stage and wake worker) |
| **Current stage hard target NOT met** *(even if worker claimed `[DONE]`)* | **Mandatory** fresh-context Forensic Reviewer (`invoke_subagent(TypeName="research")`) reading raw failure logs, artifacts, and source code | • **Class-A fixable engineering/data/config bug found** → **`PROCEED`**<br>• **2 consecutive independent rounds** ruled out Class-A bugs with no statistical gain (**Class-B paradigm wall**) → **`CONVERGED_FREEZE`**<br>• Needs physical hardware, external weights, or human tradeoff → **`BLOCKED_NEED_HUMAN`** |
| **Preemption / hung process** (`> hung_min_seconds` & `< hung_max_cpu%`) | Inspect error logs & exit codes | Same failure `< max_same_failure_retries` (default 2) → wake to recover; `>= 2` → circuit-break as **`PAUSED_NEED_HUMAN`** |

---

## 2. Class-A vs. Class-B Root-Cause Taxonomy

- **Class-A (Fixable Engineering / Data / Harness / Eval Bug — MUST `PROCEED`)**:
  - Train/eval mismatch, wrong checkpoint/config, verifier bug, timeout too short, silent exception, corrupted cache/data, or trivially fixable hyperparameter collapse.
- **Class-B (Verified Paradigm / Representation Ceiling — Eligible for Freeze After 2 Rounds)**:
  - Code, data pipeline, and eval harness independently verified bug-free across 2 consecutive targeted rounds, yet metrics plateau with zero lift.

---

## 3. Standard Forensic Reviewer Prompt Template

Spawn a **fresh** `invoke_subagent(TypeName="research", Role="<TRACK_KEY> Forensic Reviewer")` per review:

```markdown
You are an independent, fresh-context Forensic Reviewer auditing track `<TRACK_KEY>` (`<Track Name>`).
Do NOT trust the worker's self-reported conclusions; verify everything from raw files on disk.

## Context
- Track CID: `<cid>` (transcript: `~/.gemini/antigravity-cli/brain/<cid>/.system_generated/logs/transcript.jsonl`)
- Current stage & target: `<stage_name>` — `<quantitative pass criteria>`
- Previous Class-B consecutive count: `<0 or 1>`
- Write scope: `<paths>`
- Candidate artifacts to inspect first: `<latest report.json / logs / code files>`

## Required 4-Part Output Format
1. **Verdict (MUST be first line)**: `PROCEED` | `STAGE_ADVANCE` | `CONVERGED_FREEZE` | `BLOCKED_NEED_HUMAN`
2. **Verified Facts (from raw disk artifacts)**: exact file paths, sample counts (`N`), metrics vs. baseline.
3. **Forensic Diagnosis & Root Cause**: concrete Class-A vs. Class-B analysis citing exact code lines or logs.
4. **Next-Round Action Plan & 2 Mandatory Verification Questions**: minimal next fix/experiment, scope boundaries, and 2 concrete evidence questions the worker must answer on completion.
```
