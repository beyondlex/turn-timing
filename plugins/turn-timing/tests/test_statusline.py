import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import statusline


def flatten(node):
    if isinstance(node, dict):
        if node.get("type") == "text":
            return "".join(str(child) for child in node.get("children", []))
        return " ".join(flatten(child) for child in node.get("children", []))
    if isinstance(node, list):
        return " | ".join(flatten(child) for child in node)
    return str(node)


def base_state(items):
    return {
        "thread": {
            "id": "thread-1234",
            "agent": {"state": "working"},
            "model": {
                "display_name": "TestModel",
                "provider": "magpie",
                "reasoning_level": "high",
            },
            "workspace": {"cwd": "/tmp"},
            "usage": {
                "context": {
                    "context_window_size": 200000,
                    "used_tokens": 34000,
                    "used_percentage": 17,
                },
                "total": {"total_input_tokens": 14246, "output_tokens": 820},
                "cost": {"total_credits": 0.5, "total_cost_usd": 0.07},
            },
            "approval": {"policy": "never"},
        },
        "config": {"statusline_items": items},
        "account": {
            "rate_limits": [
                {
                    "limit_id": "x",
                    "limit_name": None,
                    "primary_limit": {
                        "used_percent": 42,
                        "window_minutes": 300,
                        "resets_at": None,
                    },
                    "secondary_limit": None,
                }
            ]
        },
        "app": {"cli_version": "0.174.0"},
    }


class StandardItemTests(unittest.TestCase):
    def test_renders_selected_standard_items(self):
        state = base_state(["run-state", "model", "context-used", "used-tokens"])
        line = flatten(statusline.render_standard_line(state))
        self.assertIn("working", line)
        self.assertIn("TestModel", line)
        self.assertIn("ctx 17%", line)
        self.assertIn("34.0k tok", line)

    def test_model_with_reasoning(self):
        state = base_state(["model-with-reasoning"])
        self.assertIn("TestModel high", flatten(statusline.render_standard_line(state)))

    def test_rate_limit_label(self):
        state = base_state(["five-hour-limit"])
        self.assertIn("5h 42%", flatten(statusline.render_standard_line(state)))

    def test_unknown_or_missing_fields_are_skipped(self):
        state = base_state(["git-branch"])
        state["thread"]["workspace"]["cwd"] = "/definitely/not/a/repo"
        self.assertIsNone(statusline.render_standard_line(state))

    def test_notice_still_shows_standard_line(self):
        state = base_state(["run-state", "model"])
        state["thread"]["id"] = "missing-thread"
        tree = statusline.render(state)
        text = flatten(tree)
        self.assertIn("working", text)
        self.assertIn("no rollout log", text)

    def test_timing_is_a_single_wrapping_row(self):
        state = base_state(["model"])
        turn = {
            "turn_id": "t1",
            "status": "complete",
            "duration_ms": 120000,
            "calls": [
                {"category": "shell", "label": "ls", "seconds": 0.1},
                {"category": "shell", "label": "cargo test", "seconds": 3.0},
                {
                    "category": "MCP(rust_analyzer)",
                    "label": "symbols",
                    "seconds": 1.5,
                },
            ],
        }
        tree = statusline.render_turn(state, turn)
        self.assertEqual(tree["type"], "row")
        self.assertEqual(tree["props"].get("wrap"), "wrap")
        text = flatten(tree)
        # Standard item and timing share one row.
        self.assertIn("TestModel", text)
        self.assertIn("2m00s", text)
        self.assertIn("tools 4.6s 3×", text)
        self.assertIn("MCP(rust_analyzer) 1.5s 1×", text)
        self.assertIn("shell 3.1s 2×", text)
        self.assertNotIn("slowest", text)
        self.assertNotIn("running", text)
        self.assertNotIn("done", text)


class TokensTests(unittest.TestCase):
    def test_compact_tokens(self):
        self.assertEqual(statusline.tokens(950), "950")
        self.assertEqual(statusline.tokens(12345), "12.3k")
        self.assertEqual(statusline.tokens(2_500_000), "2.5M")
        self.assertIsNone(statusline.tokens(None))


class RunningTurnTests(unittest.TestCase):
    def test_stale_running_turn_stops_at_last_event(self):
        state = base_state(["model"])
        started = 1_000_000.0
        turn = {
            "turn_id": "t1",
            "status": "running",
            "started_ts": started,
            "last_ts": started + 5.0,
            "calls": [],
            "reasoning_seconds": 3.0,
        }
        tree = statusline.render_turn(state, turn)
        text = flatten(tree)
        # The log has been quiet for far longer than the threshold, so the
        # elapsed time must stay at the last event instead of growing forever.
        self.assertIn("5.0s", text)

    def test_recent_running_turn_keeps_ticking(self):
        import time as _time

        state = base_state(["model"])
        now = _time.time()
        turn = {
            "turn_id": "t1",
            "status": "running",
            "started_ts": now - 30,
            "last_ts": now - 1,
            "calls": [],
        }
        self.assertTrue(statusline.turn_elapsed(turn) >= 29)

    def test_parent_marker_added_for_child_thread(self):
        state = base_state(["model"])
        turn = {
            "turn_id": "t1",
            "status": "complete",
            "duration_ms": 5000,
            "calls": [],
        }
        tree = statusline.render_turn(state, turn)
        with mock.patch.object(statusline, "parent_duration", return_value=125.0):
            marked = statusline.with_parent_marker(tree, "/tmp/fake.jsonl")
        self.assertIn("child of 2m05s", flatten(marked))

    def test_no_parent_marker_without_parent(self):
        tree = statusline.render_turn(base_state(["model"]), {"status": "complete"})
        plain = statusline.with_parent_marker(tree, "/tmp/fake.jsonl")
        self.assertNotIn("child of", flatten(plain))


if __name__ == "__main__":
    unittest.main()
