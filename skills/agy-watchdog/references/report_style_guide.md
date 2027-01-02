# Executive Reporting & Mobile Feishu Style Guide

Follow these rules for all user-facing updates (`DASHBOARD.md`, Feishu chat replies, PDF reports, and handover summaries).

## 1. Plain-Language Mobile Clarity

Users reading Feishu on their phone want fast situational awareness, **not** raw terminal dumps or UUID walls:

- **Lead with the conclusion**: What worked, what failed, and whether any human decision is needed.
- **No raw UUIDs or long absolute paths in chat prose**: Keep tables concise (`<= 5` columns) inside A4 PDFs.
- **Answer the 4 core executive questions** in patrol/handover digests:
  1. **Overall goal**: What is each track targeting?
  2. **Verified done**: Concrete metrics from raw artifacts.
  3. **Running right now**: Active jobs, GPUs, ETA.
  4. **What's next**: Next automatic action or human decision needed.

## 2. Feishu Delivery Matrix (`~/.agy-lark/feishu_media.py`)

| Content Type | Mode | Command Pattern |
| :--- | :--- | :--- |
| **Quick answer / alert** (`<= 4` lines, no tables) | Plain chat text (`--short`) | `python3 ~/.agy-lark/feishu_media.py --mission <m> --short <<'EOF'` |
| **Patrol digest / table / review** (`> 4` lines or tables) | **2–3 line TL;DR + styled A4 PDF** | `python3 ~/.agy-lark/feishu_media.py --mission <m> --pdf-title "<Title>" --tldr "<2-3 lines>" <<'EOF'` |
| **Chart / screenshot** | Native Feishu image | `python3 ~/.agy-lark/feishu_media.py --mission <m> --image <png> --tldr "<1-2 lines>"` |
| **Demo / rollout video** (`<= 30 MB` `.mp4`) | Native Feishu video | `python3 ~/.agy-lark/feishu_media.py --mission <m> --video <mp4> --video-cover <png> --tldr "<1-2 lines>"` |

## 3. Quiet Hours

- Default `00:00–08:00` local time: routine patrol ticks still probe, review, and wake workers, and update `DASHBOARD.md`, while suppressing routine Feishu pushes.
- **Always bypass quiet hours** for live user Feishu questions, critical failures/blockers, or final handover.
