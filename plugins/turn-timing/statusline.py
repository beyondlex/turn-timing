"""A Codex statusline provider showing per-turn tool-call timing."""

import json
import os
import subprocess
import sys
import time

from rollout import (
    _consume,
    best_speed,
    find_rollout,
    own_turns,
    parse_turns,
    read_session_meta,
    subagent_activity,
    subagent_tokens,
    summarize,
    summarize_session,
    token_speed,
    turn_wall_seconds,
)
from settings import scope as timing_scope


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

# Cache parsed rollout prefixes so each poll only reads newly appended bytes.
_CACHE = {}
_SUB_CACHE = {}


def cached_activity(thread_id):
    """Return subagent activity, reusing the last scan for a couple of seconds."""
    if not thread_id:
        return None
    now = time.time()
    cached = _SUB_CACHE.get(thread_id)
    if cached and now - cached[0] < 2.0:
        return cached[1]
    value = subagent_activity(thread_id)
    _SUB_CACHE[thread_id] = (now, value)
    return value


def load_turns(path):
    """Return turns for a rollout path, reusing a parsed prefix when possible."""
    try:
        stat = os.stat(path)
    except OSError:
        return parse_turns(path)
    size = stat.st_size
    mtime = stat.st_mtime
    cached = _CACHE.get(path)
    if (
        cached
        and cached.get("ino") == stat.st_ino
        and cached["size"] <= size
    ):
        if cached["size"] == size:
            return cached["turns"]
        with open(path, "rb") as handle:
            handle.seek(cached["size"])
            chunk = handle.read(size - cached["size"])
        text = chunk.decode("utf-8", "replace")
        if not text.endswith("\n"):
            # Keep the incomplete trailing line for the next poll.
            cut = text.rfind("\n")
            if cut == -1:
                return cached["turns"]
            text = text[: cut + 1]
        turns = _consume(text.splitlines(), cached["turns"], {})
        consumed = cached["size"] + len(text.encode("utf-8"))
    else:
        turns = parse_turns(path)
        consumed = size
    _CACHE[path] = {
        "size": consumed,
        "mtime": mtime,
        "ino": stat.st_ino,
        "turns": turns,
    }
    return turns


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


def dot():
    return text("·", color="status-metadata")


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


def standard_chips(state):
    """Return the selected standard items as a flat list of nodes."""
    config = state.get("config") or {}
    items = config.get("statusline_items") or DEFAULT_ITEMS
    children = []
    for item_id in items:
        node = render_standard_item(item_id, state)
        if node is not None:
            children.append(node)
    return children


def turn_elapsed(turn):
    """Return wall-clock seconds for a turn, from the log when available."""
    return turn_wall_seconds(turn)


def notice(state, message):
    """Render the standard items and a timing notice in one wrapping row."""
    chips = standard_chips(state)
    if chips:
        chips.append(dot())
    chips.append(text("timing:", color="status-metadata"))
    chips.append(text(message, color="status-metadata", italic=True))
    return row(chips, gap=1)


def render_turn(state, turn):
    stats = summarize(turn)
    elapsed = turn_elapsed(turn)
    if (
        turn.get("status") == "running"
        and isinstance(turn.get("started_ts"), (int, float))
        and isinstance(turn.get("last_ts"), (int, float))
        and time.time() - turn["last_ts"] < 120
    ):
        # A running turn keeps ticking even when no new log line arrives.
        elapsed = max(0.0, time.time() - turn["started_ts"])
        if stats.get("wall_seconds") is not None:
            stats["wall_seconds"] = elapsed
            stats["model_seconds"] = max(
                0.0, elapsed - (stats.get("tool_seconds") or 0.0)
            )

    chips = standard_chips(state)
    if chips:
        chips.append(dot())

    if elapsed is not None:
        chips.append(text(fmt(elapsed), color="status-state", weight="bold"))
    chips.append(
        text(
            f"tools {fmt(stats['tool_seconds'])} {stats['call_count']}×",
            color="status-usage",
        )
    )
    reasoning = turn.get("reasoning_seconds") or 0.0
    answer = turn.get("answer_seconds") or 0.0
    if reasoning >= 0.1 or answer >= 0.1:
        chips.append(dot())
        chips.append(text(f"think {fmt(reasoning)}", color="status-mode"))
        chips.append(text(f"gen {fmt(answer)}", color="status-mode"))
    parts = stats.get("breakdown") or {}
    if parts.get("wait", 0) >= 0.1:
        chips.append(dot())
        chips.append(text(f"wait {fmt(parts['wait'])}", color="status-metadata"))
        sub = stats.get("wait_parts")
        if sub and (sub.get("think") or sub.get("gen") or sub.get("tools")):
            chips.append(
                text(
                    f"(sub think {fmt(sub['think'])} gen {fmt(sub['gen'])}"
                    f" tools {fmt(sub['tools'])})",
                    color="status-metadata",
                )
            )
    if parts.get("ttft", 0) >= 0.1:
        chips.append(text(f"ttft {fmt(parts['ttft'])}", color="status-metadata"))
    if parts.get("other", 0) >= 0.1:
        chips.append(text(f"other {fmt(parts['other'])}", color="status-metadata"))
    speed = stats.get("token_speed")
    value, _ = best_speed(speed)
    if value:
        chips.append(dot())
        chips.append(
            text(f"{value:.0f} tok/s", color="status-usage")
        )

    for entry in stats["categories"][:MAX_CATEGORIES]:
        chips.append(dot())
        chips.append(text(entry["category"], color="status-metadata"))
        chips.append(
            text(
                f"{fmt(entry['total'])} {entry['count']}×",
                color="status-usage",
            )
        )

    return row(chips, gap=1)


def render(state):
    thread = state.get("thread") or {}
    thread_id = thread.get("id")
    if not thread_id:
        return notice(state, "no thread id")

    path = find_rollout(thread_id)
    if path is None:
        return notice(state, "no rollout log for this thread")

    try:
        turns = load_turns(path)
    except OSError as error:
        return notice(state, f"cannot read log ({error.errno})")

    turns = own_turns(turns, path)
    if not turns:
        return notice(state, "no turns recorded yet")

    profile = (state.get("config") or {}).get("profile")
    if timing_scope(profile) == "session":
        tree = render_session(state, turns)
    else:
        tree = render_turn(state, turns[-1])
    return with_parent_marker(tree, path)


def with_parent_marker(tree, path):
    """Append the parent session duration when rendering a subagent thread."""
    parent = parent_duration(path)
    if parent is None or not isinstance(tree, dict):
        return tree
    tree.setdefault("children", []).append(dot())
    tree.setdefault("children", []).append(
        text(f"child of {fmt(parent)}", color="status-metadata")
    )
    return tree


def parent_duration(path):
    """Return the wall time of the parent session for a subagent thread."""
    meta = read_session_meta(path)
    parent_id = meta.get("parent_thread_id")
    if not parent_id:
        return None
    parent_path = find_rollout(parent_id)
    if parent_path is None:
        return None
    try:
        parent_turns = load_turns(parent_path)
    except OSError:
        return None
    if not parent_turns:
        return None
    stats = summarize_session(parent_turns, now=time.time())
    return stats.get("wall_seconds")


def render_session(state, turns):
    """Render whole-session statistics in the footer."""
    thread_id = (state.get("thread") or {}).get("id")
    activity = cached_activity(thread_id)
    stats = summarize_session(turns, now=time.time(), subagent_activity_data=activity)
    sub_count, sub_tokens = subagent_tokens(thread_id) if thread_id else (0, 0)
    if sub_count and sub_tokens:
        base = stats.get("token_speed")
        sub_info = cached_activity(thread_id) or {}
        sub_seconds = _union_span(sub_info.get("intervals") or [])
        if base and sub_seconds > 0:
            tokens = base["output_tokens"] + sub_tokens
            seconds = base["seconds"] + sub_seconds
            stats["token_speed"] = {
                "tokens_per_second": tokens / seconds,
                "output_tokens": tokens,
                "seconds": seconds,
            }

    chips = standard_chips(state)
    if chips:
        chips.append(dot())

    elapsed = stats.get("wall_seconds")
    if elapsed is not None:
        chips.append(text(fmt(elapsed), color="status-state", weight="bold"))
    chips.append(
        text(
            f"tools {fmt(stats['tool_seconds'])} {stats['call_count']}×",
            color="status-usage",
        )
    )
    reasoning = stats.get("reasoning_seconds") or 0.0
    answer = stats.get("answer_seconds") or 0.0
    if reasoning >= 0.1 or answer >= 0.1:
        chips.append(dot())
        chips.append(text(f"think {fmt(reasoning)}", color="status-mode"))
        chips.append(text(f"gen {fmt(answer)}", color="status-mode"))
    parts = stats.get("breakdown") or {}
    if parts.get("wait", 0) >= 0.1:
        chips.append(dot())
        chips.append(text(f"wait {fmt(parts['wait'])}", color="status-metadata"))
        sub = stats.get("wait_parts")
        if sub and (sub.get("think") or sub.get("gen") or sub.get("tools")):
            chips.append(
                text(
                    f"(sub think {fmt(sub['think'])} gen {fmt(sub['gen'])}"
                    f" tools {fmt(sub['tools'])})",
                    color="status-metadata",
                )
            )
    if parts.get("ttft", 0) >= 0.1:
        chips.append(text(f"ttft {fmt(parts['ttft'])}", color="status-metadata"))
    if parts.get("other", 0) >= 0.1:
        chips.append(text(f"other {fmt(parts['other'])}", color="status-metadata"))
    speed = stats.get("token_speed")
    value, _ = best_speed(speed)
    if value:
        chips.append(dot())
        chips.append(text(f"{value:.0f} tok/s", color="status-usage"))

    for entry in stats["categories"][:MAX_CATEGORIES]:
        chips.append(dot())
        chips.append(text(entry["category"], color="status-metadata"))
        chips.append(
            text(f"{fmt(entry['total'])} {entry['count']}×", color="status-usage")
        )

    return row(chips, gap=1)


def _union_span(intervals):
    """Total time covered by intervals, counting overlaps once."""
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
    return total + end - start

    chips = standard_chips(state)
    if chips:
        chips.append(dot())

    elapsed = stats.get("wall_seconds")
    if elapsed is not None:
        chips.append(text(fmt(elapsed), color="status-state", weight="bold"))
    chips.append(
        text(
            f"tools {fmt(stats['tool_seconds'])} {stats['call_count']}×",
            color="status-usage",
        )
    )
    reasoning = stats.get("reasoning_seconds") or 0.0
    answer = stats.get("answer_seconds") or 0.0
    if reasoning >= 0.1 or answer >= 0.1:
        chips.append(dot())
        chips.append(text(f"think {fmt(reasoning)}", color="status-mode"))
        chips.append(text(f"gen {fmt(answer)}", color="status-mode"))
    parts = stats.get("breakdown") or {}
    if parts.get("wait", 0) >= 0.1:
        chips.append(dot())
        chips.append(text(f"wait {fmt(parts['wait'])}", color="status-metadata"))
        sub = stats.get("wait_parts")
        if sub and (sub.get("think") or sub.get("gen") or sub.get("tools")):
            chips.append(
                text(
                    f"(sub think {fmt(sub['think'])} gen {fmt(sub['gen'])}"
                    f" tools {fmt(sub['tools'])})",
                    color="status-metadata",
                )
            )
    if parts.get("ttft", 0) >= 0.1:
        chips.append(text(f"ttft {fmt(parts['ttft'])}", color="status-metadata"))
    if parts.get("other", 0) >= 0.1:
        chips.append(text(f"other {fmt(parts['other'])}", color="status-metadata"))
    speed = stats.get("token_speed")
    value, _ = best_speed(speed)
    if value:
        chips.append(dot())
        chips.append(text(f"{value:.0f} tok/s", color="status-usage"))
        if sub_count:
            chips.append(
                text(f"(+{sub_count} subagents)", color="status-metadata")
            )

    for entry in stats["categories"][:MAX_CATEGORIES]:
        chips.append(dot())
        chips.append(text(entry["category"], color="status-metadata"))
        chips.append(
            text(f"{fmt(entry['total'])} {entry['count']}×", color="status-usage")
        )

    return row(chips, gap=1)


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
