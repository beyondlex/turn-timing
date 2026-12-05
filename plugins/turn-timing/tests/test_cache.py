import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import statusline
from rollout import parse_turns


def line(record):
    return json.dumps(record) + "\n"


def started(turn_id):
    return {
        "type": "event_msg",
        "timestamp": "2026-01-01T00:00:00Z",
        "payload": {"type": "task_started", "turn_id": turn_id, "started_at": 1000},
    }


def call(turn_id, command, seconds, ts):
    return {
        "type": "event_msg",
        "timestamp": ts,
        "payload": {
            "type": "item_completed",
            "turn_id": turn_id,
            "item": {
                "type": "CommandExecution",
                "parsed_cmd": [{"type": "unknown", "cmd": command}],
                "duration": {"secs": seconds, "nanos": 0},
                "status": "completed",
            },
        },
    }


class IncrementalCacheTests(unittest.TestCase):
    def setUp(self):
        statusline._CACHE.clear()
        self.handle = tempfile.NamedTemporaryFile(
            "w", suffix=".jsonl", delete=False, encoding="utf-8"
        )
        self.handle.write(line(started("t1")))
        self.handle.write(line(call("t1", "ls", 1, "2026-01-01T00:00:01Z")))
        self.handle.close()

    def tearDown(self):
        os.unlink(self.handle.name)

    def test_append_is_picked_up(self):
        first = statusline.load_turns(self.handle.name)
        self.assertEqual(len(first[-1]["calls"]), 1)

        with open(self.handle.name, "a", encoding="utf-8") as handle:
            handle.write(line(call("t1", "cargo test", 2, "2026-01-01T00:00:03Z")))

        second = statusline.load_turns(self.handle.name)
        fresh = parse_turns(self.handle.name)
        self.assertEqual(len(second[-1]["calls"]), 2)
        self.assertEqual(
            [c["label"] for c in second[-1]["calls"]],
            [c["label"] for c in fresh[-1]["calls"]],
        )

    def test_partial_trailing_line_is_not_lost(self):
        statusline.load_turns(self.handle.name)
        with open(self.handle.name, "a", encoding="utf-8") as handle:
            handle.write('{"type": "event_msg", "payload": {"type": "task_st')
        statusline.load_turns(self.handle.name)
        with open(self.handle.name, "a", encoding="utf-8") as handle:
            handle.write('arted", "turn_id": "t2"}}\n')
        turns = statusline.load_turns(self.handle.name)
        self.assertEqual(turns[-1]["turn_id"], "t2")

    def test_rewritten_file_is_reparsed(self):
        statusline.load_turns(self.handle.name)
        with open(self.handle.name, "w", encoding="utf-8") as handle:
            handle.write(line(started("t9")))
        turns = statusline.load_turns(self.handle.name)
        self.assertEqual(turns[0]["turn_id"], "t9")


if __name__ == "__main__":
    unittest.main()
