"""A Codex statusline provider showing per-turn tool-call timing."""

import json
import os
import sys
import time

from rollout import find_rollout, parse_turns, summarize


URI = "ui://turn-timing/footer"
TOOL = {
    "name": "turn-timing",
    "title": "Turn timing",
    "description": "Show per-turn tool-call timing in the Codex footer.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {
        "openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": URI}]}
    },
}

HISTOGRAM_LABELS = ["<0.5s", "0.5-2s", "2-10s", ">10s"]
MAX_CATEGORIES = 4
MAX_LABEL = 44


def text(value, color=None, weight=None, italic=None):
    props = {}
    if color:
        props["color"] = color
    if weight:
        props["weight"] = weight
    if italic:
        props["italic"] = True
    node = {"type": "text"}
    if props:
        node["props"] = props
    node["children"] = [value]
    return node


def row(children, gap=1):
    return {"type": "row", "props": {"gap": gap, "wrap": "wrap"}, "children": children}


def col(children, gap=0):
    return {"type": "col", "props": {"gap": gap}, "children": children}


def fmt(seconds):
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = int(seconds // 60)
    return f"{minutes}m{int(seconds % 60):02d}s"


def shorten(label, limit=MAX_LABEL):
    flat = " ".join(str(label).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def turn_elapsed(turn):
    """Return wall-clock seconds for a turn, from the log when available."""
    duration_ms = turn.get("duration_ms")
    if isinstance(duration_ms, (int, float)) and duration_ms > 0:
        return duration_ms / 1000.0
    started = turn.get("started_at")
    if isinstance(started, (int, float)):
        return max(0.0, time.time() - started)
    return None


def notice(message):
    return row([text("timing: ", color="status-metadata"), text(message, color="status-metadata", italic=True)])


def render_turn(turn):
    stats = summarize(turn)
    elapsed = turn_elapsed(turn)
    status = turn.get("status")

    state_label = {
        "running": "running",
        "complete": "done",
        "interrupted": "interrupted",
    }.get(status, status or "unknown")
    state_color = {
        "running": "status-progress",
        "complete": "status-state",
        "interrupted": "warning",
    }.get(status, "status-metadata")

    header = [
        text("turn ", color="status-metadata"),
        text(state_label, color=state_color, weight="bold"),
    ]
    if elapsed is not None:
        prefix = "" if status == "running" else ""
        header.append(text(f"{prefix}{fmt(elapsed)}", color="status-metadata"))
    header.append(text(f"{stats['call_count']} calls", color="status-metadata"))
    header.append(text(f"tools {fmt(stats['tool_seconds'])}", color="status-usage"))

    lines = [row(header)]

    for entry in stats["categories"][:MAX_CATEGORIES]:
        lines.append(
            row(
                [
                    text(f"{entry['category']:<16}", color="status-metadata"),
                    text(f"{entry['count']:>3} calls"),
                    text(f"{fmt(entry['total']):>7}", color="status-usage"),
                    text(f"p50 {fmt(entry['p50'])}", color="status-metadata"),
                    text(f"p90 {fmt(entry['p90'])}", color="status-metadata"),
                    text(f"max {fmt(entry['max'])}", color="status-metadata"),
                ]
            )
        )

    if stats["slowest"]:
        lines.append(text("slowest", color="status-metadata", italic=True))
        for call in stats["slowest"]:
            lines.append(
                row(
                    [
                        text(f"{fmt(call['seconds']):>7}", color="status-usage"),
                        text(shorten(call["label"])),
                    ]
                )
            )

    if stats["call_count"]:
        peak = max(stats["histogram"]) or 1
        lines.append(text("histogram", color="status-metadata", italic=True))
        for label, count in zip(HISTOGRAM_LABELS, stats["histogram"]):
            bar = "█" * max(1, round(count / peak * 12)) if count else ""
            lines.append(
                row(
                    [
                        text(f"{label:<8}", color="status-metadata"),
                        text(f"{count:>3} "),
                        text(bar, color="status-progress"),
                    ]
                )
            )

    return col(lines, gap=0)


def render(state):
    thread = state.get("thread") or {}
    thread_id = thread.get("id")
    if not thread_id:
        return notice("no thread id")

    path = find_rollout(thread_id)
    if path is None:
        return notice("no rollout log for this thread")

    try:
        turns = parse_turns(path)
    except OSError as error:
        return notice(f"cannot read log ({error.errno})")

    if not turns:
        return notice("no turns recorded yet")

    return render_turn(turns[-1])


def respond(method, params):
    if method == "initialize":
        return {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "turn-timing", "version": "0.1.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call":
        if params.get("name") != TOOL["name"]:
            raise ValueError("Unknown tool name")
        return {
            "content": [
                {"type": "text", "text": f"The statusline resource is {URI}."}
            ]
        }
    if method == "resources/list":
        return {
            "resources": [
                {"name": "footer", "uri": URI, "mimeType": "application/json"}
            ]
        }
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        if params.get("uri") != URI:
            raise ValueError("Unknown resource URI")
        state = params.get("_meta", {}).get("com.openai/codex-statusline-state", {})
        return {
            "contents": [
                {
                    "uri": URI,
                    "mimeType": "application/json",
                    "text": json.dumps(render(state), ensure_ascii=False),
                }
            ]
        }
    raise KeyError(method)


def main():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    for line in sys.stdin.buffer:
        reply = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(
                request.get("method"), str
            ):
                reply["error"] = {"code": -32600, "message": "Invalid request"}
            elif "id" not in request:
                continue
            else:
                reply["id"] = request["id"]
                reply["result"] = respond(request["method"], request.get("params", {}))
        except json.JSONDecodeError:
            reply["error"] = {"code": -32700, "message": "Parse error"}
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        except (TypeError, ValueError, AttributeError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
