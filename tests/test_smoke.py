#!/usr/bin/env python3
"""Unit and smoke tests for agy-lark (stdlib only, Python 3.9+ compatible)."""

from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))


class AgyLarkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self.tmpdir.name)
        self.agy_home = self.home / ".agy-lark"
        self.agy_home.mkdir(parents=True, exist_ok=True)
        os.environ["AGY_LARK_HOME"] = str(self.agy_home)

        self.projects_root = self.home / "Documents"
        self.repo_a = self.projects_root / "alpha"
        self.repo_b = self.projects_root / "beta"
        (self.repo_a / ".git").mkdir(parents=True)
        (self.repo_b / ".git").mkdir(parents=True)

        self.cfg = {
            "allowed_open_ids": ["ou_test_user"],
            "notify_open_id": "ou_test_user",
            "default_project": "alpha",
            "projects": {"alpha": str(self.repo_a)},
            "project_scan_roots": [str(self.projects_root)],
            "agy_bin": "agy",
            "lark_bin": "lark-cli",
            "default_perm_mode": "turbo",
            "default_approve_mode": "feishu",
            "default_notify_mode": "tasks",
            "approval_timeout_sec": 30,
            "stop_hook_min_tool_calls": 1,
            "stop_hook_min_duration_sec": 15,
            "task_timeout_sec": 60,
            "max_reply_chars": 3600,
        }
        (self.agy_home / "config.json").write_text(json.dumps(self.cfg), encoding="utf-8")

        import common
        import stop_hook
        import pre_tool_hook
        import bridge

        self.common = importlib.reload(common)
        self.stop_hook = importlib.reload(stop_hook)
        self.pre_tool_hook = importlib.reload(pre_tool_hook)
        self.bridge = importlib.reload(bridge)

    def tearDown(self) -> None:
        os.environ.pop("AGY_LARK_HOME", None)
        self.tmpdir.cleanup()

    def test_project_discovery_and_resolution(self) -> None:
        discovered = self.common.discover_projects(self.cfg)
        self.assertIn("alpha", discovered)
        self.assertIn("beta", discovered)

        resolved_alias = self.common.resolve_project(self.cfg, "ALPHA")
        self.assertEqual(resolved_alias, ("alpha", str(self.repo_a.resolve())))

        resolved_discovered = self.common.resolve_project(self.cfg, "beta")
        self.assertEqual(resolved_discovered, ("beta", str(self.repo_b.resolve())))

        resolved_path = self.common.resolve_project(self.cfg, str(self.repo_b))
        self.assertEqual(resolved_path, ("beta", str(self.repo_b.resolve())))

    def test_sqlite_state_and_dedup(self) -> None:
        self.assertTrue(self.common.mark_processed("om_1"))
        self.assertFalse(self.common.mark_processed("om_1"))

        self.common.record_conversation(
            conv_id="abcdef12-3456-7890",
            project_name="alpha",
            cwd=str(self.repo_a.resolve()),
            last_prompt="run tests",
            last_summary="all green",
        )
        self.common.record_message_map(
            "om_bot_1", "abcdef12-3456-7890", "alpha", str(self.repo_a.resolve())
        )
        mapped = self.common.lookup_message_map("om_bot_1")
        self.assertIsNotNone(mapped)
        self.assertEqual(mapped["conv_id"], "abcdef12-3456-7890")

        found = self.common.find_conv_by_prefix("#abcde")
        self.assertIsNotNone(found)
        self.assertEqual(found["project_name"], "alpha")

    def test_markdown_cleanup_and_truncation(self) -> None:
        raw = "Check [guide.md](file:///tmp/guide.md) now.\n\n\n\n" + ("x" * 2000)
        cleaned = self.common.clean_markdown_for_lark(raw, max_chars=600, footer="FOOTER")
        self.assertIn("`guide.md`", cleaned)
        self.assertNotIn("file://", cleaned)
        self.assertTrue(cleaned.endswith("FOOTER"))
        self.assertLessEqual(len(cleaned), 620)

    def test_transcript_inspection(self) -> None:
        tpath = self.home / "transcript.jsonl"
        lines = [
            {
                "type": "USER_INPUT",
                "created_at": "2026-12-26T06:00:00Z",
                "content": "<USER_REQUEST>\nFix unit tests\n</USER_REQUEST>",
            },
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T06:00:10Z",
                "tool_calls": [{"name": "run_command"}, {"name": "edit_file"}],
            },
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T06:00:25Z",
                "content": "All 12 tests now pass.",
            },
        ]
        tpath.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")

        info = self.stop_hook.inspect_transcript(str(tpath))
        self.assertEqual(info["user_prompt"], "Fix unit tests")
        self.assertEqual(info["tool_calls"], 2)
        self.assertAlmostEqual(info["duration_sec"], 25.0, places=1)
        self.assertEqual(info["final_text"], "All 12 tests now pass.")

    def test_bridge_routing_and_json_extract(self) -> None:
        b = self.bridge.Bridge()
        prompt, cid, pname, cwd = b._route_message({}, "@beta check git status")
        self.assertEqual(prompt, "check git status")
        self.assertEqual(pname, "beta")
        self.assertEqual(cwd, str(self.repo_b.resolve()))
        self.assertEqual(cid, "")

        self.common.record_message_map(
            "om_prev", "11223344-5566", "beta", str(self.repo_b.resolve())
        )
        prompt2, cid2, pname2, cwd2 = b._route_message({"reply_to": "om_prev"}, "continue please")
        self.assertEqual(prompt2, "continue please")
        self.assertEqual(cid2, "11223344-5566")
        self.assertEqual(pname2, "beta")

        noisy = "INFO starting...\n" + json.dumps({"conversation_id": "abc", "status": "OK", "response": "done"})
        parsed = b._extract_agy_json(noisy)
        self.assertEqual(parsed["conversation_id"], "abc")
        self.assertEqual(parsed["response"], "done")

    def test_pre_tool_inspection_and_prefix_extraction(self) -> None:
        # Normal sandboxed command should NOT trigger Feishu approval
        safe_payload = {
            "workspacePaths": [str(self.repo_a)],
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
        }
        self.assertIsNone(self.pre_tool_hook.inspect_tool_call(safe_payload))

        # BypassSandbox command MUST trigger approval with clean prefix
        bypass_payload = {
            "workspacePaths": [str(self.repo_a)],
            "toolCall": {
                "name": "run_command",
                "args": {
                    "CommandLine": "gh repo view fby6666/agy-lark",
                    "BypassSandbox": True,
                    "toolSummary": "Check GitHub repo",
                },
            },
        }
        req = self.pre_tool_hook.inspect_tool_call(bypass_payload)
        self.assertIsNotNone(req)
        self.assertEqual(req["prefix_key"], "run_command:gh repo")
        self.assertFalse(req["hard_danger"])

        # Hard danger command MUST trigger even without BypassSandbox, and have empty prefix (no always-allow)
        danger_payload = {
            "workspacePaths": [str(self.repo_a)],
            "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /data/prod_dir"}},
        }
        req_danger = self.pre_tool_hook.inspect_tool_call(danger_payload)
        self.assertIsNotNone(req_danger)
        self.assertTrue(req_danger["hard_danger"])
        self.assertEqual(req_danger["prefix_key"], "")

        # Safe /tmp/<subdir> cleanup should NOT be treated as hard danger
        tmp_rm_payload = {
            "workspacePaths": [str(self.repo_a)],
            "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /tmp/scratch_build_01"}},
        }
        self.assertIsNone(self.pre_tool_hook.inspect_tool_call(tmp_rm_payload))

        # In-workspace write_file should NOT trigger; outside workspace MUST trigger
        in_ws = {
            "workspacePaths": [str(self.repo_a)],
            "toolCall": {"name": "write_file", "args": {"Path": str(self.repo_a / "a.py")}},
        }
        self.assertIsNone(self.pre_tool_hook.inspect_tool_call(in_ws))

        out_ws = {
            "workspacePaths": [str(self.repo_a)],
            "toolCall": {"name": "write_file", "args": {"Path": str(self.repo_b / "b.py")}},
        }
        req_out = self.pre_tool_hook.inspect_tool_call(out_ws)
        self.assertIsNotNone(req_out)
        self.assertEqual(req_out["reason_tag"], "工作区外写文件")

    def test_approval_card_and_bridge_resolution(self) -> None:
        aid = self.common.next_approval_id()
        self.assertEqual(aid, "A1")
        self.common.create_approval(
            approval_id=aid,
            conv_id="abcdef12-3456",
            project_name="alpha",
            cwd=str(self.repo_a),
            tool_name="run_command",
            prefix_key="run_command:ssh",
            summary="Check GPU",
            command_preview="ssh gpu nvidia-smi",
            reason_tag="沙盒外执行",
        )
        self.common.set_approval_message_id(aid, "om_card_1")

        card = self.common.build_approval_card(
            approval_id=aid,
            project_name="alpha",
            conv_id="abcdef12-3456",
            tool_name="run_command",
            reason_tag="沙盒外执行",
            command_preview="ssh gpu nvidia-smi",
            cwd=str(self.repo_a),
            prefix_key="run_command:ssh",
        )
        self.assertEqual(card["schema"], "2.0")
        self.assertEqual(card["header"]["template"], "orange")

        b = self.bridge.Bridge()
        replies: list[str] = []
        b._reply = lambda _mid, txt, _oid: replies.append(txt) or "om_reply"  # type: ignore[method-assign]

        handled = b._try_handle_approval_text(
            {"reply_to": "om_card_1"}, "ya", "om_user_1", "ou_test_user"
        )
        self.assertTrue(handled)
        row = self.common.get_approval(aid)
        self.assertEqual(row["status"], "always")
        self.assertTrue(self.common.is_prefix_approved("run_command:ssh"))
        self.assertTrue(any("白名单" in r for r in replies))

        # Second resolution should report already handled
        ok, _, _ = b._apply_approval_decision(aid, "deny", "ou_test_user")
        self.assertFalse(ok)

    def test_peek_pin_and_per_session_locks(self) -> None:
        # Prepare a mock brain transcript
        brain_root = self.home / "brain"
        cid1 = "45649228-a6ff-4f9f-a41e-4e70b274831a"
        tdir = brain_root / cid1 / ".system_generated" / "logs"
        tdir.mkdir(parents=True)
        tp = tdir / "transcript.jsonl"
        lines = [
            {
                "type": "USER_INPUT",
                "created_at": "2026-12-28T10:00:00Z",
                "content": "<USER_REQUEST>\nRun oracle fast-lane sweep\n</USER_REQUEST>",
            },
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-28T10:00:05Z",
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"toolSummary": "\"Check remote GPU jobs\""},
                    }
                ],
                "thinking": "Checking live jobs on remote box.",
            },
        ]
        tp.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")

        # Peek while tool call is still in flight
        info = self.common.peek_conversation(cid1, brain_roots=[brain_root])
        self.assertTrue(info["found"])
        self.assertEqual(info["state"], "running_tool")
        self.assertEqual(info["tool_calls_count"], 1)
        self.assertEqual(info["last_user_prompt"], "Run oracle fast-lane sweep")
        self.assertTrue(any("Check remote GPU jobs" in a for a in info["recent_actions"]))

        # Prefix lookup in brain directory
        found_cid = self.common.find_conv_id_in_brain("456492", brain_roots=[brain_root])
        self.assertEqual(found_cid, cid1)

        # Pinning overrides drifting active_conv_id in routing
        cid2 = "f4b0753e-1111-2222-3333-444455556666"
        self.common.record_conversation(cid1, "alpha", str(self.repo_a.resolve()), "main work", "")
        self.common.record_conversation(cid2, "alpha", str(self.repo_a.resolve()), "side chat", "")
        self.common.kv_set("active_conv_id", cid2)
        self.common.set_pinned_conv_id(cid1)

        b = self.bridge.Bridge()
        _, routed_cid, _, _ = b._route_message({}, "how is progress?")
        self.assertEqual(routed_cid, cid1)

        # Per-session locks are independent for different conversations in the same project
        l1 = b._lock_for_session(cid1, str(self.repo_a.resolve()))
        l2 = b._lock_for_session(cid2, str(self.repo_a.resolve()))
        self.assertIsNot(l1, l2)


if __name__ == "__main__":
    unittest.main()
