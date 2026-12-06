import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rollout import (
    expand_subagent_wait,
    find_subagent_rollouts,
    own_turns,
    subagent_tokens,
)


def write(path, meta, tokens):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "session_meta", "payload": meta}) + "\n")
        for value in tokens:
            handle.write(
                json.dumps(
                    {
                        "type": "token_usage_record",
                        "payload": {"usage": {"output_tokens": value}},
                    }
                )
                + "\n"
            )


class SubagentTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(
            os.environ, {"CODEX_HOME": self.home.name}, clear=False
        )
        self.env.start()
        self.sessions = os.path.join(self.home.name, "sessions", "2026", "01")
        os.makedirs(self.sessions)

    def tearDown(self):
        self.env.stop()
        self.home.cleanup()

    def test_counts_only_children_of_parent(self):
        write(
            os.path.join(self.sessions, "rollout-2026-01-01T00-00-00-a.jsonl"),
            {"id": "a", "parent_thread_id": "p"},
            [100, 200],
        )
        write(
            os.path.join(self.sessions, "rollout-2026-01-01T00-00-01-b.jsonl"),
            {"id": "b", "parent_thread_id": "p"},
            [50],
        )
        write(
            os.path.join(self.sessions, "rollout-2026-01-01T00-00-02-c.jsonl"),
            {"id": "c"},
            [999],
        )
        paths = find_subagent_rollouts("p")
        self.assertEqual(len(paths), 2)
        count, total = subagent_tokens("p")
        self.assertEqual(count, 2)
        self.assertEqual(total, 350)

    def test_no_children(self):
        self.assertEqual(find_subagent_rollouts("missing"), [])
        self.assertEqual(subagent_tokens("missing"), (0, 0))

    def test_fork_only_keeps_owned_turns(self):
        path = os.path.join(self.sessions, "rollout-2026-01-01T00-00-00-child.jsonl")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {
                            "id": "child",
                            "forked_from_id": "parent",
                            "parent_thread_id": "parent",
                        },
                    }
                )
                + "\n"
            )
        turns = [
            {"turn_id": "inherited", "parent_turn_id": None, "calls": []},
            {"turn_id": "own", "parent_turn_id": "inherited", "calls": []},
        ]
        kept = own_turns(turns, path)
        self.assertEqual([turn["turn_id"] for turn in kept], ["own"])

    def test_non_fork_keeps_all_turns(self):
        path = os.path.join(self.sessions, "rollout-2026-01-01T00-00-01-plain.jsonl")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "session_meta", "payload": {"id": "x"}}) + "\n")
        turns = [{"turn_id": "a", "parent_turn_id": None, "calls": []}]
        self.assertEqual(own_turns(turns, path), turns)


class ExpandWaitTests(unittest.TestCase):
    def test_parts_sum_to_wait(self):
        waits = [(0.0, 100.0)]
        activity = {
            "think": [(10.0, 30.0)],
            "gen": [(30.0, 40.0)],
            "tools": [(40.0, 60.0)],
        }
        parts = expand_subagent_wait(waits, activity)
        total = parts["think"] + parts["gen"] + parts["tools"] + parts["idle"]
        self.assertAlmostEqual(total, parts["wait"])
        self.assertAlmostEqual(parts["think"], 20.0)
        self.assertAlmostEqual(parts["gen"], 10.0)
        self.assertAlmostEqual(parts["tools"], 20.0)
        self.assertAlmostEqual(parts["idle"], 50.0)

    def test_overlapping_subagents_are_not_double_counted(self):
        waits = [(0.0, 60.0)]
        activity = {
            "think": [(0.0, 30.0), (10.0, 40.0)],
            "gen": [],
            "tools": [],
        }
        parts = expand_subagent_wait(waits, activity)
        self.assertAlmostEqual(parts["think"], 40.0)
        self.assertAlmostEqual(parts["idle"], 20.0)

    def test_tools_yield_to_model_time(self):
        waits = [(0.0, 30.0)]
        activity = {
            "think": [(0.0, 20.0)],
            "gen": [],
            "tools": [(10.0, 30.0)],
        }
        parts = expand_subagent_wait(waits, activity)
        self.assertAlmostEqual(parts["think"], 20.0)
        self.assertAlmostEqual(parts["tools"], 10.0)
        self.assertAlmostEqual(parts["idle"], 0.0)


if __name__ == "__main__":
    unittest.main()
