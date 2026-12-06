"""Parse a Codex rollout file into per-turn tool-call timings."""

import shlex
import json
import os
from pathlib import Path
from datetime import datetime


def codex_home():
    """Return the Codex home directory, honouring CODEX_HOME."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def find_rollout(thread_id):
    """Locate the rollout file for a thread id."""
    sessions = codex_home() / "sessions"
    if not sessions.is_dir():
        return None
    if thread_id:
        matches = sorted(sessions.rglob(f"*{thread_id}*.jsonl"))
        if matches:
            return matches[-1]
    return None


def latest_rollout():
    """Return the most recently modified rollout file, or None."""
    sessions = codex_home() / "sessions"
    if not sessions.is_dir():
        return None
    newest = None
    newest_mtime = -1.0
    for path in sessions.rglob("rollout-*.jsonl"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime > newest_mtime:
            newest = path
            newest_mtime = mtime
    return newest


_META_CACHE = {}
_SUBAGENT_CACHE = {}


def read_session_meta(path):
    """Return the session_meta payload for a rollout, or {}.

    Rolls are append-only and session_meta is always the first record, so only
    the first line is read. Results are cached by file signature.
    """
    try:
        stat = os.stat(path)
    except OSError:
        return {}
    key = (stat.st_size, stat.st_mtime_ns)
    cached = _META_CACHE.get(path)
    if cached and cached[0] == key:
        return cached[1]
    payload = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            line = handle.readline()
        record = json.loads(line)
        if record.get("type") == "session_meta":
            value = record.get("payload")
            if isinstance(value, dict):
                payload = value
    except (OSError, json.JSONDecodeError, ValueError):
        payload = {}
    _META_CACHE[path] = (key, payload)
    return payload


def find_subagent_rollouts(parent_thread_id):
    """Return rollout paths whose session_meta points at parent_thread_id."""
    sessions = codex_home() / "sessions"
    if not (parent_thread_id and sessions.is_dir()):
        return []
    cached = _SUBAGENT_CACHE.get(parent_thread_id)
    if cached is not None and cached[0] == _sessions_signature(sessions):
        return cached[1]
    # Child file names never contain the parent id, so meta must be read. Limit
    # the scan to recent date directories to keep the first read cheap.
    matches = []
    for path in _recent_rollouts(sessions):
        meta = read_session_meta(path)
        if meta.get("parent_thread_id") == parent_thread_id:
            matches.append(path)
    result = sorted(matches)
    _SUBAGENT_CACHE[parent_thread_id] = (
        _sessions_signature(sessions),
        result,
    )
    return result


def _sessions_signature(sessions):
    """Cheap fingerprint for the sessions tree (date dirs change on new files)."""
    try:
        latest = 0.0
        for day in sessions.iterdir():
            if day.is_dir():
                latest = max(latest, day.stat().st_mtime)
    except OSError:
        return 0.0
    return latest


def _recent_rollouts(sessions, months_back=2):
    """Return rollout files from the most recent months.

    Layout is sessions/<year>/<month>/<day>/rollout-*.jsonl.
    """
    months = []
    try:
        for year in sessions.iterdir():
            if not year.is_dir():
                continue
            for month in year.iterdir():
                if month.is_dir():
                    months.append(month)
    except OSError:
        return []
    months.sort(reverse=True)
    files = []
    for month in months[:months_back]:
        files.extend(month.rglob("rollout-*.jsonl"))
    return files


def own_turns(turns, path):
    """Drop turns inherited from a forked parent snapshot.

    A fork copies the parent's prior turns into the child rollout. Only turns
    whose attribution points at another turn were actually run by this thread.
    """
    meta = read_session_meta(path)
    if not (meta.get("forked_from_id") or meta.get("parent_thread_id")):
        return turns
    owned = [turn for turn in turns if turn.get("parent_turn_id")]
    return owned or turns


def subagent_activity(parent_thread_id, cache=None):
    """Collect a subagent's timed activity, split into think/gen/tools/wait.

    Returns a dict with interval lists so the caller can intersect them with the
    parent's wait windows. Values are never summed across subagents naively:
    parallel children overlap, so intervals must be unioned.
    """
    cache = cache if cache is not None else {}
    cached = cache.get(parent_thread_id)
    if cached is not None:
        return cached
    activity = {
        "ids": [],
        "think": [],
        "gen": [],
        "tools": [],
        "wait": [],
        "ttft": [],
        "intervals": [],
        "tokens": 0.0,
    }
    for path in find_subagent_rollouts(parent_thread_id):
        meta = read_session_meta(path)
        child_id = meta.get("id")
        turns = own_turns(parse_turns(path), path)
        if child_id:
            activity["ids"].append(child_id)
        for turn in turns:
            activity["think"].extend(turn.get("reasoning_intervals") or [])
            activity["gen"].extend(turn.get("answer_intervals") or [])
            activity["tools"].extend(turn.get("tool_intervals") or [])
            activity["wait"].extend(turn.get("polling_intervals") or [])
            activity["ttft"].extend(turn.get("ttft_intervals") or [])
            start = turn.get("started_ts")
            end = turn.get("last_ts")
            if isinstance(start, (int, float)) and isinstance(end, (int, float)):
                activity["intervals"].append((start, end))
            for response in turn.get("responses") or []:
                activity["tokens"] += response.get("output_tokens") or 0
    cache[parent_thread_id] = activity
    return activity


def subagent_tokens(parent_thread_id):
    """Sum output tokens produced by subagent rollouts of a parent thread."""
    total = 0
    count = 0
    for path in find_subagent_rollouts(parent_thread_id):
        produced = 0
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    if record.get("type") != "token_usage_record":
                        continue
                    payload = record.get("payload") or {}
                    usage = payload.get("usage") or {}
                    value = usage.get("output_tokens")
                    if isinstance(value, (int, float)):
                        produced += value
        except OSError:
            continue
        total += produced
        count += 1
    return count, total


def duration_seconds(value):
    """Convert a {secs, nanos} duration into seconds."""
    if isinstance(value, dict):
        secs = value.get("secs") or 0
        nanos = value.get("nanos") or 0
        if isinstance(secs, (int, float)) and isinstance(nanos, (int, float)):
            return float(secs) + float(nanos) / 1e9
    return None


def parse_timestamp(value):
    """Parse an ISO-8601 rollout timestamp into epoch seconds."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def tool_label(item):
    """Return a display label and category for a completed tool item."""
    kind = item.get("type")
    if kind == "CommandExecution":
        return "shell", command_label(item)
    if kind == "McpToolCall":
        server = item.get("server") or "mcp"
        tool = item.get("tool") or "tool"
        return f"MCP({server})", str(tool)
    if kind == "FileChange":
        changes = item.get("changes") or {}
        if isinstance(changes, dict) and changes:
            paths = list(changes.keys())
            first = os.path.basename(paths[0])
            label = first if len(paths) == 1 else f"{first} +{len(paths) - 1}"
        else:
            label = "files"
        return "edit", label
    return None, None


_POLLING_TOOLS = {
    "write_stdin",
    "wait",
    "sleep",
    "wait_agent",
    "wait_agents",
}


def is_polling_call(name):
    """Return True when a tool call only waits on an already-running process."""
    return str(name or "") in _POLLING_TOOLS


def command_label(item):
    """Return a readable command string for a CommandExecution item."""
    parsed = item.get("parsed_cmd")
    if isinstance(parsed, list):
        for entry in parsed:
            if isinstance(entry, dict):
                cmd = entry.get("cmd")
                if isinstance(cmd, str) and cmd.strip():
                    return cmd.strip()

    command = item.get("command")
    if isinstance(command, str) and command.strip():
        return command.strip()
    if isinstance(command, list):
        parts = [part for part in command if isinstance(part, str)]
        if len(parts) >= 3 and parts[1] in ("-lc", "-c", "-lic"):
            return parts[-1].strip()
        if parts:
            return " ".join(parts).strip()
    return "(command)"


_WRAPPERS = {
    "sudo", "time", "nohup", "env", "exec", "command", "builtin",
}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
_SKIP_WORDS = {
    "cd", "export", "set", "unset", "alias", "source", "if", "then", "else",
    "elif", "fi", "for", "do", "done", "while", "until", "case", "esac",
    "return", "exit", "true", "false", ":", "(", ")", "{", "}", "!",
}
# Commands whose meaning lives in their first argument (cargo test vs cargo build).
_SUBCOMMANDS = {"cargo", "git", "go", "npm", "pnpm", "yarn", "docker", "kubectl", "gh"}


def command_key(label):
    """Reduce a command line to a stable key like 'cargo test' or 'git push'."""
    if not label or label == "(command)":
        return "(command)"
    segments = [segment.strip() for segment in label.split(";") if segment.strip()]
    for segment in segments:
        for piece in segment.split("&&"):
            piece = piece.strip()
            if not piece or piece.startswith("#"):
                continue
            try:
                tokens = shlex.split(piece, posix=True)
            except ValueError:
                tokens = piece.split()
            tokens = _unwrap(tokens)
            if not tokens:
                continue
            first = os.path.basename(tokens[0])
            if first in _SKIP_WORDS:
                continue
            if first in _SUBCOMMANDS:
                words = [first]
                for token in tokens[1:]:
                    if token.startswith("-"):
                        break
                    words.append(token)
                    break
                return " ".join(words)
            return first
    return "(command)"


def _unwrap(tokens):
    """Strip prefixes and script wrappers to reach the real command tokens."""
    while tokens:
        first = os.path.basename(tokens[0])
        if first in _WRAPPERS:
            tokens = tokens[1:]
            # Drop wrapper options such as `sudo -E` or `env -i`.
            while tokens and tokens[0].startswith("-"):
                tokens = tokens[1:]
            continue
        if first in _SHELLS and len(tokens) >= 3 and tokens[1].startswith("-"):
            try:
                inner = shlex.split(tokens[-1], posix=True)
            except ValueError:
                inner = tokens[-1].split()
            if inner:
                tokens = inner
                continue
            return []
        if "=" in tokens[0] and not tokens[0].startswith("/"):
            tokens = tokens[1:]
            continue
        if first == "cd":
            tokens = tokens[2:]
            continue
        if first == "for" and len(tokens) >= 4 and "in" in tokens:
            try:
                do_index = tokens.index("do")
            except ValueError:
                return []
            tokens = tokens[do_index + 1:]
            continue
        if first in _SKIP_WORDS:
            tokens = tokens[1:]
            continue
        if tokens[0].startswith("$"):
            return []
        return tokens
    return []


def parse_turns(path, limit_bytes=None):
    """Return the turns in a rollout file, oldest first.

    When ``limit_bytes`` is set, only the first ``limit_bytes`` bytes are read.
    The line reader returns partial trailing lines only up to the limit, so a
    cached prefix can be reused without re-reading the whole file.
    """
    turns = []
    if limit_bytes is None:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return _consume(handle, [], {})
    with open(path, "rb") as handle:
        data = handle.read(limit_bytes)
    text = data.decode("utf-8", "replace")
    lines = text.splitlines()
    return _consume(lines, [], {})


def _consume(lines, turns, by_id):
    """Consume rollout lines, appending to the given turn state."""
    if not by_id:
        for turn in turns:
            if turn.get("turn_id"):
                by_id[turn["turn_id"]] = turn
    current = None
    cursor = None
    if turns:
        current = turns[-1]
        if current.get("status") != "running":
            current = None
        if current is not None:
            cursor = current.get("last_ts")

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue

        kind = payload.get("type")
        if kind == "task_started":
            attribution = payload.get("turn_attribution")
            parent_turn = None
            if isinstance(attribution, dict):
                parent_turn = attribution.get("parent_turn_id")
            turn = {
                "turn_id": payload.get("turn_id"),
                "parent_turn_id": parent_turn,
                "started_at": payload.get("started_at"),
                "started_ts": parse_timestamp(record.get("timestamp")),
                "completed_at": None,
                "duration_ms": None,
                "time_to_first_token_ms": None,
                "status": "running",
                "calls": [],
                "reasoning_seconds": 0.0,
                "answer_seconds": 0.0,
                "model_seconds": 0.0,
                "last_ts": parse_timestamp(record.get("timestamp")),
                "pending_calls": {},
                "responses": [],
                "tool_intervals": [],
            }
            turns.append(turn)
            if turn["turn_id"]:
                by_id[turn["turn_id"]] = turn
            current = turn
            cursor = parse_timestamp(record.get("timestamp"))
            continue

        if kind in ("task_complete", "turn_aborted"):
            turn = by_id.get(payload.get("turn_id")) or current
            if turn is None:
                continue
            now = parse_timestamp(record.get("timestamp"))
            if now is not None:
                turn["last_ts"] = now
                if turn["started_ts"] is not None:
                    turn["measured_seconds"] = max(
                        turn.get("measured_seconds") or 0.0, now - turn["started_ts"]
                    )
            turn["completed_at"] = payload.get("completed_at")
            turn["duration_ms"] = payload.get("duration_ms")
            turn["time_to_first_token_ms"] = payload.get("time_to_first_token_ms")
            if isinstance(payload.get("time_to_first_token_ms"), (int, float)):
                turn["ttft_seconds"] = (
                    payload["time_to_first_token_ms"] / 1000.0
                )
            turn["status"] = (
                "interrupted"
                if kind == "turn_aborted"
                else "complete"
            )
            if current is turn:
                current = None
                cursor = None
            continue

        # Track tool start/end timestamps so the wait is measured from the
        # timeline, not from the unreliable per-call duration field.
        if record.get("type") == "response_item":
            now = parse_timestamp(record.get("timestamp"))
            call_id = payload.get("call_id")
            tool_name = payload.get("name")
            if now is not None and cursor is not None and current is not None:
                cursor = max(cursor, now)
            if now is not None and call_id:
                turn = current
                if turn is not None:
                    turn["last_ts"] = max(turn.get("last_ts") or 0.0, now)
                    pending = turn.setdefault("pending_calls", {})
                    if payload.get("type") in ("function_call", "custom_tool_call"):
                        pending[call_id] = (now, tool_name)
                    elif payload.get("type") in (
                        "function_call_output",
                        "custom_tool_call_output",
                    ):
                        entry = pending.pop(call_id, None)
                        if entry is not None:
                            started, name = entry
                            if is_polling_call(name):
                                turn.setdefault("polling_intervals", []).append(
                                    (started, max(started, now))
                                )
                            else:
                                ended = max(started, now)
                                turn["tool_span_seconds"] = (
                                    turn.get("tool_span_seconds") or 0.0
                                ) + (ended - started)
                                turn.setdefault("tool_intervals", []).append(
                                    (started, ended)
                                )
                                turn["tool_spans"] = turn.get("tool_spans", 0) + 1
            continue

        if record.get("type") == "token_usage_record":
            turn = current
            if turn is not None:
                usage = payload.get("usage") or {}
                out_tokens = usage.get("output_tokens")
                if isinstance(out_tokens, (int, float)):
                    reasoning_tokens = usage.get("reasoning_output_tokens") or 0
                    ts = parse_timestamp(record.get("timestamp"))
                    reason_ts = turn.get("last_reasoning_ts")
                    decode_seconds = None
                    if isinstance(ts, (int, float)) and isinstance(
                        reason_ts, (int, float)
                    ):
                        gap = ts - reason_ts
                        if 0 < gap <= 2.0:
                            decode_seconds = gap
                    turn["responses"].append(
                        {
                            "ts": ts,
                            "output_tokens": out_tokens,
                            "reasoning_tokens": reasoning_tokens,
                            "decode_seconds": decode_seconds,
                            "decode_tokens": max(
                                0, out_tokens - reasoning_tokens
                            ),
                        }
                    )
            continue

        if kind == "item_completed":
            item = payload.get("item")
            if not isinstance(item, dict):
                continue
            now = parse_timestamp(record.get("timestamp"))
            turn = by_id.get(payload.get("turn_id")) or current
            span = 0.0
            if turn is not None and now is not None and cursor is not None:
                turn["last_ts"] = max(turn.get("last_ts") or 0.0, now)
                kind = item.get("type")
                span = max(0.0, now - cursor)
                if kind == "Reasoning":
                    turn["last_reasoning_ts"] = now
                    turn["reasoning_seconds"] += span
                    turn["model_seconds"] += span
                    if cursor is not None:
                        turn.setdefault("reasoning_intervals", []).append(
                            (cursor, now)
                        )
                elif kind == "AgentMessage":
                    turn["answer_seconds"] += span
                    turn["model_seconds"] += span
                    if cursor is not None:
                        turn.setdefault("answer_intervals", []).append(
                            (cursor, now)
                        )
                elif kind in ("FileChange",):
                    pass
                elif kind not in ("CommandExecution", "McpToolCall"):
                    turn["model_seconds"] += span
            if now is not None:
                cursor = now
            category, label = tool_label(item)
            if category is None:
                continue
            seconds = duration_seconds(item.get("duration"))
            if seconds is None and category == "edit" and now is not None:
                # FileChange has no duration field; use the elapsed span instead.
                seconds = span
            if seconds is None:
                continue
            if turn is None:
                continue
            turn["calls"].append(
                {
                    "category": category,
                    "label": label,
                    "command_key": command_key(label) if category == "shell" else None,
                    "seconds": seconds,
                    "status": item.get("status"),
                    "timestamp": record.get("timestamp"),
                }
            )
    return turns


def percentile(values, fraction):
    """Return the percentile of a non-empty list using nearest-rank."""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def summarize(turn):
    """Aggregate one turn's calls into display-ready statistics."""
    calls = turn.get("calls") or []
    span_tool = tool_union_seconds(turn)
    total_tool = (
        span_tool if isinstance(span_tool, (int, float)) and span_tool > 0
        else sum(call["seconds"] for call in calls)
    )
    wall = turn_wall_seconds(turn)
    # Model time is whatever wall time is not spent on tools or waiting.
    parts = breakdown(turn, wall, total_tool)
    model_seconds = max(
        0.0,
        (parts["wall"] or 0.0) - parts["tools"] - parts["wait"],
    )

    groups = {}
    for call in calls:
        bucket = groups.setdefault(call["category"], [])
        bucket.append(call)

    categories = []
    for category, bucket in groups.items():
        seconds = [call["seconds"] for call in bucket]
        categories.append(
            {
                "category": category,
                "count": len(bucket),
                "total": sum(seconds),
                "p50": percentile(seconds, 0.5),
                "p90": percentile(seconds, 0.9),
                "max": max(seconds),
            }
        )
    categories.sort(key=lambda entry: entry["total"], reverse=True)

    # Scale per-call durations so category/command totals match the measured
    # span total; duration alone under-reports many fast commands.
    duration_total = sum(call["seconds"] for call in calls)
    scale = total_tool / duration_total if duration_total > 0 else 0.0

    def scaled(entry):
        return {
            "count": entry["count"],
            "total": entry["total"] * scale,
            "p50": entry["p50"] * scale,
            "p90": entry["p90"] * scale,
            "max": entry["max"] * scale,
        }

    categories = [
        {**scaled(entry), "category": entry["category"]} for entry in categories
    ]

    commands = {}
    for call in calls:
        if call.get("category") != "shell":
            continue
        key = call.get("command_key") or command_key(call.get("label", ""))
        commands.setdefault(key, []).append(call)

    by_command = []
    for key, bucket in commands.items():
        seconds = [call["seconds"] for call in bucket]
        by_command.append(
            {
                "command": key,
                "count": len(bucket),
                "total": sum(seconds),
                "p50": percentile(seconds, 0.5),
                "p90": percentile(seconds, 0.9),
                "max": max(seconds),
            }
        )
    by_command.sort(key=lambda entry: entry["total"], reverse=True)
    by_command = [
        {**scaled(entry), "command": entry["command"]} for entry in by_command
    ]

    slowest = sorted(calls, key=lambda call: call["seconds"], reverse=True)[:3]

    edges = [0.5, 2.0, 10.0]
    histogram = [0] * (len(edges) + 1)
    for call in calls:
        index = 0
        for edge in edges:
            if call["seconds"] >= edge:
                index += 1
        histogram[index] += 1

    return {
        "call_count": len(calls),
        "tool_seconds": total_tool,
        "tool_seconds_source": "union" if span_tool else "duration",
        "wait_seconds": polling_union_seconds(turn),
        "model_seconds": model_seconds,
        "token_speed": token_speed(turn),
        "wall_seconds": wall,
        "breakdown": parts,
        "categories": categories,
        "commands": by_command,
        "slowest": slowest,
        "histogram": histogram,
        "histogram_edges": edges,
    }


def polling_union_seconds(turn):
    """Time covered by polling calls that only wait on another process."""
    return _interval_union(turn.get("polling_intervals") or [])


def _interval_union(intervals):
    if not intervals:
        return 0.0
    ordered = sorted(intervals)
    total = 0.0
    start, end = ordered[0]
    for begin, finish in ordered[1:]:
        if begin <= end:
            end = max(end, finish)
        else:
            total += end - start
            start, end = begin, finish
    total += end - start
    return max(0.0, total)


def _clip(intervals, window):
    """Clip intervals to a window, returning non-empty pieces."""
    start, end = window
    clipped = []
    for a, b in intervals:
        lo, hi = max(a, start), min(b, end)
        if hi > lo:
            clipped.append((lo, hi))
    return clipped


def expand_subagent_wait(wait_intervals, activity):
    """Attribute parent wait windows to subagent think/gen/tools/idle.

    The parent's wait windows are the source of truth for total wait time.
    Subagent intervals are intersected with them, so parallel children are
    never double counted and the parts sum back to the wait total.
    """
    result = {"think": 0.0, "gen": 0.0, "tools": 0.0, "idle": 0.0, "wait": 0.0}
    if not wait_intervals:
        return result
    total_wait = _interval_union(wait_intervals)
    result["wait"] = total_wait
    occupied = []
    # Assign each moment once: thinking and generation are model work and take
    # priority over tool time, which may overlap while a child fans out.
    for key in ("think", "gen", "tools"):
        pieces = []
        for window in wait_intervals:
            pieces.extend(_clip(activity.get(key) or [], window))
        # Remove time already attributed to an earlier, higher-priority kind.
        free = _subtract_intervals(pieces, occupied)
        unioned = _union_intervals(free)
        occupied.extend(unioned)
        result[key] = _interval_union(unioned)
    # Subtract everything the subagents were doing to find true idle waiting.
    result["idle"] = max(0.0, total_wait - _interval_union(occupied))
    return result


def _subtract_intervals(pieces, taken):
    """Return pieces minus any time already covered by taken intervals."""
    if not taken:
        return pieces
    free = []
    for a, b in pieces:
        cursor = a
        for t0, t1 in sorted(taken):
            if t1 <= cursor or t0 >= b:
                continue
            if t0 > cursor:
                free.append((cursor, min(t0, b)))
            cursor = max(cursor, t1)
            if cursor >= b:
                break
        if cursor < b:
            free.append((cursor, b))
    return free


def _union_intervals(intervals):
    """Merge overlapping intervals and return the merged list."""
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [list(ordered[0])]
    for begin, finish in ordered[1:]:
        if begin <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], finish)
        else:
            merged.append([begin, finish])
    return [(a, b) for a, b in merged]


def breakdown(turn, wall, tool_seconds):
    """Split wall time into parts that sum back to the wall time.

    tools + wait + ttft + think + gen are measured. ``other`` is the remainder
    (model scheduling, retries, uncovered gaps). Parts are clamped so the
    remainder never goes negative.
    """
    ttft = turn.get("ttft_seconds") or 0.0
    return parts_breakdown(
        wall,
        tool_seconds,
        polling_union_seconds(turn),
        ttft,
        turn.get("reasoning_seconds") or 0.0,
        turn.get("answer_seconds") or 0.0,
    )


def parts_breakdown(wall, tools, wait, ttft, think, gen):
    """Clamp parts in order so they sum exactly to the wall time."""
    wall = wall or 0.0
    tools = min(tools or 0.0, wall)
    remaining = max(0.0, wall - tools)
    wait = min(wait or 0.0, remaining)
    remaining -= wait
    ttft = min(ttft or 0.0, remaining)
    remaining -= ttft
    think = min(think or 0.0, remaining)
    remaining -= think
    gen = min(gen or 0.0, remaining)
    remaining -= gen
    return {
        "wall": wall,
        "tools": tools,
        "wait": wait,
        "ttft": ttft,
        "think": think,
        "gen": gen,
        "other": max(0.0, remaining),
    }


def summarize_session(turns, now=None, subagent_activity_data=None):
    """Aggregate every turn using the same accounting as summarize.

    Tool waits across turns are sequential, so their union times add up.
    A running turn keeps ticking until the current time.
    """
    calls = []
    total_wall = 0.0
    total_tool = 0.0
    total_wait = 0.0
    wait_intervals = []
    total_ttft = 0.0
    reasoning = 0.0
    answer = 0.0
    tokens = 0.0
    model_measured = 0.0
    decode_tokens = 0.0
    decode_seconds = 0.0

    for turn in turns:
        calls.extend(turn.get("calls") or [])
        wall = turn_wall_seconds(turn)
        total_wall += wall or 0.0
        total_tool += tool_union_seconds(turn)
        total_wait += polling_union_seconds(turn)
        wait_intervals.extend(turn.get("polling_intervals") or [])
        total_ttft += turn.get("ttft_seconds") or 0.0
        reasoning += turn.get("reasoning_seconds") or 0.0
        answer += turn.get("answer_seconds") or 0.0
        speed = token_speed(turn)
        if speed:
            tokens += speed["output_tokens"]
            model_measured += speed["seconds"]
            decode_tokens += speed.get("decode_tokens") or 0
            decode_seconds += speed.get("decode_seconds") or 0

    model_seconds = max(0.0, total_wall - total_tool) if total_tool else 0.0
    wait_parts = None
    if subagent_activity_data:
        wait_parts = expand_subagent_wait(wait_intervals, subagent_activity_data)
    duration_total = sum(call["seconds"] for call in calls)
    scale = total_tool / duration_total if duration_total > 0 else 0.0

    groups = {}
    for call in calls:
        groups.setdefault(call["category"], []).append(call)
    categories = []
    for category, bucket in groups.items():
        categories.append(
            {
                "category": category,
                "count": len(bucket),
                "total": sum(call["seconds"] for call in bucket) * scale,
            }
        )
    categories.sort(key=lambda entry: entry["total"], reverse=True)

    commands = {}
    for call in calls:
        if call.get("category") != "shell":
            continue
        key = call.get("command_key") or command_key(call.get("label", ""))
        commands.setdefault(key, []).append(call)
    by_command = [
        {
            "command": key,
            "count": len(bucket),
            "total": sum(call["seconds"] for call in bucket) * scale,
        }
        for key, bucket in commands.items()
    ]
    by_command.sort(key=lambda entry: entry["total"], reverse=True)

    return {
        "turn_count": len(turns),
        "call_count": len(calls),
        "tool_seconds": total_tool,
        "wait_seconds": total_wait,
        "wait_parts": wait_parts,
        "model_seconds": model_seconds,
        "reasoning_seconds": reasoning,
        "answer_seconds": answer,
        "wall_seconds": total_wall,
        "breakdown": parts_breakdown(
            total_wall, total_tool, total_wait, total_ttft, reasoning, answer
        ),
        "token_speed": (
            {
                "tokens_per_second": tokens / model_measured,
                "decode_tokens_per_second": (
                    decode_tokens / decode_seconds if decode_seconds > 0 else None
                ),
                "decode_tokens": decode_tokens,
                "decode_seconds": decode_seconds,
                "output_tokens": tokens,
                "seconds": model_measured,
            }
            if model_measured > 0 and tokens > 0
            else None
        ),
        "categories": categories,
        "commands": by_command,
    }


def tool_union_seconds(turn):
    """Wall time covered by tool calls, counting parallel overlap once."""
    intervals = turn.get("tool_intervals") or []
    if not intervals:
        return turn.get("tool_span_seconds") or 0.0
    ordered = sorted(intervals)
    total = 0.0
    start, end = ordered[0]
    for begin, finish in ordered[1:]:
        if begin <= end:
            end = max(end, finish)
        else:
            total += end - start
            start, end = begin, finish
    total += end - start
    return max(0.0, total)


def token_speed(turn, extra_tokens=0):
    """Estimate output tokens per second over actual model activity.

    Each usage record marks the end of one model response. A response's window
    starts when the previous response ended (or when the turn started) and ends
    when this response's usage is recorded. Tool waits inside that window are
    subtracted, so the denominator is time the model was producing, not queues
    or scheduling gaps.
    """
    responses = turn.get("responses") or []
    if not responses:
        return None
    ordered = [r for r in responses if isinstance(r.get("ts"), (int, float))]
    if len(ordered) < 1:
        return None
    tool_intervals = turn.get("tool_intervals") or []
    polling = turn.get("polling_intervals") or []
    busy = tool_intervals + polling
    # Each response covers a window from the previous response (or the turn's
    # start) to when this response's usage was recorded. Tool execution inside
    # the window is removed, leaving time the model was actually working.
    elapsed = 0.0
    window_tokens = 0.0
    previous = turn.get("started_ts")
    for index, response in enumerate(ordered):
        end = response["ts"]
        start = previous if isinstance(previous, (int, float)) else end
        window = max(0.0, end - start)
        if busy and window > 0:
            window -= sum(
                max(0.0, min(end, finish) - max(start, begin))
                for begin, finish in busy
            )
        elapsed += max(0.0, window)
        window_tokens += response.get("output_tokens") or 0
        previous = end
    # Tokens with no measured window cannot be paired with time here; callers
    # that want to include subagent tokens must also add their time.
    rate_tokens = window_tokens
    rate_seconds = elapsed
    if rate_seconds <= 0 or rate_tokens <= 0:
        return None
    decode_tokens = sum(
        (response.get("decode_tokens") or 0)
        for response in ordered
        if response.get("decode_seconds")
    )
    decode_seconds = sum(
        response["decode_seconds"]
        for response in ordered
        if response.get("decode_seconds")
    )
    decode_speed = (
        decode_tokens / decode_seconds if decode_seconds > 0 else None
    )
    return {
        "tokens_per_second": rate_tokens / rate_seconds,
        "decode_tokens_per_second": decode_speed,
        "decode_tokens": decode_tokens,
        "decode_seconds": decode_seconds,
        "output_tokens": rate_tokens,
        "seconds": rate_seconds,
    }


def best_speed(speed):
    """Return the most accurate speed available.

    The whole-response rate (output tokens over time the model was active) is
    the closest available measure of model output speed. The decode-only rate
    is kept as a secondary figure because it only covers the tail of a response.
    """
    if not speed:
        return None, None
    average = speed.get("tokens_per_second")
    if average and average > 0:
        return average, "model"
    decode = speed.get("decode_tokens_per_second")
    if decode and decode > 0:
        return decode, "decode"
    return None, None


def turn_wall_seconds(turn):
    """Return the best available wall duration for a turn."""
    wall = None
    duration_ms = turn.get("duration_ms")
    if isinstance(duration_ms, (int, float)) and duration_ms > 0:
        wall = duration_ms / 1000.0
    if wall is None and turn.get("status") == "running":
        started = turn.get("started_ts")
        last = turn.get("last_ts")
        if isinstance(started, (int, float)):
            import time as _time
            now = _time.time()
            # Subagent rollouts often never write task_complete. Do not let a
            # finished child keep growing forever: stop at its last event once
            # the log has gone quiet.
            if isinstance(last, (int, float)) and now - last > 120:
                return max(0.0, last - started)
            return max(0.0, now - started)
    if wall is None:
        measured = turn.get("measured_seconds")
        if isinstance(measured, (int, float)) and measured > 0:
            wall = measured
    if wall is None:
        started = turn.get("started_ts")
        last = turn.get("last_ts")
        if isinstance(started, (int, float)) and isinstance(last, (int, float)):
            wall = max(0.0, last - started)
    if wall is None:
        started_at = turn.get("started_at")
        if isinstance(started_at, (int, float)):
            import time as _time
            wall = max(0.0, _time.time() - started_at)
    if wall is None:
        return None
    return max(0.0, wall)
