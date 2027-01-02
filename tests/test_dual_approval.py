#!/usr/bin/env python3
"""Unit tests for dual-channel approval (macOS desktop dialog + Feishu + local CLI)."""

from __future__ import annotations

import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))


class FakePopen:
    """Controllable mock subprocess.Popen for osascript dialog race tests."""

    def __init__(
        self,
        *,
        stdout: str = "",
        stderr: str = "",
        returncode: int = 0,
        delay_sec: float = 0.0,
        hang: bool = False,
    ) -> None:
        self._stdout = stdout
        self._stderr = stderr
        self._final_rc = returncode
        self._hang = hang
        self._ready_at = time.monotonic() + delay_sec
        self.returncode = None
        self.terminated = False
        self.killed = False
        self._done = threading.Event()
        if not hang and delay_sec <= 0:
            self.returncode = returncode
            self._done.set()

    def poll(self):
        if self.returncode is not None:
            return self.returncode
        if not self._hang and time.monotonic() >= self._ready_at:
            self.returncode = self._final_rc
            self._done.set()
        return self.returncode

    def communicate(self, timeout=None):
        if self.returncode is None and not self._hang:
            rem = max(0.0, self._ready_at - time.monotonic())
            if rem > 0:
                time.sleep(rem)
            self.returncode = self._final_rc
            self._done.set()
        return self._stdout, self._stderr

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15
        self._done.set()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self._done.set()

    def wait(self, timeout=None):
        self._done.wait(timeout=timeout)
        return self.returncode


class DualChannelApprovalTests(unittest.TestCase):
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
            "default_approve_mode": "dual",
            "default_notify_mode": "tasks",
            "approval_timeout_sec": 5,
            "stop_hook_min_tool_calls": 1,
            "stop_hook_min_duration_sec": 15,
            "task_timeout_sec": 60,
            "max_reply_chars": 3600,
        }
        self._write_cfg(self.cfg)

        import common
        import pre_tool_hook
        import bridge

        self.common = importlib.reload(common)
        self.pre_tool_hook = importlib.reload(pre_tool_hook)
        self.bridge = importlib.reload(bridge)
        self.pre_tool_hook.POLL_INTERVAL_SEC = 0.02

    def tearDown(self) -> None:
        os.environ.pop("AGY_LARK_HOME", None)
        os.environ.pop("AGY_LARK_BRIDGE", None)
        self.tmpdir.cleanup()

    def _write_cfg(self, cfg: dict) -> None:
        (self.agy_home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

    def _run_hook(self, payload: dict) -> dict:
        buf_out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), mock.patch.object(
            sys, "stdout", buf_out
        ):
            self.pre_tool_hook.main()
        raw = buf_out.getvalue().strip()
        self.assertTrue(raw, "hook emitted empty stdout")
        return json.loads(raw)

    def _bypass_payload(self, cmd: str = "ssh gpu nvidia-smi") -> dict:
        return {
            "conversationId": "abcdef12-3456-7890",
            "workspacePaths": [str(self.repo_a)],
            "cwd": str(self.repo_a),
            "toolCall": {
                "name": "run_command",
                "args": {
                    "CommandLine": cmd,
                    "BypassSandbox": True,
                    "toolSummary": "Run remote command",
                },
            },
        }

    def _danger_payload(self, cmd: str = "rm -rf /data/demo_dir") -> dict:
        return {
            "conversationId": "abcdef12-3456-7890",
            "workspacePaths": [str(self.repo_a)],
            "cwd": str(self.repo_a),
            "toolCall": {
                "name": "run_command",
                "args": {
                    "CommandLine": cmd,
                    "toolSummary": "Remove demo dir",
                },
            },
        }

    def test_approve_mode_resolution_defaults_and_overrides(self) -> None:
        # default_approve_mode = dual -> dual
        self.assertEqual(self.common.get_approve_mode({"default_approve_mode": "dual"}), "dual")
        # legacy config default_approve_mode = feishu (without explicit kv) -> dual
        self.assertEqual(self.common.get_approve_mode({"default_approve_mode": "feishu"}), "dual")
        # missing default_approve_mode -> auto (smart auto-allow for routine, dual for hard danger)
        self.assertEqual(self.common.get_approve_mode({}), "auto")
        self.assertEqual(self.common.get_approve_mode({"default_approve_mode": "auto"}), "auto")
        # config feishu_only -> feishu
        self.assertEqual(self.common.get_approve_mode({"default_approve_mode": "feishu_only"}), "feishu")
        # config local -> local
        self.assertEqual(self.common.get_approve_mode({"default_approve_mode": "local"}), "local")

        # Explicit kv overrides config
        for mode in ("feishu", "local", "auto", "off", "dual"):
            self.common.kv_set("approve_mode", mode)
            self.assertEqual(self.common.get_approve_mode({"default_approve_mode": "dual"}), mode)
        self.common.kv_set("approve_mode", "feishu_only")
        self.assertEqual(self.common.get_approve_mode({"default_approve_mode": "dual"}), "feishu")

    def test_desktop_wins_approve_resolves_db_and_syncs_feishu(self) -> None:
        fake_proc = FakePopen(stdout="APPROVE\n", returncode=0, delay_sec=0.04)
        synced_rows: list[dict] = []

        with mock.patch.object(self.pre_tool_hook, "can_show_desktop_dialog", return_value=True), mock.patch.object(
            self.pre_tool_hook, "spawn_desktop_dialog", return_value=fake_proc
        ) as mock_spawn, mock.patch.object(
            self.common, "send_lark_card", return_value="om_card_100"
        ) as mock_send, mock.patch.object(
            self.common,
            "sync_resolved_approval_to_feishu",
            side_effect=lambda _cfg, row, **_kw: synced_rows.append(row) or True,
        ):
            out = self._run_hook(self._bypass_payload())

        self.assertEqual(out["decision"], "allow")
        self.assertIn("local desktop", out["reason"])
        mock_spawn.assert_called_once()
        mock_send.assert_called_once()

        row = self.common.get_approval("A1")
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["decided_by"], "local_desktop")
        self.assertEqual(len(synced_rows), 1)
        self.assertEqual(synced_rows[0]["message_id"], "om_card_100")
        self.assertEqual(synced_rows[0]["decided_by"], "local_desktop")

    def test_desktop_wins_always_adds_prefix_allowlist(self) -> None:
        fake_proc = FakePopen(stdout="ALWAYS\n", returncode=0, delay_sec=0.03)
        with mock.patch.object(self.pre_tool_hook, "can_show_desktop_dialog", return_value=True), mock.patch.object(
            self.pre_tool_hook, "spawn_desktop_dialog", return_value=fake_proc
        ), mock.patch.object(
            self.common, "send_lark_card", return_value="om_card_101"
        ), mock.patch.object(
            self.common, "sync_resolved_approval_to_feishu", return_value=True
        ):
            out = self._run_hook(self._bypass_payload("gh repo view fby6666/agy-lark"))

        self.assertEqual(out["decision"], "allow")
        self.assertIn("Always-approved", out["reason"])
        row = self.common.get_approval("A1")
        self.assertEqual(row["status"], "always")
        self.assertEqual(row["decided_by"], "local_desktop")
        self.assertTrue(self.common.is_prefix_approved("run_command:gh repo"))

    def test_desktop_wins_deny_emits_deny_and_updates_feishu(self) -> None:
        fake_proc = FakePopen(stdout="DENY\n", returncode=0, delay_sec=0.03)
        synced_rows: list[dict] = []

        with mock.patch.object(self.pre_tool_hook, "can_show_desktop_dialog", return_value=True), mock.patch.object(
            self.pre_tool_hook, "spawn_desktop_dialog", return_value=fake_proc
        ), mock.patch.object(
            self.common, "send_lark_card", return_value="om_card_102"
        ), mock.patch.object(
            self.common,
            "sync_resolved_approval_to_feishu",
            side_effect=lambda _cfg, row, **_kw: synced_rows.append(row) or True,
        ):
            out = self._run_hook(self._danger_payload())

        self.assertEqual(out["decision"], "deny")
        self.assertIn("local desktop", out["reason"])
        row = self.common.get_approval("A1")
        self.assertEqual(row["status"], "denied")
        self.assertEqual(row["decided_by"], "local_desktop")
        self.assertEqual(len(synced_rows), 1)
        self.assertEqual(synced_rows[0]["status"], "denied")

    def test_feishu_wins_terminates_desktop_dialog_and_emits_allow(self) -> None:
        hanging_proc = FakePopen(hang=True)

        def _approve_from_feishu() -> None:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                row = self.common.get_approval("A1")
                if row:
                    time.sleep(0.05)
                    self.common.apply_approval_decision("A1", "approve", decided_by="ou_test_user")
                    return
                time.sleep(0.01)

        t = threading.Thread(target=_approve_from_feishu, daemon=True)
        t.start()

        with mock.patch.object(self.pre_tool_hook, "can_show_desktop_dialog", return_value=True), mock.patch.object(
            self.pre_tool_hook, "spawn_desktop_dialog", return_value=hanging_proc
        ), mock.patch.object(
            self.common, "send_lark_card", return_value="om_card_200"
        ):
            out = self._run_hook(self._bypass_payload())

        t.join(timeout=2)
        self.assertEqual(out["decision"], "allow")
        self.assertIn("Feishu", out["reason"])
        self.assertTrue(hanging_proc.terminated, "osascript popup must be terminated when Feishu wins")

    def test_feishu_wins_deny_terminates_desktop_dialog(self) -> None:
        hanging_proc = FakePopen(hang=True)

        def _deny_from_feishu() -> None:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if self.common.get_approval("A1"):
                    time.sleep(0.05)
                    self.common.apply_approval_decision("A1", "deny", decided_by="ou_test_user")
                    return
                time.sleep(0.01)

        t = threading.Thread(target=_deny_from_feishu, daemon=True)
        t.start()

        with mock.patch.object(self.pre_tool_hook, "can_show_desktop_dialog", return_value=True), mock.patch.object(
            self.pre_tool_hook, "spawn_desktop_dialog", return_value=hanging_proc
        ), mock.patch.object(
            self.common, "send_lark_card", return_value="om_card_201"
        ):
            out = self._run_hook(self._danger_payload())

        t.join(timeout=2)
        self.assertEqual(out["decision"], "deny")
        self.assertIn("Feishu", out["reason"])
        self.assertTrue(hanging_proc.terminated)

    def test_local_mode_immediately_delegates_ask_without_feishu_or_desktop(self) -> None:
        self.common.kv_set("approve_mode", "local")
        with mock.patch.object(self.pre_tool_hook, "spawn_desktop_dialog") as mock_spawn, mock.patch.object(
            self.common, "send_lark_card"
        ) as mock_send:
            out = self._run_hook(self._danger_payload())

        self.assertEqual(out["decision"], "ask")
        mock_spawn.assert_not_called()
        mock_send.assert_not_called()

    def test_feishu_only_mode_does_not_spawn_desktop_dialog(self) -> None:
        self.common.kv_set("approve_mode", "feishu")

        def _approve_soon() -> None:
            for _ in range(100):
                if self.common.get_approval("A1"):
                    self.common.apply_approval_decision("A1", "approve", decided_by="ou_test_user")
                    return
                time.sleep(0.01)

        t = threading.Thread(target=_approve_soon, daemon=True)
        t.start()

        with mock.patch.object(self.pre_tool_hook, "can_show_desktop_dialog", return_value=True), mock.patch.object(
            self.pre_tool_hook, "spawn_desktop_dialog"
        ) as mock_spawn, mock.patch.object(
            self.common, "send_lark_card", return_value="om_card_300"
        ):
            out = self._run_hook(self._bypass_payload())

        t.join(timeout=2)
        self.assertEqual(out["decision"], "allow")
        mock_spawn.assert_not_called()

    def test_desktop_gui_error_degrades_gracefully_to_feishu_never_false_denies(self) -> None:
        # Simulate osascript failing with -1713 No user interaction allowed (e.g. locked screen)
        err_proc = FakePopen(
            stdout="",
            stderr="execution error: No user interaction allowed. (-1713)",
            returncode=1,
            delay_sec=0.02,
        )

        def _approve_after_err() -> None:
            for _ in range(100):
                if self.common.get_approval("A1"):
                    time.sleep(0.08)
                    self.common.apply_approval_decision("A1", "approve", decided_by="ou_test_user")
                    return
                time.sleep(0.01)

        t = threading.Thread(target=_approve_after_err, daemon=True)
        t.start()

        with mock.patch.object(self.pre_tool_hook, "can_show_desktop_dialog", return_value=True), mock.patch.object(
            self.pre_tool_hook, "spawn_desktop_dialog", return_value=err_proc
        ), mock.patch.object(
            self.common, "send_lark_card", return_value="om_card_400"
        ):
            out = self._run_hook(self._bypass_payload())

        t.join(timeout=2)
        self.assertEqual(out["decision"], "allow")
        self.assertIn("Feishu", out["reason"])

    def test_desktop_error_with_no_feishu_immediately_falls_back_to_ask(self) -> None:
        err_proc = FakePopen(stderr="(-1713)", returncode=1, delay_sec=0.01)
        with mock.patch.object(self.pre_tool_hook, "can_show_desktop_dialog", return_value=True), mock.patch.object(
            self.pre_tool_hook, "spawn_desktop_dialog", return_value=err_proc
        ), mock.patch.object(
            self.common, "send_lark_card", return_value=None
        ):
            t0 = time.monotonic()
            out = self._run_hook(self._bypass_payload())
            elapsed = time.monotonic() - t0

        self.assertEqual(out["decision"], "ask")
        self.assertLess(elapsed, 1.0, "should not wait for full timeout when both channels failed")

    def test_applescript_injection_safety_via_env_vars(self) -> None:
        # Static AppleScript must read `on run argv` positional args (UTF-8 & injection safe),
        # never interpolate commands or use legacy `system attribute` (which garbles CJK text).
        script = self.pre_tool_hook.MACOS_APPROVAL_APPLESCRIPT
        self.assertIn("on run argv", script)
        self.assertIn("item 1 of argv", script)
        self.assertIn("item 2 of argv", script)
        self.assertIn("item 3 of argv", script)
        self.assertIn("item 4 of argv", script)
        self.assertNotIn("system attribute", script)

        nasty_cmd = (
            'rm -rf "/tmp/a \\"b\\"" && echo \'$(whoami)\' `id` $HOME \\\\ \n'
            '" & do shell script "touch /tmp/pwned" & "\x00end'
        )
        captured: dict = {}

        def _fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env") or {}
            return FakePopen(stdout="DENY\n", returncode=0)

        with mock.patch.object(self.pre_tool_hook.subprocess, "Popen", side_effect=_fake_popen):
            proc = self.pre_tool_hook.spawn_desktop_dialog(
                approval_id="A9",
                project_name='proj"quote\\test',
                tool_name="run_command",
                reason_tag="高危命令",
                command_preview=nasty_cmd,
                cwd='/tmp/dir "quoted"',
                summary='summary `cmd` $(x)',
                prefix_key="",
                allow_always=False,
                timeout_sec=285,
            )

        self.assertIsNotNone(proc)
        # Static script passed via `-e` must contain ZERO dynamic command text;
        # dynamic UTF-8 text is passed safely as `on run argv` args after `--`.
        self.assertEqual(captured["cmd"][:4], ["osascript", "-e", script, "--"])
        self.assertNotIn("pwned", captured["cmd"][2])
        self.assertEqual(len(captured["cmd"]), 8)
        arg_title, arg_body, arg_allow, arg_timeout = captured["cmd"][4:8]
        self.assertNotIn("\x00", arg_title)
        self.assertNotIn("\x00", arg_body)
        self.assertIn("审批", arg_title)
        self.assertIn("do shell script", arg_body)
        self.assertEqual(arg_allow, "0")
        self.assertEqual(arg_timeout, "285")

        # On macOS, verify the static AppleScript compiles cleanly with osacompile
        if sys.platform == "darwin" and shutil.which("osacompile"):
            scpt_out = self.home / "compiled.scpt"
            res = subprocess.run(
                ["osacompile", "-o", str(scpt_out), "-"],
                input=script,
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(res.returncode, 0, f"osacompile failed: {res.stderr}")

    def test_sync_resolved_approval_falls_back_to_reply_when_patch_fails(self) -> None:
        self.common.create_approval(
            approval_id="A5",
            conv_id="abcdef12",
            project_name="alpha",
            cwd=str(self.repo_a),
            tool_name="run_command",
            prefix_key="run_command:ssh",
            summary="Check GPU",
            command_preview="ssh gpu nvidia-smi",
            reason_tag="沙盒外执行",
        )
        self.common.set_approval_message_id("A5", "om_msg_5")
        ok, row, _ = self.common.apply_approval_decision("A5", "approve", decided_by="local_desktop")
        self.assertTrue(ok)
        assert row is not None

        replies: list[tuple[str, str]] = []
        with mock.patch.object(
            self.common, "update_lark_card_by_message_id", return_value=False
        ), mock.patch.object(
            self.common,
            "reply_lark_msg",
            side_effect=lambda _cfg, mid, txt, **_kw: replies.append((mid, txt)) or "om_rep_5",
        ):
            synced = self.common.sync_resolved_approval_to_feishu(self.cfg, row)

        self.assertTrue(synced)
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0][0], "om_msg_5")
        self.assertIn("本地桌面", replies[0][1])
        self.assertIn("#A5", replies[0][1])

    def test_update_card_business_error_code_triggers_reply_fallback(self) -> None:
        self.common.create_approval(
            approval_id="A6",
            conv_id="abcdef12",
            project_name="alpha",
            cwd=str(self.repo_a),
            tool_name="run_command",
            prefix_key="run_command:ssh",
            summary="Check GPU",
            command_preview="ssh gpu nvidia-smi",
            reason_tag="沙盒外执行",
        )
        self.common.set_approval_message_id("A6", "om_msg_6")
        ok, row, _ = self.common.apply_approval_decision("A6", "deny", decided_by="local_desktop")
        self.assertTrue(ok)
        assert row is not None

        fake_http200_biz_err = subprocess.CompletedProcess(
            args=["lark-cli"],
            returncode=0,
            stdout='{"code": 230001, "msg": "cannot update message"}',
            stderr="",
        )
        replies: list[tuple[str, str]] = []
        with mock.patch.object(
            self.common.subprocess, "run", return_value=fake_http200_biz_err
        ), mock.patch.object(
            self.common,
            "reply_lark_msg",
            side_effect=lambda _cfg, mid, txt, **_kw: replies.append((mid, txt)) or "om_rep_6",
        ):
            # Direct call must treat non-zero Feishu business code as failure
            self.assertFalse(
                self.common.update_lark_card_by_message_id(self.cfg, "om_msg_6", {"schema": "2.0"})
            )
            # Sync helper must fall back to thread reply
            synced = self.common.sync_resolved_approval_to_feishu(self.cfg, row)

        self.assertTrue(synced)
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0][0], "om_msg_6")
        self.assertIn("本地桌面", replies[0][1])
        self.assertIn("#A6", replies[0][1])

    def test_terminate_desktop_dialog_closes_streams_cleanly(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.pre_tool_hook.terminate_desktop_dialog(proc)
        self.assertIsNotNone(proc.poll())
        assert proc.stdout is not None and proc.stderr is not None
        self.assertTrue(proc.stdout.closed)
        self.assertTrue(proc.stderr.closed)

    def test_launchagent_label_autodetection(self) -> None:
        if sys.platform != "darwin":
            self.skipTest("LaunchAgent label detection applies to macOS")

        shutil.copy(SRC_DIR / "common.py", self.agy_home / "common.py")
        cli_bin = str(SRC_DIR / "agy-lark")
        agents_dir = self.home / "Library" / "LaunchAgents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        legacy_plist = agents_dir / "com.boyufeng.agy-lark.plist"
        default_plist = agents_dir / "com.agy-lark.bridge.plist"

        base_env = os.environ.copy()
        base_env["HOME"] = str(self.home)
        base_env["AGY_LARK_HOME"] = str(self.agy_home)
        base_env.pop("AGY_LARK_LABEL", None)

        # 1. Neither plist exists -> default com.agy-lark.bridge
        r1 = subprocess.run([cli_bin, "status"], capture_output=True, text=True, env=base_env, timeout=5)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("LaunchAgent (com.agy-lark.bridge)", r1.stdout)

        # 2. Only legacy plist exists -> auto-detect com.boyufeng.agy-lark
        legacy_plist.write_text("<plist/>", encoding="utf-8")
        r2 = subprocess.run([cli_bin, "status"], capture_output=True, text=True, env=base_env, timeout=5)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("LaunchAgent (com.boyufeng.agy-lark)", r2.stdout)

        # 3. Both plists exist -> prefer com.agy-lark.bridge
        default_plist.write_text("<plist/>", encoding="utf-8")
        r3 = subprocess.run([cli_bin, "status"], capture_output=True, text=True, env=base_env, timeout=5)
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertIn("LaunchAgent (com.agy-lark.bridge)", r3.stdout)

        # 4. Explicit AGY_LARK_LABEL env var overrides auto-detection
        override_env = dict(base_env, AGY_LARK_LABEL="com.custom.agy-lark")
        r4 = subprocess.run([cli_bin, "status"], capture_output=True, text=True, env=override_env, timeout=5)
        self.assertEqual(r4.returncode, 0, r4.stderr)
        self.assertIn("LaunchAgent (com.custom.agy-lark)", r4.stdout)

        # 5. Verify install.sh contains matching auto-detection and alternate-label bootout
        install_text = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("com.boyufeng.agy-lark.plist", install_text)
        self.assertIn("com.agy-lark.bridge.plist", install_text)
        self.assertIn('launchctl bootout "gui/$UID_NUM/$ALT_LABEL"', install_text)

    def test_local_cli_approve_and_mode_commands(self) -> None:
        self.common.create_approval(
            approval_id="A1",
            conv_id="abcdef12",
            project_name="alpha",
            cwd=str(self.repo_a),
            tool_name="run_command",
            prefix_key="run_command:scp",
            summary="Copy file",
            command_preview="scp a b",
            reason_tag="沙盒外执行",
        )

        # List pending
        rc, out = self.common.cli_approve([], cfg=self.cfg)
        self.assertEqual(rc, 0)
        self.assertIn("#A1", out)

        # Approve via CLI (`A1 ya`)
        with mock.patch.object(self.common, "sync_resolved_approval_to_feishu", return_value=True):
            rc, out = self.common.cli_approve(["A1", "ya"], cfg=self.cfg)
        self.assertEqual(rc, 0)
        self.assertIn("本地终端", out)
        row = self.common.get_approval("A1")
        self.assertEqual(row["status"], "always")
        self.assertEqual(row["decided_by"], "local_cli")
        self.assertTrue(self.common.is_prefix_approved("run_command:scp"))

        # Mode switch via CLI
        rc, out = self.common.cli_approve_mode(["local"], cfg=self.cfg)
        self.assertEqual(rc, 0)
        self.assertEqual(self.common.get_approve_mode(self.cfg), "local")

        # Invalid mode returns rc=2
        rc, _ = self.common.cli_approve_mode(["bogus"], cfg=self.cfg)
        self.assertEqual(rc, 2)

    def test_local_cli_wins_race_terminates_desktop_dialog(self) -> None:
        hanging_proc = FakePopen(hang=True)

        def _approve_via_cli() -> None:
            for _ in range(100):
                if self.common.get_approval("A1"):
                    time.sleep(0.04)
                    with mock.patch.object(self.common, "sync_resolved_approval_to_feishu", return_value=True):
                        self.common.cli_approve(["y"], cfg=self.cfg)
                    return
                time.sleep(0.01)

        t = threading.Thread(target=_approve_via_cli, daemon=True)
        t.start()

        with mock.patch.object(self.pre_tool_hook, "can_show_desktop_dialog", return_value=True), mock.patch.object(
            self.pre_tool_hook, "spawn_desktop_dialog", return_value=hanging_proc
        ), mock.patch.object(
            self.common, "send_lark_card", return_value="om_card_500"
        ):
            out = self._run_hook(self._bypass_payload())

        t.join(timeout=2)
        self.assertEqual(out["decision"], "allow")
        self.assertIn("local CLI", out["reason"])
        self.assertTrue(hanging_proc.terminated)

    def test_timeout_terminates_desktop_dialog_and_falls_back_to_ask(self) -> None:
        self.cfg["approval_timeout_sec"] = 0.15
        self._write_cfg(self.cfg)
        hanging_proc = FakePopen(hang=True)

        with mock.patch.object(self.pre_tool_hook, "can_show_desktop_dialog", return_value=True), mock.patch.object(
            self.pre_tool_hook, "spawn_desktop_dialog", return_value=hanging_proc
        ), mock.patch.object(
            self.common, "send_lark_card", return_value="om_card_600"
        ), mock.patch.object(
            self.common, "sync_resolved_approval_to_feishu", return_value=True
        ):
            out = self._run_hook(self._bypass_payload())

        self.assertEqual(out["decision"], "ask")
        self.assertTrue(hanging_proc.terminated)
        row = self.common.get_approval("A1")
        self.assertEqual(row["status"], "expired")

    def test_agy_lark_cli_script_approve_and_mode_e2e(self) -> None:
        # Install common.py into temp AGY_LARK_HOME so the bash script can import it
        shutil.copy(SRC_DIR / "common.py", self.agy_home / "common.py")
        cli_bin = str(SRC_DIR / "agy-lark")
        env = os.environ.copy()
        env["AGY_LARK_HOME"] = str(self.agy_home)

        res_mode = subprocess.run(
            [cli_bin, "mode", "local"], capture_output=True, text=True, env=env, timeout=5
        )
        self.assertEqual(res_mode.returncode, 0, res_mode.stderr)
        self.assertIn("local", res_mode.stdout)
        self.assertEqual(self.common.get_approve_mode(self.cfg), "local")

        self.common.create_approval(
            approval_id="A7",
            conv_id="abcdef12",
            project_name="alpha",
            cwd=str(self.repo_a),
            tool_name="run_command",
            prefix_key="",
            summary="Clean tmp",
            command_preview="rm -rf /tmp/x",
            reason_tag="高危命令",
        )
        res_ls = subprocess.run(
            [cli_bin, "approve"], capture_output=True, text=True, env=env, timeout=5
        )
        self.assertEqual(res_ls.returncode, 0, res_ls.stderr)
        self.assertIn("#A7", res_ls.stdout)

        res_deny = subprocess.run(
            [cli_bin, "approve", "A7", "n"], capture_output=True, text=True, env=env, timeout=5
        )
        self.assertEqual(res_deny.returncode, 0, res_deny.stderr)
        self.assertEqual(self.common.get_approval("A7")["status"], "denied")

    def test_bridge_approve_slash_command_all_modes(self) -> None:
        b = self.bridge.Bridge()
        replies: list[str] = []
        b._reply = lambda _mid, txt, _oid: replies.append(txt) or "om_r"  # type: ignore[method-assign]

        for arg, expected in [
            ("dual", "dual"),
            ("local", "local"),
            ("feishu", "feishu"),
            ("feishu_only", "feishu"),
            ("auto", "auto"),
            ("off", "off"),
        ]:
            replies.clear()
            handled = b._handle_command(f"/approve {arg}", "om_m", "ou_test_user")
            self.assertTrue(handled)
            self.assertEqual(b._approve_mode(), expected)
            self.assertTrue(any(expected in r for r in replies))


if __name__ == "__main__":
    unittest.main()
