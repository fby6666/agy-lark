#!/usr/bin/env python3
"""Smart mobile-friendly Feishu delivery, Antigravity-Preview A4 PDF export, and staged media upload.

Zero required third-party Python dependencies:
- Uses `weasyprint` + `markdown` when installed.
- Falls back seamlessly to a stdlib Markdown->HTML renderer + headless Chrome/Chromium/Edge on macOS/Linux.
- Falls back gracefully to clean Markdown chat text when no PDF engine is available.
- Strips HTTP(S)/ALL proxy env vars before invoking `lark-cli`.
- Stages attachments in `/tmp/feishu_stage_*` with automatic cleanup.
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

MAX_FEISHU_VIDEO_BYTES = 30 * 1024 * 1024

CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
)

ANTIGRAVITY_CSS_TEMPLATE = """
@page {
  size: A4;
  margin: 15mm 14mm 17mm 14mm;
  @top-right {
    content: string(doc-stamp);
    font-family: "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "WenQuanYi Micro Hei", sans-serif;
    font-size: 8.5pt;
    color: #6b7280;
  }
  @bottom-center {
    content: "__BRAND_CSS__  ·  第 " counter(page) " / " counter(pages) " 页";
    font-family: "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "WenQuanYi Micro Hei", sans-serif;
    font-size: 8.5pt;
    color: #6b7280;
  }
}

* { box-sizing: border-box; }

body {
  font-family: "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "WenQuanYi Micro Hei", "WenQuanYi Zen Hei", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  font-size: 10.2pt;
  line-height: 1.62;
  color: #1f2937;
  margin: 0;
  padding: 0;
  word-wrap: break-word;
  -webkit-print-color-adjust: exact;
  print-color-adjust: exact;
}

.doc-stamp {
  string-set: doc-stamp content();
  display: none;
}

.header-banner {
  background: linear-gradient(135deg, #0f172a 0%, #1e3a5f 100%);
  color: #ffffff;
  padding: 14px 18px;
  border-radius: 8px;
  margin-bottom: 14px;
}
.header-banner .title {
  font-size: 14.5pt;
  font-weight: 700;
  margin: 0 0 4px 0;
  letter-spacing: 0.2px;
}
.header-banner .meta {
  font-size: 8.8pt;
  color: #cbd5e1;
  margin: 0;
}

h1 {
  font-size: 14pt;
  color: #0f172a;
  border-bottom: 2px solid #e2e8f0;
  padding-bottom: 5px;
  margin: 18px 0 10px 0;
  page-break-after: avoid;
}
h2 {
  font-size: 12pt;
  color: #1e3a8a;
  border-left: 4px solid #2563eb;
  padding-left: 9px;
  margin: 15px 0 8px 0;
  page-break-after: avoid;
}
h3, h4 {
  font-size: 10.6pt;
  color: #0f172a;
  margin: 12px 0 6px 0;
  page-break-after: avoid;
}

p { margin: 6px 0; }
ul, ol { margin: 5px 0 8px 0; padding-left: 20px; }
li { margin: 3px 0; }

blockquote {
  margin: 10px 0;
  padding: 8px 12px;
  background: #f8fafc;
  border-left: 3.5px solid #3b82f6;
  border-radius: 0 6px 6px 0;
  color: #334155;
  font-size: 9.5pt;
}

code {
  font-family: "SF Mono", "Menlo", "Monaco", "Noto Sans Mono CJK SC", "DejaVu Sans Mono", monospace;
  font-size: 8.4pt;
  background: #f1f5f9;
  color: #0f172a;
  padding: 1px 4px;
  border-radius: 3px;
  overflow-wrap: anywhere;
  word-break: break-word;
}

pre {
  background: #0f172a;
  color: #e2e8f0;
  padding: 10px 12px;
  border-radius: 6px;
  font-size: 8.3pt;
  line-height: 1.45;
  white-space: pre-wrap;
  word-break: break-word;
  page-break-inside: avoid;
}
pre code {
  background: transparent;
  color: inherit;
  padding: 0;
}

table {
  width: 100%;
  border-collapse: collapse;
  margin: 10px 0 14px 0;
  font-size: 8.4pt;
  line-height: 1.42;
  table-layout: fixed;
}
thead { display: table-header-group; }
tr { page-break-inside: avoid; }
th {
  background: #eff6ff;
  color: #1e3a8a;
  font-weight: 700;
  text-align: left;
  padding: 5px 6px;
  border: 1px solid #cbd5e1;
  overflow-wrap: anywhere;
  word-break: break-word;
}
td {
  padding: 5px 6px;
  border: 1px solid #e2e8f0;
  vertical-align: top;
  overflow-wrap: anywhere;
  word-break: break-word;
}
td code { word-break: break-all; }
tbody tr:nth-child(even) { background: #f8fafc; }

.badge-ok { color: #15803d; font-weight: 700; }
.badge-warn { color: #b45309; font-weight: 700; }
.badge-err { color: #b91c1c; font-weight: 700; }
.badge-run { color: #1d4ed8; font-weight: 700; }

hr {
  border: none;
  border-top: 1px solid #e2e8f0;
  margin: 14px 0;
}

a {
  color: #2563eb;
  text-decoration: none;
}

.page-footer {
  margin-top: 18px;
  padding-top: 8px;
  border-top: 1px solid #e2e8f0;
  font-size: 8.2pt;
  color: #64748b;
  text-align: right;
}
"""

_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")


def strip_proxy_env(env: Optional[dict[str, str]] = None) -> dict[str, str]:
    out = dict(os.environ if env is None else env)
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        out.pop(k, None)
    return out


def find_chrome_binary() -> Optional[str]:
    for cand in CHROME_CANDIDATES:
        if os.path.isabs(cand):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
        else:
            found = shutil.which(cand)
            if found:
                return found
    return None


def has_markdown_table(md_text: str) -> bool:
    lines = (md_text or "").splitlines()
    for i in range(1, len(lines)):
        if "|" in lines[i - 1] and _TABLE_SEP_RE.match(lines[i]):
            return True
    return False


def should_send_as_pdf(
    md_text: str,
    report_mode: str = "smart",
    max_chat_chars: int = 680,
    max_chat_lines: int = 12,
) -> bool:
    mode = (report_mode or "smart").strip().lower()
    text = (md_text or "").strip()
    if not text or mode == "text":
        return False
    if mode == "pdf":
        return len(text) >= 120 or "\n" in text
    if has_markdown_table(text):
        return True
    non_empty_lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(text) > max_chat_chars or len(non_empty_lines) > max_chat_lines:
        return True
    headings = sum(1 for ln in non_empty_lines if re.match(r"^#{1,3}\s+", ln))
    if headings >= 2 and len(text) > 360:
        return True
    return False


def build_mobile_tldr(md_text: str, max_lines: int = 3, max_chars: int = 240) -> str:
    """Extract a crisp 2-3 line plain-language TL;DR suitable for mobile Feishu chat."""
    cleaned = re.sub(r"\[([^\]]+)\]\(file://[^)]+\)", r"\1", md_text or "")
    cleaned = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", cleaned)

    picks: list[str] = []
    in_code = False
    for raw in cleaned.splitlines():
        s = raw.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not s:
            continue
        # Skip horizontal rules and markdown table rows
        if re.match(r"^[-*_]{3,}$", s) or (s.startswith("|") and s.endswith("|")) or _TABLE_SEP_RE.match(s):
            continue
        # Strip markdown prefixes
        plain = re.sub(r"^#{1,6}\s*", "", s)
        plain = re.sub(r"^>\s*", "", plain)
        plain = re.sub(r"^[-*•]\s+", "• ", plain)
        plain = re.sub(r"\*\*(.+?)\*\*", r"\1", plain)
        plain = re.sub(r"`([^`]+)`", r"\1", plain)
        plain = re.sub(r"\s+", " ", plain).strip()
        if len(plain) < 4:
            continue
        picks.append(plain)
        if len(picks) >= max_lines:
            break

    if not picks:
        fallback = re.sub(r"\s+", " ", cleaned).strip()
        return fallback[:max_chars] + ("…" if len(fallback) > max_chars else "")

    joined = "\n".join(picks)
    if len(joined) > max_chars:
        joined = joined[: max_chars - 1].rstrip() + "…"
    return joined


def sanitize_md_for_pdf(md_text: str) -> str:
    md_text = re.sub(r"\[([^\]]+)\]\(file://[^)]+\)", r"`\1`", md_text or "")
    replacements = {
        "✅": "[[BADGE_OK]]",
        "🟢": "[[BADGE_OK]]",
        "❌": "[[BADGE_ERR]]",
        "🔴": "[[BADGE_ERR]]",
        "⚠️": "[[BADGE_WARN]]",
        "⚠": "[[BADGE_WARN]]",
        "🚧": "[[BADGE_RUN]]",
        "⏳": "[[BADGE_WAIT]]",
        "⌛": "[[BADGE_WAIT]]",
        "⏱️": "[[BADGE_TIME]]",
        "⏱": "[[BADGE_TIME]]",
        "🟡": "[[BADGE_WAIT]]",
        "🟦": "[[BADGE_STANDBY]]",
    }
    for k, v in replacements.items():
        md_text = md_text.replace(k, v)
    md_text = re.sub(r"[\U0001F000-\U0001FFFF\uFE0F\u200D\u2600-\u27BF\u2300-\u23FF]", "", md_text)
    return md_text


def _restore_badges(html_str: str) -> str:
    badge_map = {
        "[[BADGE_OK]]": '<span class="badge-ok">[OK]</span>',
        "[[BADGE_ERR]]": '<span class="badge-err">[FAIL]</span>',
        "[[BADGE_WARN]]": '<span class="badge-warn">[WARN]</span>',
        "[[BADGE_RUN]]": '<span class="badge-run">[RUN]</span>',
        "[[BADGE_WAIT]]": '<span class="badge-warn">[WAIT]</span>',
        "[[BADGE_TIME]]": '<span class="badge-warn">[TIME]</span>',
        "[[BADGE_STANDBY]]": '<span class="badge-run">[STANDBY]</span>',
    }
    for token, html_badge in badge_map.items():
        html_str = html_str.replace(token, html_badge)
    return html_str


def _render_inline_md(text: str) -> str:
    # Extract inline code spans first so inner chars stay untouched
    code_spans: list[str] = []

    def _save_code(m: re.Match[str]) -> str:
        idx = len(code_spans)
        code_spans.append(f"<code>{html_lib.escape(m.group(1))}</code>")
        return f"\x00CODE{idx}\x00"

    work = re.sub(r"`([^`]+)`", _save_code, text)
    work = html_lib.escape(work)
    # Links [label](https://...)
    work = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        lambda m: f'<a href="{m.group(2)}">{m.group(1)}</a>',
        work,
    )
    work = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", work)
    work = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", work)
    for idx, snippet in enumerate(code_spans):
        work = work.replace(f"\x00CODE{idx}\x00", snippet)
    return _restore_badges(work)


def _split_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def markdown_to_html(md_text: str) -> str:
    """Convert Markdown to HTML using `markdown` pkg if available, else zero-dep stdlib parser."""
    clean_md = sanitize_md_for_pdf(md_text)
    try:
        import markdown as md_lib  # type: ignore[import-not-found]

        body = md_lib.markdown(
            clean_md,
            extensions=["tables", "fenced_code", "nl2br", "sane_lists"],
        )
        return _restore_badges(body)
    except Exception:
        pass

    lines = clean_md.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            out.append(f"<pre><code>{html_lib.escape(chr(10).join(code_lines))}</code></pre>")
            continue

        # Horizontal rule
        if re.match(r"^[-*_]{3,}$", stripped):
            out.append("<hr />")
            i += 1
            continue

        # Heading
        hm = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if hm:
            lvl = len(hm.group(1))
            out.append(f"<h{lvl}>{_render_inline_md(hm.group(2).strip())}</h{lvl}>")
            i += 1
            continue

        # Table (header + separator + rows)
        if "|" in stripped and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
            headers = _split_table_row(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1
            th_html = "".join(f"<th>{_render_inline_md(h)}</th>" for h in headers)
            tr_htmls = []
            for row in rows:
                padded = row + [""] * max(0, len(headers) - len(row))
                tds = "".join(f"<td>{_render_inline_md(c)}</td>" for c in padded[: len(headers)])
                tr_htmls.append(f"<tr>{tds}</tr>")
            out.append(f"<table><thead><tr>{th_html}</tr></thead><tbody>{''.join(tr_htmls)}</tbody></table>")
            continue

        # Blockquote
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            inner = "<br/>".join(_render_inline_md(x) for x in q_lines)
            out.append(f"<blockquote>{inner}</blockquote>")
            continue

        # Unordered list
        if re.match(r"^[-*•]\s+", stripped):
            items: list[str] = []
            while i < n and re.match(r"^\s*[-*•]\s+", lines[i]):
                item_txt = re.sub(r"^\s*[-*•]\s+", "", lines[i])
                items.append(f"<li>{_render_inline_md(item_txt)}</li>")
                i += 1
            out.append(f"<ul>{''.join(items)}</ul>")
            continue

        # Ordered list
        if re.match(r"^\d+[.)]\s+", stripped):
            items = []
            while i < n and re.match(r"^\s*\d+[.)]\s+", lines[i]):
                item_txt = re.sub(r"^\s*\d+[.)]\s+", "", lines[i])
                items.append(f"<li>{_render_inline_md(item_txt)}</li>")
                i += 1
            out.append(f"<ol>{''.join(items)}</ol>")
            continue

        # Paragraph
        p_lines: list[str] = [stripped]
        i += 1
        while i < n:
            nxt = lines[i].strip()
            if (
                not nxt
                or nxt.startswith(("```", ">", "#"))
                or re.match(r"^[-*•]\s+", nxt)
                or re.match(r"^\d+[.)]\s+", nxt)
                or re.match(r"^[-*_]{3,}$", nxt)
                or ("|" in nxt and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]))
            ):
                break
            p_lines.append(nxt)
            i += 1
        out.append(f"<p>{'<br/>'.join(_render_inline_md(x) for x in p_lines)}</p>")

    return "\n".join(out)


def build_report_html(md_text: str, title: str, brand: str, tz_offset_hours: int = 8) -> str:
    tz = timezone(timedelta(hours=tz_offset_hours))
    now_str = f"{datetime.now(tz).strftime('%Y-%m-%d %H:%M')} UTC{tz_offset_hours:+d}"
    body_html = markdown_to_html(md_text)
    safe_title = html_lib.escape(title)
    safe_brand = html_lib.escape(brand)
    css_brand = brand.replace("\\", "\\\\").replace('"', '\\"')
    css = ANTIGRAVITY_CSS_TEMPLATE.replace("__BRAND_CSS__", css_brand)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>{safe_title}</title>
<style>{css}</style>
</head>
<body>
  <div class="doc-stamp">{safe_title} · {html_lib.escape(now_str)}</div>
  <div class="header-banner">
    <div class="title">{safe_title}</div>
    <div class="meta">生成时间：{html_lib.escape(now_str)} &nbsp;|&nbsp; {safe_brand}</div>
  </div>
  {body_html}
  <div class="page-footer">{safe_brand} · {html_lib.escape(now_str)}</div>
</body>
</html>"""


def render_markdown_to_pdf(
    md_text: str,
    title: str,
    out_pdf_path: str,
    brand: str = "agy-lark",
    tz_offset_hours: int = 8,
    timeout: int = 12,
    logger: Optional[logging.Logger] = None,
) -> Optional[str]:
    """Render Markdown to an A4 PDF via WeasyPrint or headless Chrome/Chromium. Returns path or None."""
    out_path = os.path.abspath(out_pdf_path)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    doc_html = build_report_html(md_text, title=title, brand=brand, tz_offset_hours=tz_offset_hours)

    # Engine 1: WeasyPrint (if installed)
    try:
        import weasyprint  # type: ignore[import-not-found]

        weasyprint.HTML(string=doc_html).write_pdf(out_path)
        if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
            return out_path
    except ImportError:
        pass
    except Exception as exc:
        if logger:
            logger.warning("weasyprint render failed, trying headless Chrome: %s", exc)

    # Engine 2: Headless Chrome / Chromium / Edge (zero Python deps on macOS/Linux)
    chrome = find_chrome_binary()
    if not chrome:
        if logger:
            logger.info("no PDF engine available (neither weasyprint nor Chrome); using text fallback")
        return None

    tmp_dir = tempfile.mkdtemp(prefix="agy_pdf_", dir="/tmp")
    try:
        html_path = os.path.join(tmp_dir, "report.html")
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(doc_html)
        file_url = Path(html_path).as_uri()
        for idx, headless_flag in enumerate(("--headless=new", "--headless")):
            cmd = [
                chrome,
                headless_flag,
                "--disable-gpu",
                "--no-sandbox",
                "--no-pdf-header-footer",
                f"--print-to-pdf={out_path}",
                file_url,
            ]
            try:
                res = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=timeout,
                    env=strip_proxy_env(),
                )
                if res.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                    return out_path
                # Only retry legacy `--headless` when Chrome failed fast (e.g. unrecognized flag)
                if idx == 0 and "headless" not in (res.stderr or "").lower():
                    return None
            except subprocess.TimeoutExpired:
                if logger:
                    logger.warning("chrome %s render timed out after %ds", headless_flag, timeout)
                return None
            except Exception as exc:
                if logger:
                    logger.warning("chrome %s render failed: %s", headless_flag, exc)
                return None
        return None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def slugify(s: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]+", "_", s or "").strip("_")
    return cleaned[:42] or "report"


def stage_and_send_media(
    lark_bin: str,
    *,
    user_id: str = "",
    chat_id: str = "",
    flag: str,
    src_path: str,
    extra_files: Optional[dict[str, str]] = None,
    timeout: int = 25,
    env: Optional[dict[str, str]] = None,
    logger: Optional[logging.Logger] = None,
) -> Optional[str]:
    """Copy attachments to /tmp/feishu_stage_* and send via lark-cli (proxy stripped, auto cleanup)."""
    if not os.path.isfile(src_path):
        if logger:
            logger.warning("media file not found: %s", src_path)
        return None
    if not chat_id and not user_id:
        return None

    recipient = ["--chat-id", chat_id] if chat_id else ["--user-id", user_id]
    stage_dir = tempfile.mkdtemp(prefix="feishu_stage_", dir="/tmp")
    try:
        main_base = os.path.basename(src_path)
        shutil.copy2(src_path, os.path.join(stage_dir, main_base))
        cmd = [lark_bin, "im", "+messages-send", "--as", "bot", *recipient, flag, main_base]
        for extra_flag, extra_src in (extra_files or {}).items():
            if not os.path.isfile(extra_src):
                return None
            ext_base = os.path.basename(extra_src)
            if ext_base == main_base:
                ext_base = f"aux_{ext_base}"
            shutil.copy2(extra_src, os.path.join(stage_dir, ext_base))
            cmd.extend([extra_flag, ext_base])

        run_env = strip_proxy_env(env)
        try:
            res = subprocess.run(
                cmd,
                cwd=stage_dir,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                env=run_env,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            if logger:
                logger.warning("stage_and_send_media exception: %s", exc)
            return None
        if res.returncode == 0:
            try:
                data = json.loads(res.stdout)
                return (data.get("data") or {}).get("message_id") or "ok"
            except Exception:
                m = re.search(r'"message_id"\s*:\s*"(om_[^"]+)"', res.stdout or "")
                return m.group(1) if m else "ok"
        if logger:
            logger.warning("stage_and_send_media failed (%s): %s %s", res.returncode, res.stdout[:200], res.stderr[:200])
        return None
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def prepare_video_cover(video_path: str, cover_path: str, work_dir: str) -> str:
    out_jpg = os.path.join(work_dir, "video_cover.jpg")
    if cover_path:
        if not os.path.isfile(cover_path):
            raise FileNotFoundError(f"cover image not found: {cover_path}")
        try:
            from PIL import Image  # type: ignore[import-not-found]

            with Image.open(cover_path) as im:
                im = im.convert("RGB")
                im.thumbnail((1280, 720))
                im.save(out_jpg, format="JPEG", quality=82)
            return out_jpg
        except ImportError:
            shutil.copy2(cover_path, out_jpg)
            return out_jpg

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        for extra in (["-ss", "00:00:01"], []):
            p = subprocess.run(
                [ffmpeg, "-y", "-i", video_path, *extra, "-vframes", "1", "-vf", "scale='min(1280,iw)':-2", out_jpg],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            if p.returncode == 0 and os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 0:
                return out_jpg
    raise RuntimeError(
        "Feishu --video requires --video-cover <img_path> (or `ffmpeg` installed for auto-extraction)."
    )


def _load_default_open_id_and_lark_bin(mission_path: str) -> tuple[str, str, str, str, int]:
    """Resolve (user_id, lark_bin, brand, pdf_dir, tz_offset) from mission.json or ~/.agy-lark/config.json."""
    user_id = ""
    lark_bin = shutil.which("lark-cli") or "lark-cli"
    brand = "agy-lark"
    tz_offset = 8
    pdf_dir = os.path.join(os.path.expanduser(os.environ.get("AGY_LARK_HOME", "~/.agy-lark")), "pdfs")

    # 1. Load ~/.agy-lark/config.json defaults if present
    agy_cfg_path = Path(os.environ.get("AGY_LARK_HOME", str(Path.home() / ".agy-lark"))).expanduser() / "config.json"
    if agy_cfg_path.is_file():
        try:
            acfg = json.loads(agy_cfg_path.read_text(encoding="utf-8"))
            user_id = str(acfg.get("notify_open_id") or "")
            lark_bin = str(acfg.get("lark_bin") or lark_bin)
            tz_offset = int(acfg.get("timezone_offset_hours", tz_offset))
        except Exception:
            pass

    # 2. Override with mission.json if supplied
    if mission_path and os.path.isfile(mission_path):
        try:
            mcfg = json.loads(Path(mission_path).read_text(encoding="utf-8"))
            fcfg = mcfg.get("feishu") if isinstance(mcfg.get("feishu"), dict) else {}
            if fcfg.get("target_open_id"):
                user_id = str(fcfg["target_open_id"])
            if mcfg.get("mission_name"):
                brand = str(mcfg["mission_name"])
            if "timezone_offset_hours" in mcfg:
                tz_offset = int(mcfg["timezone_offset_hours"])
            raw_pdf = fcfg.get("pdf_dir", "pdfs")
            mdir = os.path.dirname(os.path.abspath(mission_path))
            pdf_dir = raw_pdf if os.path.isabs(raw_pdf) else os.path.join(mdir, raw_pdf)
        except Exception:
            pass

    return user_id.strip(), lark_bin, brand, pdf_dir, tz_offset


def _send_text_cli(lark_bin: str, text: str, user_id: str, chat_id: str, as_markdown: bool = False) -> int:
    recipient = ["--chat-id", chat_id] if chat_id else ["--user-id", user_id]
    flag = "--markdown" if as_markdown else "--text"
    cmd = [lark_bin, "im", "+messages-send", "--as", "bot", *recipient, flag, "-"]
    p = subprocess.run(cmd, input=text, env=strip_proxy_env(), text=True)
    return p.returncode


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Feishu sender with Antigravity-Preview A4 PDF export & staged media upload."
    )
    parser.add_argument("--mission", default="", help="Optional mission.json path")
    parser.add_argument("--user-id", default="", help="Override Feishu user open_id")
    parser.add_argument("--chat-id", default="", help="Send to a Feishu chat_id instead of user open_id")
    parser.add_argument("--brand", default="", help="Header/footer brand label in PDF")
    parser.add_argument("--short", action="store_true", help="Send a short plain text message")
    parser.add_argument("--pdf-title", default="", help="Render Markdown to A4 PDF with this title")
    parser.add_argument("--md-file", default="", help="Read Markdown from file for PDF export")
    parser.add_argument("--pdf-out", default="", help="Explicit output PDF path")
    parser.add_argument("--tldr", default="", help="Short 2-3 line TL;DR sent in chat alongside attachment")
    parser.add_argument("--video", default="", help="Send MP4 video (<=30MB)")
    parser.add_argument("--video-cover", default="", help="Optional cover image for --video")
    parser.add_argument("--image", default="", help="Send image attachment")
    parser.add_argument("--file", default="", help="Send generic file attachment")
    parser.add_argument("--no-send", action="store_true", help="Render only; do not send to Feishu")
    parser.add_argument("message", nargs="*")
    args = parser.parse_args()

    def_uid, lark_bin, def_brand, pdf_dir, tz_offset = _load_default_open_id_and_lark_bin(args.mission)
    uid = (args.user_id or def_uid or os.environ.get("WATCHDOG_FEISHU_USER_ID", "")).strip()
    cid = args.chat_id.strip()
    brand = (args.brand or def_brand).strip()

    if args.pdf_title or args.md_file:
        if args.md_file:
            md_text = Path(args.md_file).read_text(encoding="utf-8")
        elif args.message:
            md_text = " ".join(args.message)
        else:
            md_text = sys.stdin.read()
        md_text = md_text.strip()
        if not md_text:
            print("ERROR: empty markdown content for PDF", file=sys.stderr)
            return 2

        title = args.pdf_title or Path(args.md_file or "Report").stem
        if args.pdf_out:
            pdf_path = os.path.abspath(args.pdf_out)
        else:
            ts = datetime.now(timezone(timedelta(hours=tz_offset))).strftime("%Y%m%d_%H%M")
            pdf_path = os.path.join(pdf_dir, f"{ts}_{slugify(title)}.pdf")

        rendered = render_markdown_to_pdf(md_text, title=title, out_pdf_path=pdf_path, brand=brand, tz_offset_hours=tz_offset)
        if not rendered:
            print("ERROR: no PDF renderer available (install weasyprint or Chrome)", file=sys.stderr)
            return 1
        print(f"PDF_RENDERED: {rendered} ({os.path.getsize(rendered) / 1024.0:.1f} KB)", flush=True)
        if args.no_send:
            return 0
        if args.tldr.strip():
            rc1 = _send_text_cli(lark_bin, args.tldr.strip(), uid, cid, as_markdown=False)
            if rc1 != 0:
                return rc1
        ok = stage_and_send_media(lark_bin, user_id=uid, chat_id=cid, flag="--file", src_path=rendered)
        return 0 if ok else 1

    if args.video:
        if not os.path.isfile(args.video):
            print(f"ERROR: video not found: {args.video}", file=sys.stderr)
            return 2
        if os.path.getsize(args.video) > MAX_FEISHU_VIDEO_BYTES:
            print("ERROR: video exceeds Feishu 30 MB bot cap", file=sys.stderr)
            return 2
        tmp_cov = tempfile.mkdtemp(prefix="feishu_cov_", dir="/tmp")
        try:
            cover = prepare_video_cover(args.video, args.video_cover, tmp_cov)
            if args.no_send:
                print(f"VIDEO_READY: {args.video}, cover={cover}")
                return 0
            if args.tldr.strip():
                rc1 = _send_text_cli(lark_bin, args.tldr.strip(), uid, cid, as_markdown=False)
                if rc1 != 0:
                    return rc1
            ok = stage_and_send_media(
                lark_bin,
                user_id=uid,
                chat_id=cid,
                flag="--video",
                src_path=args.video,
                extra_files={"--video-cover": cover},
            )
            return 0 if ok else 1
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        finally:
            shutil.rmtree(tmp_cov, ignore_errors=True)

    if args.image or args.file:
        flag = "--image" if args.image else "--file"
        path = args.image or args.file
        if args.no_send:
            print(f"MEDIA_READY: {flag} {path}")
            return 0
        if args.tldr.strip():
            rc1 = _send_text_cli(lark_bin, args.tldr.strip(), uid, cid, as_markdown=False)
            if rc1 != 0:
                return rc1
        ok = stage_and_send_media(lark_bin, user_id=uid, chat_id=cid, flag=flag, src_path=path)
        return 0 if ok else 1

    text = (" ".join(args.message) if args.message else sys.stdin.read()).strip()
    if not text:
        parser.print_help(sys.stderr)
        return 2
    if args.no_send:
        print(f"TEXT_READY: {len(text)} chars")
        return 0
    return _send_text_cli(lark_bin, text, uid, cid, as_markdown=not args.short)


if __name__ == "__main__":
    sys.exit(main())
