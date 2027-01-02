#!/usr/bin/env python3
"""Tests for agy-lark v2 upgrades: smart approvals, mobile PDF delivery, live injection, quiet hours, watchdog."""

from __future__ import annotations

import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))


class AgyLarkV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self.tmpdir.name)
        self.agy_home = self.home / ".agy-lark"
        self.agy_home.mkdir(parents=True, exist_ok=True)
        os.environ["AGY_LARK_HOME"] = str(self.agy_home)
        os.environ.pop("AGY_LARK_BRIDGE", None)

        self.repo_a = self.home / "Documents" / "alpha"
        (self.repo_a / ".git").mkdir(parents=True)

        self.cfg = {
            "allowed_open_ids": ["ou_test_user"],
            "notify_open_id": "ou_test_user",
            "default_project": "alpha",
            "projects": {"alpha": str(self.repo_a)},
            "project_scan_roots": [str(self.home / "Documents")],
            "agy_bin": "agy",
            "lark_bin": "lark-cli",
            "default_perm_mode": "turbo",
            "default_approve_mode": "auto",
            "default_report_mode": "smart",
            "default_notify_mode": "tasks",
            "timezone_offset_hours": 8,
            "quiet_hours": {"enabled": True, "start_hour": 0, "end_hour": 8},
            "approval_timeout_sec": 5,
            "stop_hook_min_tool_calls": 1,
            "stop_hook_min_duration_sec": 15,
            "task_timeout_sec": 60,
            "max_reply_chars": 3600,
        }
        (self.agy_home / "config.json").write_text(json.dumps(self.cfg), encoding="utf-8")

        import common
        import feishu_media
        import pre_tool_hook
        import stop_hook
        import bridge

        self.common = importlib.reload(common)
        self.feishu_media = importlib.reload(feishu_media)
        self.pre_tool_hook = importlib.reload(pre_tool_hook)
        self.stop_hook = importlib.reload(stop_hook)
        self.bridge = importlib.reload(bridge)

    def tearDown(self) -> None:
        os.environ.pop("AGY_LARK_HOME", None)
        os.environ.pop("AGY_LARK_BRIDGE", None)
        self.tmpdir.cleanup()

    def test_structural_danger_filter_eliminates_false_positives(self) -> None:
        fn = self.pre_tool_hook.is_hard_dangerous_cmd

        # Real-world false positives from prior regex approach MUST now be safe
        self.assertFalse(fn("python3 - <<'PY'\nstatus = 'halt'\nmsg = 'do not use sudo'\nPY"))
        self.assertFalse(fn("ssh mls-h20 'python3 - << \"PY\"\nword = \"halt\"\nPY'"))
        self.assertFalse(fn('git push origin main && scp /tmp/a.tar.gz host:/tmp/ && rm -f /tmp/a.tar.gz'))
        self.assertFalse(fn("ssh mls-h20 'rm -rf /tmp/wave22_rl_inspect /tmp/wave22_rl.jsonl && ls -la /data'"))
        self.assertFalse(fn("rm -rf /private/tmp/build_cache_01"))
        self.assertFalse(fn("grep -rn 'shutdown' src/"))

        # Genuine destructive commands MUST still be caught (including shell bypass edge cases)
        self.assertTrue(fn("rm -rf /data/prod"))
        self.assertTrue(fn("rm -rf /tmp"))
        self.assertTrue(fn("rm -rf /tmp/../etc/passwd"))
        self.assertTrue(fn("rm -rf $WORKDIR"))
        self.assertTrue(fn("ssh mls-h20 'rm -rf /data/fengboyu/important'"))
        self.assertTrue(fn("ssh -- mls-h20 'rm -rf /data/prod'"))
        self.assertTrue(fn("bash -xc 'rm -rf /data/prod'"))
        self.assertTrue(fn("bash -euc 'rm -rf /data/prod'"))
        self.assertTrue(fn("sh -ce 'rm -rf /data/prod'"))
        self.assertTrue(fn("bash <<EOF\nrm -rf /data/prod\nEOF"))
        self.assertTrue(fn("ssh mls-h20 <<'EOF'\nrm -rf /data/prod\nEOF"))
        self.assertTrue(fn('echo "<<EOF"\nrm -rf /data/prod'))
        self.assertTrue(fn("echo ok & rm -rf /data/prod"))
        self.assertTrue(fn("(rm -rf /data/prod)"))
        self.assertTrue(fn("{ rm -rf /data/prod; }"))
        self.assertTrue(fn("env -i rm -rf /data/prod"))
        self.assertTrue(fn("git push --force origin main"))
        self.assertTrue(fn("git push origin main -f"))
        self.assertTrue(fn("git -C /repo reset --hard HEAD~1"))
        self.assertTrue(fn("sudo systemctl restart docker"))
        self.assertTrue(fn("ssh mls-h20 'sudo reboot'"))
        self.assertTrue(fn("shutdown -h now"))
        self.assertTrue(fn("dd if=/dev/zero of=/dev/disk2"))

        # Safe bash heredoc cleaning /tmp must still pass
        self.assertFalse(fn("ssh mls-h20 bash -s <<'SH'\nset -e\nrm -rf /tmp/wave22_rl_inspect\nmkdir -p /tmp/wave22_rl_inspect\nSH"))
        # Redirection 2>&1 must not break harmless commands
        self.assertFalse(fn("python3 test.py 2>&1"))

    def test_auto_mode_approves_routine_bypass_but_gates_real_danger_and_sensitive_files(self) -> None:
        # Routine BypassSandbox ssh command auto-approves immediately in default `auto` mode
        buf = io.StringIO()
        routine_payload = {
            "conversationId": "11112222-3333",
            "workspacePaths": [str(self.repo_a)],
            "cwd": str(self.repo_a),
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "ssh mls-h20 'nvidia-smi'", "BypassSandbox": True},
            },
        }
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(routine_payload))), mock.patch.object(
            sys, "stdout", buf
        ), mock.patch.object(self.common, "send_lark_card") as mock_card:
            self.pre_tool_hook.main()
        out = json.loads(buf.getvalue().strip())
        self.assertEqual(out["decision"], "allow")
        mock_card.assert_not_called()

        # Writing to ~/.ssh/config is marked hard_danger even inside auto mode
        ssh_write = {
            "workspacePaths": [str(self.repo_a)],
            "toolCall": {"name": "write_file", "args": {"Path": str(Path.home() / ".ssh" / "config")}},
        }
        req = self.pre_tool_hook.inspect_tool_call(ssh_write)
        self.assertIsNotNone(req)
        self.assertTrue(req["hard_danger"])
        self.assertEqual(req["reason_tag"], "敏感文件写入")
        # Writing to ~/.agy-lark (self-modification) MUST also be hard_danger in auto mode
        self_mod = {
            "workspacePaths": [str(self.repo_a)],
            "toolCall": {"name": "edit_file", "args": {"Path": str(self.agy_home / "pre_tool_hook.py")}},
        }
        req_self = self.pre_tool_hook.inspect_tool_call(self_mod)
        self.assertIsNotNone(req_self)
        self.assertTrue(req_self["hard_danger"])
        self.assertEqual(req_self["reason_tag"], "敏感文件写入")

    def test_feishu_media_smart_decision_tldr_and_html_pdf(self) -> None:
        fm = self.feishu_media
        self.assertFalse(fm.should_send_as_pdf("已完成修复，所有 12 个测试通过。", report_mode="smart"))
        self.assertTrue(fm.should_send_as_pdf("| col1 | col2 |\n| --- | --- |\n| a | b |", report_mode="smart"))
        self.assertTrue(fm.should_send_as_pdf("长文本 " * 300, report_mode="smart"))
        self.assertFalse(fm.should_send_as_pdf("| col1 | col2 |\n| --- | --- |\n| a | b |", report_mode="text"))

        sample_md = (
            "# 夜间巡检战报\n\n"
            "整体进度顺利，3 条实验线均已收敛。\n\n"
            "| Track | 状态 | 指标 |\n"
            "| --- | --- | --- |\n"
            "| T1 | ✅ 通过 | 0.91 |\n\n"
            "下一步将自动进入最终回归验证。\n"
        )
        tldr = fm.build_mobile_tldr(sample_md, max_lines=3, max_chars=200)
        self.assertIn("夜间巡检战报", tldr)
        self.assertNotIn("| --- |", tldr)

        rendered_html = fm.markdown_to_html(sample_md)
        self.assertIn("<table>", rendered_html)
        self.assertIn("badge-ok", rendered_html)
        self.assertNotIn("✅", rendered_html)

        # If Chrome or WeasyPrint is installed locally, verify real PDF generation end-to-end
        if fm.find_chrome_binary():
            out_pdf = self.home / "test_report.pdf"
            res = fm.render_markdown_to_pdf(sample_md, title="测试战报", out_pdf_path=str(out_pdf))
            self.assertEqual(res, str(out_pdf))
            self.assertTrue(out_pdf.is_file())
            self.assertTrue(out_pdf.read_bytes().startswith(b"%PDF-"))

    def test_smart_lark_report_routes_short_vs_pdf(self) -> None:
        sent_dms: list[str] = []
        sent_media: list[tuple[str, str]] = []
        out_pdf = self.agy_home / "pdfs" / "dummy.pdf"

        def _fake_render(_md, title, out_pdf_path, **_kw):
            Path(out_pdf_path).parent.mkdir(parents=True, exist_ok=True)
            Path(out_pdf_path).write_bytes(b"%PDF-1.4\nfake")
            return out_pdf_path

        with mock.patch.object(
            self.common, "send_lark_dm", side_effect=lambda _c, _o, txt, **_k: sent_dms.append(txt) or "om_dm1"
        ), mock.patch.object(
            self.feishu_media, "render_markdown_to_pdf", side_effect=_fake_render
        ), mock.patch.object(
            self.feishu_media,
            "stage_and_send_media",
            side_effect=lambda _b, **kw: sent_media.append((kw["flag"], kw["src_path"])) or "om_pdf1",
        ):
            # Short reply -> text only, no PDF
            self.common.send_smart_lark_report(self.cfg, "ou_test_user", "✅ 完成", "全部 5 个测试通过。")
            self.assertEqual(len(sent_dms), 1)
            self.assertEqual(len(sent_media), 0)

            # Table reply -> TL;DR in chat + PDF attachment
            table_md = "汇总结果如下：\n\n| 任务 | 分数 |\n| --- | --- |\n| A | 95 |\n"
            self.common.send_smart_lark_report(self.cfg, "ou_test_user", "✅ 巡检完成", table_md)
            self.assertEqual(len(sent_dms), 2)
            self.assertIn("PDF", sent_dms[1])
            self.assertEqual(len(sent_media), 1)
            self.assertEqual(sent_media[0][0], "--file")
            self.assertTrue(sent_media[0][1].endswith(".pdf"))

    def test_quiet_hours_and_proxy_stripping(self) -> None:
        tz8 = timezone(timedelta(hours=8))
        self.assertTrue(self.common.is_in_quiet_hours(self.cfg, now_dt=datetime(2027, 1, 2, 3, 30, tzinfo=tz8)))
        self.assertFalse(self.common.is_in_quiet_hours(self.cfg, now_dt=datetime(2027, 1, 2, 10, 0, tzinfo=tz8)))
        self.common.kv_set("quiet_hours", "off")
        self.assertFalse(self.common.is_in_quiet_hours(self.cfg, now_dt=datetime(2027, 1, 2, 3, 30, tzinfo=tz8)))
        self.common.kv_set("quiet_hours", "23-7")
        self.assertTrue(self.common.is_in_quiet_hours(self.cfg, now_dt=datetime(2027, 1, 2, 23, 30, tzinfo=tz8)))
        self.assertTrue(self.common.is_in_quiet_hours(self.cfg, now_dt=datetime(2027, 1, 3, 6, 15, tzinfo=tz8)))
        self.assertFalse(self.common.is_in_quiet_hours(self.cfg, now_dt=datetime(2027, 1, 3, 8, 0, tzinfo=tz8)))

        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:7890", "HTTPS_PROXY": "http://127.0.0.1:7890"}):
            env_keep = self.common.build_env(strip_proxy=False)
            self.assertIn("http_proxy", env_keep)
            env_clean = self.common.build_env(strip_proxy=True)
            self.assertNotIn("http_proxy", env_clean)
            self.assertNotIn("HTTPS_PROXY", env_clean)

    def test_live_endpoint_registry_and_instant_injection(self) -> None:
        cid = "82a82572-cef1-4bdc-b61d-2d2c7e1d5515"
        with mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_LS_ADDRESS": "localhost:49303",
                "ANTIGRAVITY_CSRF_TOKEN": "tok-123",
                "ANTIGRAVITY_CONVERSATION_ID": cid,
            },
        ):
            self.assertTrue(self.common.record_live_endpoint_from_env(cid, str(self.repo_a)))

        ep = self.common.get_live_endpoint(cid)
        self.assertIsNotNone(ep)
        self.assertEqual(ep["ls_address"], "localhost:49303")

        fake_live = {
            "conv_id": cid,
            "ls_address": "localhost:49303",
            "csrf_token": "tok-123",
            "agentapi_bin": "/usr/local/bin/agentapi",
            "run_state": "RUN_STATE_IDLE",
            "update_time": "2027-01-02T13:00:00Z",
            "title": "Main Work",
        }
        fake_cp = subprocess.CompletedProcess(args=["agentapi"], returncode=0, stdout="ok", stderr="")
        with mock.patch.object(self.common, "probe_live_session", return_value=fake_live), mock.patch.object(
            self.common.subprocess, "run", return_value=fake_cp
        ) as mock_run:
            ok, msg, live = self.common.inject_live_message(
                cid, "帮我看下测试进度", user_msg_id="om_u1", open_id="ou_test_user"
            )
        self.assertTrue(ok)
        self.assertEqual(msg, "ok")
        self.assertEqual(live["run_state"], "RUN_STATE_IDLE")
        mock_run.assert_called_once()
        inj = self.common.pop_recent_injection(cid)
        self.assertIsNotNone(inj)
        self.assertEqual(inj["user_msg_id"], "om_u1")
        # Consumed once
        self.assertIsNone(self.common.pop_recent_injection(cid))

        # Internal Watchdog wakeup (no user_msg_id/open_id) MUST NOT mark feishu injection (preserves quiet hours)
        with mock.patch.object(self.common, "probe_live_session", return_value=fake_live), mock.patch.object(
            self.common.subprocess, "run", return_value=fake_cp
        ):
            ok2, _, _ = self.common.inject_live_message(cid, "Watchdog wake")
        self.assertTrue(ok2)
        self.assertIsNone(self.common.pop_recent_injection(cid))

    def test_audit_regressions_pin_fresh_pdf_fallback_notify_off_rfc3339_perms(self) -> None:
        # 1. /pin on a fresh live session (in live_endpoints, not yet in conversations) routes to pinned_cid
        fresh_cid = "deadbeef-1111-2222-3333-444455556666"
        self.common.record_live_endpoint(fresh_cid, "localhost:49999", "csrf-xyz", cwd=str(self.repo_a))
        self.common.set_pinned_conv_id(fresh_cid)
        b = self.bridge.Bridge()
        _, routed_cid, _, routed_cwd = b._route_message({}, "status check")
        self.assertEqual(routed_cid, fresh_cid)
        self.assertEqual(routed_cwd, str(self.repo_a))

        # 2. PDF upload failure gracefully falls back to full Markdown text
        sent_dms: list[str] = []
        with mock.patch.object(
            self.common, "send_lark_dm", side_effect=lambda _c, _o, txt, **_k: sent_dms.append(txt) or "om_fb"
        ), mock.patch.object(
            self.feishu_media, "render_markdown_to_pdf", return_value=str(self.home / "ok.pdf")
        ), mock.patch.object(
            self.feishu_media, "stage_and_send_media", return_value=None
        ):
            self.common.send_smart_lark_report(
                self.cfg, "ou_test_user", "✅ 完成", "| A | B |\n| --- | --- |\n| 1 | 2 |"
            )
        # First DM is TL;DR, second DM is full Markdown fallback because upload returned None
        self.assertEqual(len(sent_dms), 2)
        self.assertIn("| A | B |", sent_dms[1])

        # 3. stop_hook still records live endpoint & replies to Feishu injection even when /notify off
        self.common.kv_set("notify_mode", "off")
        self.common.mark_feishu_injection(fresh_cid, user_msg_id="om_u9", open_id="ou_test_user")
        tpath = self.home / "tr_inj.jsonl"
        tpath.write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2027-01-02T13:00:00.123456789Z", "content": "收到并完成"})
            + "\n",
            encoding="utf-8",
        )
        payload = {
            "conversationId": fresh_cid,
            "cwd": str(self.repo_a),
            "transcriptPath": str(tpath),
            "fullyIdle": True,
            "terminationReason": "NO_TOOL_CALL",
        }
        smart_calls: list[dict] = []
        buf = io.StringIO()
        with mock.patch.dict(
            os.environ, {"ANTIGRAVITY_LS_ADDRESS": "localhost:48888", "ANTIGRAVITY_CSRF_TOKEN": "tok-new"}
        ), mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), mock.patch.object(
            sys, "stdout", buf
        ), mock.patch.object(
            self.common,
            "send_smart_lark_report",
            side_effect=lambda *a, **kw: smart_calls.append({"args": a, "kw": kw}) or "om_sent9",
        ):
            self.stop_hook.main()
        self.assertEqual(len(smart_calls), 1)
        self.assertEqual(smart_calls[0]["kw"]["reply_to"], "om_u9")
        self.assertEqual(self.common.get_live_endpoint(fresh_cid)["ls_address"], "localhost:48888")

        # 4. Python 3.9 RFC3339 nanosecond timestamp parsing
        ts_ns = self.common.parse_iso_ts("2027-01-02T13:01:46.123456789Z")
        self.assertIsNotNone(ts_ns)
        ts_2 = self.common.parse_iso_ts("2027-01-02T13:01:46.5Z")
        self.assertIsNotNone(ts_2)

        # 5. Directory & DB permissions are locked down (0700 dir, 0600 db)
        self.assertEqual(os.stat(self.agy_home).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.agy_home / "state.db").st_mode & 0o777, 0o600)

    def test_bridge_new_commands_report_quiet_live_wake(self) -> None:
        b = self.bridge.Bridge()
        replies: list[str] = []
        b._reply = lambda _mid, txt, _oid: replies.append(txt) or "om_r"  # type: ignore[method-assign]

        self.assertTrue(b._handle_command("/report text", "om1", "ou_test_user"))
        self.assertEqual(b._report_mode(), "text")
        self.assertTrue(b._handle_command("/report smart", "om2", "ou_test_user"))
        self.assertEqual(b._report_mode(), "smart")

        self.assertTrue(b._handle_command("/quiet off", "om3", "ou_test_user"))
        self.assertFalse(self.common.get_quiet_hours(self.cfg)["enabled"])
        self.assertTrue(b._handle_command("/quiet 1-7", "om4", "ou_test_user"))
        self.assertEqual(self.common.get_quiet_hours(self.cfg)["start_hour"], 1)

        cards: list[dict] = []
        with mock.patch.object(
            self.common,
            "build_window_dashboard",
            return_value=[
                {
                    "idx": 1,
                    "conv_id": "aaaa1111-2222",
                    "short_id": "aaaa11",
                    "is_open": True,
                    "is_pinned": False,
                    "state_key": "running",
                    "state_icon": "🟢",
                    "state_label": "干活中",
                    "project_name": "alpha",
                    "cwd": str(self.repo_a),
                    "title": "GPU Run",
                    "user_task": "Run GPU sweep",
                    "work_now": "正在执行：`run_command`: nvidia-smi",
                    "age_str": "2s 前",
                }
            ],
        ), mock.patch.object(
            self.common, "send_lark_card", side_effect=lambda _c, _o, card, **_k: cards.append(card) or "om_card_w"
        ):
            self.assertTrue(b._handle_command("/live", "om5", "ou_test_user"))
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0]["schema"], "2.0")
            self.assertIn("打开 1 个", cards[0]["header"]["title"]["content"])

    def test_zero_id_window_dashboard_presence_shortcuts_and_card_buttons(self) -> None:
        import fcntl

        # Create mock presence dir with 1 locked (open) session and 1 unlocked (closed) session
        pres = self.home / "presence"
        brain = self.home / "brain"
        pres.mkdir(parents=True)
        cid_open = "aaaa1111-0000-0000-0000-000000000001"
        cid_closed = "bbbb2222-0000-0000-0000-000000000002"
        (pres / f"{cid_open}.lock").write_text("", encoding="utf-8")
        (pres / f"{cid_closed}.lock").write_text("", encoding="utf-8")

        for cid, prompt, tool_sum in [
            (cid_open, "跑一下 GPU 评测脚本", "Run GPU eval"),
            (cid_closed, "整理周报", "Write summary"),
        ]:
            tdir = brain / cid / ".system_generated" / "logs"
            tdir.mkdir(parents=True)
            (tdir / "transcript.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"type": "USER_INPUT", "created_at": "2027-01-02T13:00:00Z", "content": prompt}),
                        json.dumps(
                            {
                                "type": "PLANNER_RESPONSE",
                                "created_at": "2027-01-02T13:00:05Z",
                                "tool_calls": [{"name": "run_command", "args": {"toolSummary": tool_sum}}],
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            self.common.record_conversation(cid, "alpha", str(self.repo_a), prompt, "")

        # Hold exclusive flock on cid_open to simulate a live open terminal window
        fd = os.open(str(pres / f"{cid_open}.lock"), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            open_ids = self.common.discover_open_session_ids(presence_roots=[pres])
            self.assertIn(cid_open, open_ids)
            self.assertNotIn(cid_closed, open_ids)

            windows = self.common.build_window_dashboard(
                self.cfg, limit=6, presence_roots=[pres], brain_roots=[brain], live_convs=[]
            )
            self.assertEqual(len(windows), 2)
            # Open window MUST be ranked #1 and closed window MUST NOT be falsely marked running
            self.assertEqual(windows[0]["idx"], 1)
            self.assertEqual(windows[0]["conv_id"], cid_open)
            self.assertTrue(windows[0]["is_open"])
            self.assertEqual(windows[0]["state_key"], "running")
            self.assertIn("Run GPU eval", windows[0]["work_now"])
            self.assertEqual(windows[1]["conv_id"], cid_closed)
            self.assertFalse(windows[1]["is_open"])
            self.assertEqual(windows[1]["state_key"], "closed")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # Verify zero-ID shortcuts: "切1", "#1 帮我看日志", bare "1" safety against approvals & quoted replies
        b = self.bridge.Bridge()
        replies: list[str] = []
        dispatched: list[tuple] = []
        b._reply = lambda _mid, txt, _oid: replies.append(txt) or "om_r"  # type: ignore[method-assign]
        b._dispatch_message = lambda *args: dispatched.append(args)  # type: ignore[method-assign]

        # Pending approval MUST NOT be accidentally approved by bare "1"
        self.common.create_approval("A99", cid_open, "alpha", str(self.repo_a), "run_command", "", "danger", "rm -rf /data/x", "高危命令")
        self.assertFalse(b._try_handle_approval_text({}, "1", "om_num1", "ou_test_user"))
        self.assertEqual(self.common.get_approval("A99")["status"], "pending")

        # Quoting a mapped conversation message with "1" MUST NOT hijack to window switcher
        self.common.record_message_map("om_agent_q", cid_open, "alpha", str(self.repo_a))
        self.assertFalse(b._try_handle_window_shortcut({"reply_to": "om_agent_q"}, "1", "om_ans", "ou_test_user"))

        # Multi-line numbered list starting with "1: ..." MUST NOT be hijacked
        self.assertFalse(b._try_handle_window_shortcut({}, "1: fix bug\n2: run test", "om_ml", "ou_test_user"))

        self.assertTrue(b._try_handle_window_shortcut({}, "切1", "om_sw", "ou_test_user"))
        self.assertEqual(self.common.get_pinned_conv_id(), cid_open)
        self.assertTrue(any("[1]" in r for r in replies))

        self.assertTrue(b._try_handle_window_shortcut({}, "#2 继续写周报", "om_go", "ou_test_user"))
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][0], "继续写周报")
        self.assertEqual(dispatched[0][1], cid_closed)

        # Fresh slot whose conv_id is not yet in DB/brain MUST NOT have cid clobbered to ""
        fresh_cid = "cccc3333-0000-0000-0000-000000000003"
        self.common.save_window_slots([{"idx": 3, "conv_id": fresh_cid, "project_name": "alpha", "cwd": str(self.repo_a), "title": "Fresh"}])
        dispatched.clear()
        self.assertTrue(b._try_handle_window_shortcut({}, "#3 看下日志", "om_fresh", "ou_test_user"))
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][1], fresh_cid)

        # Card button click selects window #2 and refreshes card
        updated_cards: list[dict] = []
        with mock.patch.object(
            self.common, "build_window_dashboard", return_value=windows
        ), mock.patch.object(
            self.common, "update_lark_card_by_token", side_effect=lambda _c, _t, card, **_k: updated_cards.append(card) or True
        ), mock.patch.object(self.common, "send_lark_dm", return_value="om_dm"):
            b._on_card_action(
                {
                    "operator_id": "ou_test_user",
                    "event_id": "evt_win_2",
                    "token": "tok_card_1",
                    "action_value": {"op": "select_win", "cid": cid_closed, "idx": 2},
                }
            )
        self.assertEqual(self.common.get_pinned_conv_id(), cid_closed)
        self.assertEqual(len(updated_cards), 1)

    def test_watchdog_safety_interlock_and_init_mission(self) -> None:
        mdir = self.home / "mission1"
        res_init = subprocess.run(
            [sys.executable, str(SRC_DIR / "init_mission.py"), "--dir", str(mdir), "--name", "Night Run"],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
            timeout=10,
        )
        self.assertEqual(res_init.returncode, 0, res_init.stderr)
        mpath = mdir / "mission.json"
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        self.assertEqual(mdata["feishu"]["target_open_id"], "ou_test_user")

        # Add a locked hardware track and verify wake_session.py refuses to wake it
        mdata["tracks"]["HW"] = {
            "cid": "12345678-90ab",
            "name": "Robot Arm",
            "auto_wake_enabled": False,
        }
        mpath.write_text(json.dumps(mdata), encoding="utf-8")

        res_wake = subprocess.run(
            [
                sys.executable,
                str(SRC_DIR / "wake_session.py"),
                "--mission",
                str(mpath),
                "--track",
                "HW",
                "--dry-run",
                "hello",
            ],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
            timeout=10,
        )
        self.assertEqual(res_wake.returncode, 3)
        self.assertIn("SAFETY BLOCK", res_wake.stderr)


if __name__ == "__main__":
    unittest.main()
