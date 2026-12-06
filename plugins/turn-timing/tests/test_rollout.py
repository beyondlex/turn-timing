import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rollout import (
    command_key,
    duration_seconds,
    parse_turns,
    percentile,
    summarize,
    summarize_session,
)


def write_rollout(records):
    handle = tempfile.NamedTemporaryFile(
        "w", suffix=".jsonl", delete=False, encoding="utf-8"
    )
    try:
        for record in records:
            handle.write(json.dumps(record) + "\n")
    finally:
        handle.close()
    return handle.name


def task_started(turn_id, started_at=1000):
    return {
        "type": "event_msg",
        "payload": {"type": "task_started", "turn_id": turn_id, "started_at": started_at},
    }


def item_completed(turn_id, item, timestamp="2026-01-01T00:00:00Z"):
    return {
        "type": "event_msg",
        "timestamp": timestamp,
        "payload": {"type": "item_completed", "turn_id": turn_id, "item": item},
    }


def task_complete(turn_id, duration_ms):
    return {
        "type": "event_msg",
        "payload": {
            "type": "task_complete",
            "turn_id": turn_id,
            "duration_ms": duration_ms,
            "time_to_first_token_ms": 500,
        },
    }


def shell_item(cmd, secs, nanos=0, status="completed"):
    return {
        "type": "CommandExecution",
        "command": ["/bin/zsh", "-lc", cmd],
        "parsed_cmd": [{"type": "unknown", "cmd": cmd}],
        "duration": {"secs": secs, "nanos": nanos},
        "status": status,
    }


class DurationTests(unittest.TestCase):
    def test_duration_seconds(self):
        self.assertAlmostEqual(
            duration_seconds({"secs": 2, "nanos": 500_000_000}), 2.5
        )
        self.assertIsNone(duration_seconds("2s"))
        self.assertIsNone(duration_seconds(None))

    def test_percentile(self):
        self.assertEqual(percentile([], 0.5), 0.0)
        self.assertEqual(percentile([1, 2, 3, 4, 5], 0.5), 3)
        self.assertEqual(percentile([1, 2, 3, 4, 5], 0.9), 5)


class ParseTests(unittest.TestCase):
    def test_attributes_calls_to_their_turn(self):
        path = write_rollout(
            [
                task_started("t1"),
                item_completed("t1", shell_item("ls", 1)),
                task_complete("t1", 5000),
                task_started("t2", 2000),
                item_completed("t2", shell_item("cargo test", 3)),
                item_completed(
                    "t2",
                    {
                        "type": "McpToolCall",
                        "server": "rust_analyzer",
                        "tool": "symbols",
                        "duration": {"secs": 0, "nanos": 400_000_000},
                    },
                ),
            ]
        )
        try:
            turns = parse_turns(path)
        finally:
            os.unlink(path)

        self.assertEqual([turn["turn_id"] for turn in turns], ["t1", "t2"])
        self.assertEqual(turns[0]["status"], "complete")
        self.assertEqual(turns[0]["duration_ms"], 5000)
        self.assertEqual(len(turns[0]["calls"]), 1)
        self.assertEqual(turns[1]["status"], "running")
        self.assertEqual(len(turns[1]["calls"]), 2)
        self.assertEqual(turns[1]["calls"][1]["category"], "MCP(rust_analyzer)")

    def test_command_label_falls_back_to_argv(self):
        path = write_rollout(
            [
                task_started("t1"),
                item_completed(
                    "t1",
                    {
                        "type": "CommandExecution",
                        "command": ["/bin/bash", "-lc", "echo hi"],
                        "duration": {"secs": 1, "nanos": 0},
                    },
                ),
            ]
        )
        try:
            turns = parse_turns(path)
        finally:
            os.unlink(path)
        self.assertEqual(turns[0]["calls"][0]["label"], "echo hi")

    def test_interrupted_turn_is_marked(self):
        path = write_rollout(
            [
                task_started("t1"),
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "turn_aborted",
                        "turn_id": "t1",
                        "reason": "interrupted",
                        "duration_ms": 4200,
                    },
                },
            ]
        )
        try:
            turns = parse_turns(path)
        finally:
            os.unlink(path)
        self.assertEqual(turns[0]["status"], "interrupted")
        self.assertEqual(turns[0]["duration_ms"], 4200)

    def test_reasoning_time_estimated_from_timestamps(self):
        path = write_rollout(
            [
                task_started("t1"),
                item_completed(
                    "t1",
                    shell_item("ls", 1),
                    timestamp="2026-01-01T00:00:00Z",
                ),
                item_completed(
                    "t1",
                    {"type": "Reasoning", "summary_text": ["thinking"]},
                    timestamp="2026-01-01T00:00:05Z",
                ),
                item_completed(
                    "t1",
                    {"type": "AgentMessage", "content": []},
                    timestamp="2026-01-01T00:00:09Z",
                ),
            ]
        )
        try:
            turns = parse_turns(path)
        finally:
            os.unlink(path)
        self.assertAlmostEqual(turns[0]["reasoning_seconds"], 5.0)
        self.assertAlmostEqual(turns[0]["answer_seconds"], 4.0)

    def test_polling_calls_are_not_counted_as_tool_time(self):
        def response(kind, call_id, name, ts):
            return {
                "type": "response_item",
                "timestamp": ts,
                "payload": {
                    "type": kind,
                    "call_id": call_id,
                    "name": name,
                },
            }

        path = write_rollout(
            [
                task_started("t1"),
                response("function_call", "c1", "exec_command", "2026-01-01T00:00:00Z"),
                response(
                    "function_call_output", "c1", None, "2026-01-01T00:00:10Z"
                ),
                response("function_call", "c2", "write_stdin", "2026-01-01T00:00:10Z"),
                response(
                    "function_call_output", "c2", None, "2026-01-01T00:00:40Z"
                ),
                task_complete("t1", 40000),
            ]
        )
        try:
            turn = parse_turns(path)[0]
        finally:
            os.unlink(path)
        stats = summarize(turn)
        self.assertAlmostEqual(stats["tool_seconds"], 10.0)
        self.assertEqual(len(turn.get("polling_intervals") or []), 1)

    def test_wait_agent_counts_as_wait(self):
        def response(kind, call_id, name, ts):
            return {
                "type": "response_item",
                "timestamp": ts,
                "payload": {"type": kind, "call_id": call_id, "name": name},
            }

        path = write_rollout(
            [
                task_started("t1"),
                response("function_call", "c1", "exec_command", "2026-01-01T00:00:00Z"),
                response("function_call_output", "c1", None, "2026-01-01T00:00:02Z"),
                response("function_call", "c2", "wait_agent", "2026-01-01T00:00:02Z"),
                response("function_call_output", "c2", None, "2026-01-01T00:00:22Z"),
                task_complete("t1", 25000),
            ]
        )
        try:
            turn = parse_turns(path)[0]
        finally:
            os.unlink(path)
        self.assertAlmostEqual(summarize(turn)["tool_seconds"], 2.0)
        self.assertEqual(len(turn.get("polling_intervals") or []), 1)

    def test_gen_does_not_span_intermediate_events(self):
        path = write_rollout(
            [
                task_started("t1"),
                item_completed("t1", shell_item("ls", 1), timestamp="2026-01-01T00:00:01Z"),
                {
                    "type": "response_item",
                    "timestamp": "2026-01-01T00:00:03Z",
                    "payload": {"type": "message", "role": "assistant"},
                },
                item_completed(
                    "t1",
                    {"type": "AgentMessage", "content": []},
                    timestamp="2026-01-01T00:00:04Z",
                ),
            ]
        )
        try:
            turn = parse_turns(path)[0]
        finally:
            os.unlink(path)
        self.assertAlmostEqual(turn["answer_seconds"], 1.0)

    def test_file_change_is_counted_as_edit_tool(self):
        path = write_rollout(
            [
                task_started("t1"),
                item_completed(
                    "t1",
                    {
                        "type": "FileChange",
                        "changes": {
                            "/repo/src/lib.rs": {"type": "update", "unified_diff": ""}
                        },
                        "status": "completed",
                    },
                    timestamp="2026-01-01T00:00:02Z",
                ),
            ]
        )
        try:
            turn = parse_turns(path)[0]
        finally:
            os.unlink(path)
        self.assertEqual(len(turn["calls"]), 1)
        call = turn["calls"][0]
        self.assertEqual(call["category"], "edit")
        self.assertEqual(call["label"], "lib.rs")
        self.assertGreaterEqual(call["seconds"], 0.0)

    def test_breakdown_parts_sum_to_wall(self):
        path = write_rollout(
            [
                task_started("t1"),
                item_completed(
                    "t1",
                    shell_item("cargo test", 3),
                    timestamp="2026-01-01T00:00:03Z",
                ),
                item_completed(
                    "t1",
                    {"type": "Reasoning", "summary_text": []},
                    timestamp="2026-01-01T00:00:08Z",
                ),
                item_completed(
                    "t1",
                    {"type": "AgentMessage", "content": []},
                    timestamp="2026-01-01T00:00:09Z",
                ),
                item_completed(
                    "t1",
                    {
                        "type": "McpToolCall",
                        "server": "poll",
                        "tool": "write_stdin",
                        "duration": {"secs": 5, "nanos": 0},
                    },
                    timestamp="2026-01-01T00:00:14Z",
                ),
                task_complete("t1", 20000),
            ]
        )
        try:
            turn = parse_turns(path)[0]
        finally:
            os.unlink(path)
        parts = summarize(turn)["breakdown"]
        total = (
            parts["tools"]
            + parts["wait"]
            + parts["ttft"]
            + parts["think"]
            + parts["gen"]
            + parts["other"]
        )
        self.assertAlmostEqual(total, parts["wall"])
        self.assertGreaterEqual(parts["other"], 0.0)

    def test_session_breakdown_sums_to_wall(self):
        turns = [
            {"status": "complete", "duration_ms": 10000, "calls": [],
             "tool_intervals": [(0.0, 2.0)], "polling_intervals": [(2.0, 3.0)]},
            {"status": "complete", "duration_ms": 5000, "calls": [],
             "reasoning_seconds": 2.0, "answer_seconds": 1.0},
        ]
        parts = summarize_session(turns)["breakdown"]
        total = (
            parts["tools"]
            + parts["wait"]
            + parts["ttft"]
            + parts["think"]
            + parts["gen"]
            + parts["other"]
        )
        self.assertAlmostEqual(total, parts["wall"])

    def test_ignores_malformed_lines(self):
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".jsonl", delete=False, encoding="utf-8"
        )
        handle.write("not json\n")
        handle.write(json.dumps(task_started("t1")) + "\n")
        handle.write(json.dumps({"type": "event_msg", "payload": "oops"}) + "\n")
        handle.close()
        try:
            turns = parse_turns(handle.name)
        finally:
            os.unlink(handle.name)
        self.assertEqual(len(turns), 1)


class SummaryTests(unittest.TestCase):
    def test_summary_groups_and_histogram(self):
        turn = {
            "calls": [
                {"category": "shell", "label": "a", "seconds": 0.2},
                {"category": "shell", "label": "b", "seconds": 1.0},
                {"category": "shell", "label": "c", "seconds": 3.0},
                {"category": "MCP(x)", "label": "d", "seconds": 12.0},
            ]
        }
        stats = summarize(turn)
        self.assertEqual(stats["call_count"], 4)
        self.assertAlmostEqual(stats["tool_seconds"], 16.2)
        self.assertEqual(stats["histogram"], [1, 1, 1, 1])
        self.assertEqual(stats["slowest"][0]["label"], "d")
        shell = next(c for c in stats["categories"] if c["category"] == "shell")
        self.assertEqual(shell["count"], 3)
        self.assertAlmostEqual(shell["total"], 4.2)

    def test_groups_shell_calls_by_command(self):
        turn = {
            "calls": [
                {"category": "shell", "label": "cd /tmp && cargo test -p core", "seconds": 3.0},
                {"category": "shell", "label": "cargo test -p api --lib", "seconds": 5.0},
                {"category": "shell", "label": "git status", "seconds": 0.1},
                {"category": "MCP(x)", "label": "symbols", "seconds": 1.0},
            ]
        }
        stats = summarize(turn)
        by_name = {entry["command"]: entry for entry in stats["commands"]}
        self.assertEqual(by_name["cargo test"]["count"], 2)
        self.assertAlmostEqual(by_name["cargo test"]["total"], 8.0)
        self.assertEqual(by_name["git status"]["count"], 1)
        self.assertNotIn("MCP(x)", by_name)

    def test_token_speed_uses_response_windows(self):
        turn = {
            "started_ts": 100.0,
            "duration_ms": 20000,
            "responses": [
                {"ts": 105.0, "output_tokens": 1000},
                {"ts": 110.0, "output_tokens": 1000},
            ],
        }
        stats = summarize(turn)
        # Windows are 100→105 and 105→110, so 10s total for 2000 tokens.
        self.assertAlmostEqual(stats["token_speed"]["tokens_per_second"], 200.0)

    def test_decode_speed_prefers_fast_windows(self):
        turn = {
            "started_ts": 100.0,
            "responses": [
                {
                    "ts": 130.0,
                    "output_tokens": 500,
                    "reasoning_tokens": 100,
                    "decode_seconds": 1.0,
                    "decode_tokens": 400,
                },
                {
                    "ts": 160.0,
                    "output_tokens": 500,
                    "reasoning_tokens": 100,
                    "decode_seconds": 1.0,
                    "decode_tokens": 400,
                },
            ],
        }
        speed = summarize(turn)["token_speed"]
        self.assertAlmostEqual(speed["decode_tokens_per_second"], 400.0)

    def test_token_speed_none_without_usage(self):
        stats = summarize({"calls": []})
        self.assertIsNone(stats["token_speed"])

    def test_ttft_is_a_separate_part(self):
        turn = {
            "duration_ms": 20000,
            "time_to_first_token_ms": 3000,
            "ttft_seconds": 3.0,
            "calls": [],
        }
        parts = summarize(turn)["breakdown"]
        self.assertAlmostEqual(parts["ttft"], 3.0)
        total = sum(
            parts[k] for k in ("tools", "wait", "ttft", "think", "gen", "other")
        )
        self.assertAlmostEqual(total, parts["wall"])

    def test_best_speed_prefers_whole_response_rate(self):
        from rollout import best_speed

        value, kind = best_speed(
            {
                "tokens_per_second": 40.0,
                "decode_tokens_per_second": 400.0,
            }
        )
        self.assertAlmostEqual(value, 40.0)
        self.assertEqual(kind, "model")

    def test_speed_uses_think_plus_gen_when_available(self):
        turn = {
            "started_ts": 100.0,
            "duration_ms": 60000,
            "reasoning_seconds": 10.0,
            "answer_seconds": 10.0,
            "responses": [
                {"ts": 120.0, "output_tokens": 3000},
                {"ts": 150.0, "output_tokens": 3000},
            ],
        }
        speed = summarize(turn)["token_speed"]
        # 6000 tokens over 20s of measured thinking + generation.
        self.assertAlmostEqual(speed["tokens_per_second"], 300.0)
        self.assertAlmostEqual(speed["seconds"], 20.0)

    def test_parallel_tool_intervals_count_overlap_once(self):
        turn = {
            "duration_ms": 10000,
            "tool_intervals": [(0.0, 6.0), (1.0, 6.0), (2.0, 6.0)],
            "calls": [
                {"category": "shell", "label": "a", "seconds": 6.0},
                {"category": "shell", "label": "b", "seconds": 5.0},
                {"category": "shell", "label": "c", "seconds": 4.0},
            ],
        }
        stats = summarize(turn)
        self.assertAlmostEqual(stats["tool_seconds"], 6.0)
        self.assertAlmostEqual(stats["model_seconds"], 4.0)
        self.assertAlmostEqual(
            stats["tool_seconds"] + stats["model_seconds"], 10.0
        )

    def test_disjoint_intervals_add_up(self):
        turn = {
            "duration_ms": 10000,
            "tool_intervals": [(0.0, 2.0), (3.0, 5.0)],
            "calls": [],
        }
        stats = summarize(turn)
        self.assertAlmostEqual(stats["tool_seconds"], 4.0)

    def test_session_summary_adds_turns(self):
        turns = [
            {
                "status": "complete",
                "duration_ms": 10000,
                "tool_intervals": [(0.0, 2.0)],
                "calls": [{"category": "shell", "label": "ls", "seconds": 2.0}],
            },
            {
                "status": "complete",
                "duration_ms": 20000,
                "tool_intervals": [(0.0, 5.0)],
                "calls": [{"category": "shell", "label": "cargo test", "seconds": 5.0}],
                "reasoning_seconds": 4.0,
            },
        ]
        stats = summarize_session(turns)
        self.assertEqual(stats["turn_count"], 2)
        self.assertEqual(stats["call_count"], 2)
        self.assertAlmostEqual(stats["wall_seconds"], 30.0)
        self.assertAlmostEqual(stats["tool_seconds"], 7.0)
        self.assertAlmostEqual(stats["wall_seconds"] - stats["tool_seconds"], stats["model_seconds"])
        self.assertAlmostEqual(stats["reasoning_seconds"], 4.0)
        self.assertAlmostEqual(stats["answer_seconds"], 0.0)


class CommandKeyTests(unittest.TestCase):
    def test_reduces_commands_to_programs(self):
        self.assertEqual(command_key("cargo test -p core --lib"), "cargo test")
        self.assertEqual(command_key("cd /tmp && git push -q"), "git push")
        self.assertEqual(command_key("git status --short"), "git status")
        self.assertEqual(command_key("rg -n foo ."), "rg")
        self.assertEqual(command_key("DB=x; sqlite3 \"$DB\" 'select 1'"), "sqlite3")

    def test_unwraps_shell_and_wrappers(self):
        self.assertEqual(command_key("/bin/zsh -lc 'npm run build'"), "npm run")
        self.assertEqual(command_key("sudo -E env FOO=1 npm run build"), "npm run")

    def test_unknown_stays_unknown(self):
        self.assertEqual(command_key(""), "(command)")


if __name__ == "__main__":
    unittest.main()
