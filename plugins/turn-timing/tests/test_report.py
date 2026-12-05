import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import report
from rollout import latest_rollout, parse_turns


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.handle = tempfile.NamedTemporaryFile(
            "w", suffix=".jsonl", delete=False, encoding="utf-8"
        )
        records = [
            {
                "type": "event_msg",
                "timestamp": "2026-01-01T00:00:00Z",
                "payload": {"type": "task_started", "turn_id": "t1", "started_at": 1000},
            },
            {
                "type": "event_msg",
                "timestamp": "2026-01-01T00:00:05Z",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "t1",
                    "item": {
                        "type": "CommandExecution",
                        "parsed_cmd": [
                            {
                                "type": "unknown",
                                "cmd": "cargo test --workspace --all-features "
                                "--no-fail-fast -- --nocapture",
                            }
                        ],
                        "duration": {"secs": 4, "nanos": 0},
                        "status": "completed",
                    },
                },
            },
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "t1",
                    "duration_ms": 12000,
                    "time_to_first_token_ms": 900,
                },
            },
        ]
        for record in records:
            self.handle.write(__import__("json").dumps(record) + "\n")
        self.handle.close()

    def tearDown(self):
        os.unlink(self.handle.name)

    def run_report(self, argv):
        output = io.StringIO()
        with redirect_stdout(output):
            code = report.main(argv)
        return code, output.getvalue()

    def test_reports_wall_tool_and_categories(self):
        code, output = self.run_report(["--file", self.handle.name, "--turns", "1"])
        self.assertEqual(code, 0)
        self.assertIn("wall 12.0s", output)
        self.assertIn("first token 0.90s", output)
        self.assertIn("shell", output)
        self.assertIn("cargo test", output)
        self.assertIn("distribution", output)
        self.assertIn("timeline", output)

    def test_default_output_is_session_summary(self):
        code, output = self.run_report(["--file", self.handle.name])
        self.assertEqual(code, 0)
        self.assertIn("session: 1 turns", output)
        self.assertIn("by category", output)
        self.assertIn("by command", output)

    def test_truncates_long_commands_unless_full(self):
        _, truncated = self.run_report(["--file", self.handle.name, "--turns", "1"])
        _, full = self.run_report(["--file", self.handle.name, "--turns", "1", "--full"])
        self.assertIn("-- --nocapture", full)
        self.assertNotIn("-- --nocapture", truncated)
        self.assertIn("…", truncated)

    def test_missing_turn_returns_error(self):
        code, _ = self.run_report(["--file", self.handle.name, "--turn", "zzz"])
        self.assertEqual(code, 1)

    def test_skips_report_turn_by_default(self):
        turns = [
            {"turn_id": "a", "status": "complete", "calls": [{"label": "cargo test"}] * 5},
            {
                "turn_id": "b",
                "status": "running",
                "calls": [{"label": "turn-timing-report", "command_key": "turn-timing-report"}],
            },
        ]
        args = __import__("argparse").Namespace(
            turn=None, turns=1, include_current=False
        )
        selected = report.select_turns(turns, args)
        self.assertEqual([t["turn_id"] for t in selected], ["a"])

    def test_include_current_keeps_report_turn(self):
        turns = [
            {"turn_id": "a", "status": "complete", "calls": [{"label": "x"}] * 5},
            {"turn_id": "b", "status": "running", "calls": []},
        ]
        args = __import__("argparse").Namespace(
            turn=None, turns=1, include_current=True
        )
        selected = report.select_turns(turns, args)
        self.assertEqual([t["turn_id"] for t in selected], ["b"])

    def test_sparkline_handles_empty(self):
        self.assertEqual(report.sparkline([]), "")

    def test_pct(self):
        self.assertEqual(report.pct(30, 120), "25%")
        self.assertEqual(report.pct(0, 120), "0%")
        self.assertEqual(report.pct(5, 0), "-")
        self.assertEqual(report.pct(5, None), "-")

    def test_shows_time_share_lines(self):
        _, output = self.run_report(["--file", self.handle.name, "--turns", "1"])
        self.assertIn("time breakdown of", output)
        self.assertIn("wait", output)
        self.assertIn("check:", output)
        self.assertIn("wall%", output)
        self.assertIn("tool%", output)


class LatestRolloutTests(unittest.TestCase):
    def test_latest_rollout_is_a_path_or_none(self):
        path = latest_rollout()
        self.assertTrue(path is None or str(path).endswith(".jsonl"))


if __name__ == "__main__":
    unittest.main()
