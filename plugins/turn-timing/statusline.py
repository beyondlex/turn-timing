"""A Codex statusline provider showing per-turn tool-call timing."""

import json
import os
import subprocess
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
DEFAULT_ITEMS = [
    "run-state",
    "model",
    "current-dir",
    "git-branch",
    "used-tokens",
    "context-used",
]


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


def tokens(value):
    """Format a token count compactly (12.3k, 1.2M)."""
    if value is None:
        return None
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(int(value))


def abbreviation(path):
    """Abbreviate a path like /Users/me/code/x to ~/code/x."""
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


_BRANCH_CACHE = {}
_BRANCH_TTL = 5.0


def git_branch(cwd):
    """Return the current git branch for a directory, cached for a few seconds."""
    if not cwd:
        return None
    cached = _BRANCH_CACHE.get(cwd)
    now = time.time()
    if cached and now - cached[0] < _BRANCH_TTL:
        return cached[1]
    try:
        result = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=0.5,
        )
    except (OSError, subprocess.SubprocessError):
        name = None
    else:
        name = result.stdout.strip() if result.returncode == 0 else None
        if name == "HEAD":
            name = None
    _BRANCH_CACHE[cwd] = (now, name)
    return name


def rate_limit(state, primary):
    """Return (label, used_percent) for a rate-limit window."""
    account = state.get("account") or {}
    for snapshot in account.get("rate_limits") or []:
        window = snapshot.get("primary_limit" if primary else "secondary_limit")
        if not window:
            continue
        minutes = window.get("window_minutes")
        if minutes is None:
            label = "5h" if primary else "week"
        elif minutes >= 10080:
            label = "week"
        elif minutes >= 60:
            label = f"{round(minutes / 60)}h"
        else:
            label = f"{minutes}m"
        return label, window.get("used_percent")
    return None


def render_standard_item(item_id, state):
    """Render one standard statusline item from the thread snapshot."""
    thread = state.get("thread") or {}
    usage = thread.get("usage") or {}
    context = usage.get("context") or {}

    if item_id in ("run-state", "agent-state"):
        label = (thread.get("agent") or {}).get("state")
        return text(label, color="status-state") if label else None

    if item_id in ("model", "model-with-reasoning"):
        model = thread.get("model") or {}
        name = model.get("display_name")
        if not name:
            return None
        if item_id == "model-with-reasoning" and model.get("reasoning_level"):
            name = f"{name} {model['reasoning_level']}"
        return text(name, color="status-model")

    if item_id == "reasoning":
        level = (thread.get("model") or {}).get("reasoning_level")
        return text(level, color="status-metadata") if level else None

    if item_id in ("current-dir", "project-name"):
        cwd = (thread.get("workspace") or {}).get("cwd")
        if not cwd:
            return None
        label = cwd if item_id == "current-dir" else os.path.basename(cwd.rstrip(os.sep))
        return text(label, color="status-path")

    if item_id == "git-branch":
        cwd = (thread.get("workspace") or {}).get("cwd")
        branch = git_branch(cwd)
        return text(branch, color="status-branch") if branch else None

    if item_id in ("five-hour-limit", "weekly-limit"):
        result = rate_limit(state, primary=item_id == "five-hour-limit")
        if not result:
            return None
        label, pct = result
        return text(f"{label} {pct:.0f}%", color="status-limit") if pct is not None else None

    if item_id == "approval-mode":
        approval = thread.get("approval") or {}
        policy = approval.get("policy")
        return text(policy, color="status-mode") if policy else None

    if item_id == "permissions":
        permissions = thread.get("permissions") or {}
        name = permissions.get("display_name")
        return text(name, color="status-mode") if name else None

    if item_id == "thread-id":
        thread_id = thread.get("id")
        return text(thread_id[:8], color="status-thread") if thread_id else None

    if item_id in ("thread-name", "thread-title"):
        name = thread.get("name")
        return text(name, color="status-thread") if name else None

    if item_id == "workspace-headline":
        headline = (state.get("account") or {}).get("workspace", {}).get("headline")
        return text(headline, color="status-metadata") if headline else None

    if item_id == "hostname":
        try:
            host = os.uname().nodename
        except AttributeError:
            host = os.environ.get("COMPUTERNAME")
        return text(host, color="status-metadata") if host else None

    if item_id == "context-used":
        pct = context.get("used_percentage")
        return text(f"ctx {pct:.0f}%", color="status-usage") if pct is not None else None

    if item_id == "context-remaining":
        pct = context.get("used_percentage")
        return text(f"ctx {100 - pct:.0f}%", color="status-usage") if pct is not None else None

    if item_id == "context-window-size":
        size = tokens(context.get("context_window_size"))
        return text(f"ctx {size}", color="status-metadata") if size else None

    if item_id == "used-tokens":
        used = tokens(context.get("used_tokens"))
        return text(f"{used} tok", color="status-usage") if used else None

    if item_id in ("total-input-tokens", "total-output-tokens"):
        total = usage.get("total") or {}
        key = "total_input_tokens" if item_id == "total-input-tokens" else "output_tokens"
        value = tokens(total.get(key))
        arrow = "in" if item_id == "total-input-tokens" else "out"
        return text(f"{value} {arrow}", color="status-metadata") if value else None

    if item_id == "thread-credits":
        credits = (usage.get("cost") or {}).get("total_credits")
        return text(f"{credits} cr", color="status-metadata") if credits is not None else None

    if item_id == "estimated-thread-cost":
        cost = (usage.get("cost") or {}).get("total_cost_usd")
        return text(f"${cost:.2f}", color="status-metadata") if cost is not None else None

    if item_id == "profile":
        profile = (state.get("config") or {}).get("profile")
        return text(f"profile {profile}", color="status-metadata") if profile else None

    if item_id == "provider":
        provider = (thread.get("model") or {}).get("provider")
        return text(f"provider {provider}", color="status-metadata") if provider else None

    if item_id == "codex-version":
        version = (state.get("app") or {}).get("cli_version")
        return text(version, color="status-metadata") if version else None

    return None


def render_standard_line(state):
    """Render the standard items the user selected in /statusline."""
    config = state.get("config") or {}
    items = config.get("statusline_items") or DEFAULT_ITEMS
    children = []
    for item_id in items:
        node = render_standard_item(item_id, state)
        if node is not None:
            children.append(node)
    return row(children, gap=2) if children else None


def turn_elapsed(turn):
    """Return wall-clock seconds for a turn, from the log when available."""
    duration_ms = turn.get("duration_ms")
    if isinstance(duration_ms, (int, float)) and duration_ms > 0:
        return duration_ms / 1000.0
    started = turn.get("started_at")
    if isinstance(started, (int, float)):
        return max(0.0, time.time() - started)
    return None


def notice(state, message):
    """Render the standard line (if any) followed by a timing notice."""
    lines = []
    standard = render_standard_line(state)
    if standard is not None:
        lines.append(standard)
    lines.append(
        row(
            [
                text("timing: ", color="status-metadata"),
                text(message, color="status-metadata", italic=True),
            ]
        )
    )
    return col(lines, gap=0)


def render_turn(state, turn):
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
        text(state_label, color=state_color, weight="bold"),
        text("turn", color="status-metadata"),
    ]
    if elapsed is not None:
        prefix = "" if status == "running" else ""
        header.append(text(f"{prefix}{fmt(elapsed)}", color="status-metadata"))
    header.append(text(f"{stats['call_count']} calls", color="status-metadata"))
    header.append(text(f"tools {fmt(stats['tool_seconds'])}", color="status-usage"))

    lines = []
    standard = render_standard_line(state)
    if standard is not None:
        lines.append(standard)
    lines.append(row(header))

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
        return notice(state, "no thread id")

    path = find_rollout(thread_id)
    if path is None:
        return notice(state, "no rollout log for this thread")

    try:
        turns = parse_turns(path)
    except OSError as error:
        return notice(state, f"cannot read log ({error.errno})")

    if not turns:
        return notice(state, "no turns recorded yet")

    return render_turn(state, turns[-1])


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
