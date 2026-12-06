"""Print a detailed per-turn timing report for a Codex rollout log."""

import argparse
import os
import sys

from rollout import (
    best_speed,
    codex_home,
    find_rollout,
    latest_rollout,
    parse_turns,
    read_session_meta,
    subagent_activity,
    summarize,
    summarize_session,
)

SPARK = " ▁▂▃▄▅▆▇█"
COMMAND_WIDTH = 60


def shorten(label, limit, enabled=True):
    if not enabled:
        return label
    flat = " ".join(str(label).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def fmt(seconds):
    if seconds is None:
        return "-"
    if seconds < 10:
        return f"{seconds:.2f}s"
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{int(seconds // 60)}m{int(seconds % 60):02d}s"


def resolve_rollout(args):
    if args.file:
        return args.file
    if args.thread:
        return find_rollout(args.thread)
    return find_rollout(os.environ.get("CODEX_THREAD_ID")) or latest_rollout()


def select_turns(turns, args):
    if not turns:
        return []
    if args.turn is not None:
        wanted = str(args.turn)
        matches = []
        for turn in turns:
            turn_id = str(turn.get("turn_id") or "")
            if turn_id and turn_id.startswith(wanted):
                matches.append(turn)
        return matches[-1:] if matches else []
    # The `!turn-timing-report` call runs inside a turn of its own, so the most
    # recent turn is usually just this command. Skip it unless asked.
    candidates = turns
    if not args.include_current and looks_like_report_turn(turns[-1]):
        candidates = turns[:-1]
    count = max(1, args.turns or 1)
    return candidates[-count:] if candidates else turns[-count:]


def looks_like_report_turn(turn):
    """Detect the turn created by running the report command itself."""
    calls = turn.get("calls") or []
    if not calls:
        return True
    if len(calls) > 2:
        return False
    for call in calls:
        label = str(call.get("label") or "")
        key = str(call.get("command_key") or "")
        if "turn-timing-report" in label or "turn-timing-report" in key:
            return True
    return False


def sparkline(calls, width=40):
    """Render a sparkline of call durations in chronological order."""
    if not calls:
        return ""
    values = [call["seconds"] for call in calls]
    peak = max(values) or 1.0
    if len(values) > width:
        step = len(values) / width
        values = [values[int(index * step)] for index in range(width)]
    chars = []
    for value in values:
        level = min(len(SPARK) - 1, max(1, round(value / peak * (len(SPARK) - 1))))
        chars.append(SPARK[level])
    return "".join(chars)


def bar(seconds, peak, width=24):
    if peak <= 0:
        return ""
    return "█" * max(1, round(seconds / peak * width))


def pct(part, whole):
    """Return part/whole as a percentage string, or '-' when undefined."""
    if not whole or whole <= 0:
        return "-"
    return f"{part / whole * 100:.0f}%"


def print_turn(index, total, turn, show_calls, full):
    stats = summarize(turn)
    calls = turn.get("calls") or []
    status = turn.get("status", "unknown")
    elapsed = stats.get("wall_seconds")
    ttft = turn.get("time_to_first_token_ms")

    print(f"turn {index}/{total}  {turn.get('turn_id', '?')}  [{status}]")
    header = [f"wall {fmt(elapsed)}"]
    if isinstance(ttft, (int, float)):
        header.append(f"first token {fmt(ttft / 1000.0)}")
    header.append(f"calls {stats['call_count']}")
    header.append(f"tool time {fmt(stats['tool_seconds'])}")
    print("  " + "  |  ".join(header))

    parts = stats.get("breakdown") or {}
    speed = stats.get("token_speed")
    value, kind = best_speed(speed)
    if value:
        label = "model" if kind == "model" else "decode"
        print(
            f"  token speed ~{value:.0f} tok/s ({label})"
        )

    if parts:
        wall = parts["wall"]
        total = (
            parts["tools"]
            + parts["wait"]
            + parts["ttft"]
            + parts["think"]
            + parts["gen"]
            + parts["other"]
        )
        print(
            f"  time breakdown of {fmt(wall)} wall:"
            f"  tools {fmt(parts['tools'])} ({pct(parts['tools'], wall)})"
            f"  |  wait {fmt(parts['wait'])} ({pct(parts['wait'], wall)})"
        )
        print(
            f"    ttft {fmt(parts['ttft'])} ({pct(parts['ttft'], wall)})"
            f"  |  think {fmt(parts['think'])} ({pct(parts['think'], wall)})"
            f"  |  gen {fmt(parts['gen'])} ({pct(parts['gen'], wall)})"
        )
        print(
            f"    other {fmt(parts['other'])} ({pct(parts['other'], wall)})"
        )
        print(
            f"  check: {fmt(total)} of {fmt(wall)} wall"
            f"  {'OK' if abs(total - wall) < 0.5 else 'MISMATCH'}"
        )
    print()

    if not stats["categories"]:
        print("  no tool calls recorded")
        print()
        return

    print(
        f"  {'category':<22}{'calls':>6}{'total':>9}{'wall%':>7}{'tool%':>7}"
        f"{'p50':>8}{'p90':>8}{'max':>8}"
    )
    for entry in stats["categories"]:
        print(
            f"  {entry['category']:<22}"
            f"{entry['count']:>6}"
            f"{fmt(entry['total']):>9}"
            f"{pct(entry['total'], elapsed):>7}"
            f"{pct(entry['total'], stats['tool_seconds']):>7}"
            f"{fmt(entry['p50']):>8}"
            f"{fmt(entry['p90']):>8}"
            f"{fmt(entry['max']):>8}"
        )
    print()

    if stats["commands"]:
        print(
            f"  {'command':<28}{'calls':>6}{'total':>9}{'wall%':>7}{'tool%':>7}"
            f"{'p50':>8}{'p90':>8}{'max':>8}"
        )
        for entry in stats["commands"]:
            print(
                f"  {shorten(entry['command'], 27, enabled=not full):<28}"
                f"{entry['count']:>6}"
                f"{fmt(entry['total']):>9}"
                f"{pct(entry['total'], elapsed):>7}"
                f"{pct(entry['total'], stats['tool_seconds']):>7}"
                f"{fmt(entry['p50']):>8}"
                f"{fmt(entry['p90']):>8}"
                f"{fmt(entry['max']):>8}"
            )
        print()

    edges = stats["histogram_edges"]
    labels = [f"<{edges[0]}s"]
    for low, high in zip(edges, edges[1:]):
        labels.append(f"{low}-{high}s")
    labels.append(f">{edges[-1]}s")
    peak = max(stats["histogram"]) or 1
    print("  distribution")
    for label, count in zip(labels, stats["histogram"]):
        print(f"    {label:<8}{count:>4}  {bar(count, peak)}")
    print()

    ordered = sorted(calls, key=lambda call: call["seconds"], reverse=True)
    limit = max(1, show_calls)
    print(f"  slowest {min(limit, len(ordered))} calls")
    for call in ordered[:limit]:
        label = shorten(call["label"], COMMAND_WIDTH, enabled=not full)
        print(f"    {fmt(call['seconds']):>8}  {call['category']:<20} {label}")

    print()
    print("  timeline (chronological)")
    print("    " + sparkline(calls))
    for call in calls:
        label = shorten(call["label"], COMMAND_WIDTH, enabled=not full)
        print(f"    {fmt(call['seconds']):>8}  {call['category']:<20} {label}")
    print()


def fmt_tokens(value):
    if value is None:
        return "-"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(int(value))


def print_session_summary(turns, full, thread_id=None):
    """Print an aggregate view of every turn in the session."""
    summaries = []
    for turn in turns:
        stats = summarize(turn)
        wall = stats.get("wall_seconds") or 0.0
        tool = stats.get("tool_seconds") or 0.0
        model = stats.get("model_seconds") or 0.0
        speed = stats.get("token_speed") or {}
        summaries.append(
            {
                "turn": turn,
                "stats": stats,
                "wall": wall,
                "tool": tool,
                "model": model,
                "tokens": speed.get("output_tokens") or 0,
                "model_measured": speed.get("seconds") or 0.0,
            }
        )

    total_wall = sum(item["wall"] for item in summaries)
    total_tool = sum(item["tool"] for item in summaries)
    total_model = sum(item["model"] for item in summaries)
    total_tokens = sum(item["tokens"] for item in summaries)
    total_model_time = sum(item["model_measured"] for item in summaries)
    total_calls = sum(item["stats"]["call_count"] for item in summaries)
    running = sum(1 for item in summaries if item["turn"].get("status") == "running")

    print(
        f"session: {len(summaries)} turns"
        + (f" ({running} running)" if running else "")
        + f"  |  wall {fmt(total_wall)}"
    )
    print(
        f"  tools {fmt(total_tool)} ({pct(total_tool, total_wall)})"
        f"  |  model {fmt(total_model)} ({pct(total_model, total_wall)})"
        f"  |  calls {total_calls}"
    )
    activity = subagent_activity(thread_id) if thread_id else None
    session = summarize_session(turns, subagent_activity_data=activity)
    session_parts = session.get("breakdown") or {}
    if session_parts:
        total = (
            session_parts["tools"]
            + session_parts["wait"]
            + session_parts["ttft"]
            + session_parts["think"]
            + session_parts["gen"]
            + session_parts["other"]
        )
        print(
            f"  breakdown: tools {fmt(session_parts['tools'])}"
            f"  |  wait {fmt(session_parts['wait'])}"
            f"  |  ttft {fmt(session_parts['ttft'])}"
            f"  |  think {fmt(session_parts['think'])}"
            f"  |  gen {fmt(session_parts['gen'])}"
            f"  |  other {fmt(session_parts['other'])}"
        )
        print(
            f"  check: {fmt(total)} of {fmt(session_parts['wall'])}"
            f"  {'OK' if abs(total - session_parts['wall']) < 0.5 else 'MISMATCH'}"
        )
        sub = session.get("wait_parts")
        if sub and (sub.get("think") or sub.get("gen") or sub.get("tools")):
            print(
                f"  subagents in wait: think {fmt(sub['think'])}"
                f"  |  gen {fmt(sub['gen'])}"
                f"  |  tools {fmt(sub['tools'])}"
                f"  |  idle {fmt(sub['idle'])}"
            )
    if total_model_time > 0:
        print(
            f"  output {fmt_tokens(total_tokens)} tokens"
            f"  |  avg {total_tokens / total_model_time:.0f} tok/s"
        )
    print()

    print(
        f"  {'#':>3}  {'turn':<10}{'status':<12}{'wall':>8}{'tools':>8}"
        f"{'model':>8}{'calls':>7}{'tok/s':>7}"
    )
    for index, item in enumerate(summaries, start=1):
        turn = item["turn"]
        speed = item["stats"].get("token_speed")
        value, _ = best_speed(speed)
        speed_text = f"{value:.0f}" if value else "-"
        print(
            f"  {index:>3}  {str(turn.get('turn_id', '?'))[:8]:<10}"
            f"{str(turn.get('status', '?')):<12}"
            f"{fmt(item['wall']):>8}{fmt(item['tool']):>8}"
            f"{fmt(item['model']):>8}{item['stats']['call_count']:>7}"
            f"{speed_text:>7}"
        )
    print()

    categories = {}
    commands = {}
    for item in summaries:
        for entry in item["stats"]["categories"]:
            bucket = categories.setdefault(
                entry["category"], {"count": 0, "total": 0.0}
            )
            bucket["count"] += entry["count"]
            bucket["total"] += entry["total"]
        for entry in item["stats"]["commands"]:
            bucket = commands.setdefault(
                entry["command"], {"count": 0, "total": 0.0}
            )
            bucket["count"] += entry["count"]
            bucket["total"] += entry["total"]

    if categories:
        print("  by category")
        for name, bucket in sorted(
            categories.items(), key=lambda kv: kv[1]["total"], reverse=True
        ):
            print(
                f"    {name:<24}{bucket['count']:>6} calls"
                f"{fmt(bucket['total']):>9}"
                f"  {pct(bucket['total'], total_wall):>5} wall"
            )
        print()

    if commands:
        print("  by command (shell)")
        for name, bucket in sorted(
            commands.items(), key=lambda kv: kv[1]["total"], reverse=True
        )[:15]:
            print(
                f"    {shorten(name, 30, enabled=not full):<30}{bucket['count']:>6} calls"
                f"{fmt(bucket['total']):>9}"
                f"  {pct(bucket['total'], total_tool):>5} tools"
            )
        print()


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="turn-timing-report",
        description="Show detailed per-turn tool timing from a Codex rollout log.",
    )
    parser.add_argument("--file", help="Explicit rollout .jsonl path")
    parser.add_argument("--thread", help="Thread id to look up")
    parser.add_argument("--turn", help="Turn id prefix to show a specific turn")
    parser.add_argument(
        "--turns",
        type=int,
        default=None,
        help="Show per-turn detail for the last N turns",
    )
    parser.add_argument(
        "--calls", type=int, default=10, help="How many slow calls per turn (default 10)"
    )
    parser.add_argument(
        "--full", action="store_true", help="Do not truncate long commands"
    )
    parser.add_argument(
        "--include-current",
        action="store_true",
        help="Include the turn created by running this report",
    )
    args = parser.parse_args(argv)

    path = resolve_rollout(args)
    if path is None or not os.path.exists(path):
        print("turn-timing: no rollout log found", file=sys.stderr)
        print(f"  CODEX_HOME: {codex_home()}", file=sys.stderr)
        return 1

    try:
        turns = parse_turns(path)
    except OSError as error:
        print(f"turn-timing: cannot read {path}: {error}", file=sys.stderr)
        return 1

    print(f"log: {path}")
    print()

    if args.turn is None and args.turns is None:
        visible = turns
        if not args.include_current and looks_like_report_turn(turns[-1]):
            visible = turns[:-1] or turns
        thread_id = read_session_meta(path).get("id")
        print_session_summary(visible, args.full, thread_id=thread_id)
        return 0

    selected = select_turns(turns, args)
    if not selected:
        print(f"turn-timing: no matching turn in {path}", file=sys.stderr)
        return 1

    for turn in selected:
        index = turns.index(turn) + 1
        print_turn(index, len(turns), turn, args.calls, args.full)
    return 0


if __name__ == "__main__":
    sys.exit(main())
