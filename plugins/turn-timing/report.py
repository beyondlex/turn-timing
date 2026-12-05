"""Print a detailed per-turn timing report for a Codex rollout log."""

import argparse
import os
import sys

from rollout import (
    codex_home,
    find_rollout,
    latest_rollout,
    parse_turns,
    summarize,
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
    count = max(1, args.turns)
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

    reasoning = turn.get("reasoning_seconds") or 0.0
    answer = turn.get("answer_seconds") or 0.0
    model = stats.get("model_seconds") or 0.0
    if reasoning or answer:
        print(
            f"  reasoning ~{fmt(reasoning)}  |  answer ~{fmt(answer)}"
            "  (estimated from log timestamps)"
        )
    speed = stats.get("token_speed")
    if speed:
        print(
            f"  token speed ~{speed['tokens_per_second']:.0f} tok/s"
            f"  ({int(speed['output_tokens'])} output tokens"
            f" over {fmt(speed['seconds'])} model time)"
        )

    if elapsed:
        accounted = model + stats["tool_seconds"]
        print(
            f"  time share of {fmt(elapsed)} wall:"
            f"  tools {pct(stats['tool_seconds'], elapsed)}"
            f"  |  model {pct(model, elapsed)}"
            f"  |  other {pct(max(0.0, elapsed - accounted), elapsed)}"
        )
        print(f"  accounted: ~{fmt(accounted)} of {fmt(elapsed)} wall")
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


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="turn-timing-report",
        description="Show detailed per-turn tool timing from a Codex rollout log.",
    )
    parser.add_argument("--file", help="Explicit rollout .jsonl path")
    parser.add_argument("--thread", help="Thread id to look up")
    parser.add_argument("--turn", help="Turn id prefix to show a specific turn")
    parser.add_argument(
        "--turns", type=int, default=1, help="How many recent turns to show (default 1)"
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

    selected = select_turns(turns, args)
    if not selected:
        print(f"turn-timing: no matching turn in {path}", file=sys.stderr)
        return 1

    print(f"log: {path}")
    print()
    for offset, turn in enumerate(selected):
        index = turns.index(turn) + 1
        print_turn(index, len(turns), turn, args.calls, args.full)
    return 0


if __name__ == "__main__":
    sys.exit(main())
