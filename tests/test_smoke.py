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

        # Create two mock project repos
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
            "default_notify_mode": "tasks",
            "stop_hook_min_tool_calls": 1,
            "stop_hook_min_duration_sec": 15,
            "task_timeout_sec": 60,
            "max_reply_chars": 3600,
        }
        (self.agy_home / "config.json").write_text(json.dumps(self.cfg), encoding="utf-8")

        import common
        import stop_hook
        import bridge

        self.common = importlib.reload(common)
        self.stop_hook = importlib.reload(stop_hook)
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
        # Route via @beta prefix
        prompt, cid, pname, cwd = b._route_message({}, "@beta check git status")
        self.assertEqual(prompt, "check git status")
        self.assertEqual(pname, "beta")
        self.assertEqual(cwd, str(self.repo_b.resolve()))
        self.assertEqual(cid, "")

        # Route via reply_to tracked bot message
        self.common.record_message_map(
            "om_prev", "11223344-5566", "beta", str(self.repo_b.resolve())
        )
        prompt2, cid2, pname2, cwd2 = b._route_message({"reply_to": "om_prev"}, "continue please")
        self.assertEqual(prompt2, "continue please")
        self.assertEqual(cid2, "11223344-5566")
        self.assertEqual(pname2, "beta")

        # JSON extraction with noisy prefix logs
        noisy = "INFO starting...\n" + json.dumps({"conversation_id": "abc", "status": "OK", "response": "done"})
        parsed = b._extract_agy_json(noisy)
        self.assertEqual(parsed["conversation_id"], "abc")
        self.assertEqual(parsed["response"], "done")


if __name__ == "__main__":
    unittest.main()
