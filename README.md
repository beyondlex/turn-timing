# Codex Turn Timing

A statusline provider for the Codex CLI that shows how time was spent in the
current turn, updated in the footer without interrupting the running turn.

## What it shows

- The standard statusline items you selected in `/statusline` (run state, model,
  cwd, git branch, tokens, context, rate limits, and so on).
- A wall-time breakdown that always sums back to the total:
  `tools`, `wait`, `ttft`, `think`, `gen`, and `other`.
- Tool-call count and tool time (parallel calls are unioned, `wait_agent` and
  `write_stdin` polling count as `wait`).
- When subagents exist, `wait` is expanded into the children's `think`, `gen`,
  and `tools` plus true `idle`, using interval intersection so parallel
  children are never double counted.
- Model output speed: output tokens per second across full response windows,
  with tool execution removed. Tokens include reasoning and tool-call
  arguments, so the numerator and denominator cover the same responses.
- Per-category latency in the report: call count, total, p50, p90, max, plus a
  duration histogram.

A custom statusline provider replaces the default one rather than wrapping it,
so this provider renders the selected standard items itself on the first line.
Items not present in the snapshot (for example `git-branch` outside a repo) are
skipped.

## Install

```sh
codex plugin marketplace add beyondlex/turn-timing
codex plugin add turn-timing@codex-turn-timing
```

Then enable **Custom status line** in `/experimental`, open `/statusline`,
choose **Turn timing**, and restart the TUI.

## Scope

The statusline shows the current turn by default. To switch to whole-session
statistics, add this to `$CODEX_HOME/config.toml`:

```toml
[turn_timing]
scope = "session"   # "turn" (default) or "session"
```

Profiles can override it in `<profile>.config.toml` with the same table. The
`TURN_TIMING_SCOPE` environment variable also works and takes precedence.

## How it works

The provider is a stdio MCP server (`statusline.py`). Codex polls it roughly
once per second and passes the current `thread.id` in the resource read
metadata. The provider finds the matching `rollout-*.jsonl` under
`$CODEX_HOME/sessions`, attributes completed `CommandExecution` and
`McpToolCall` items to the latest turn by `turn_id`, and renders the summary.

Because tool items are only written on completion, a call still in flight is
not counted until it finishes.

## Data source and compatibility

Timings come from local rollout logs. The parser reads:

- `task_started` / `task_complete` / `turn_aborted` for turn boundaries.
- `item_completed` with `duration` on `CommandExecution` and `McpToolCall`.

These are internal record shapes observed on Codex CLI `0.174.0`. Unknown or
missing fields are skipped rather than guessed, so a format change degrades to
an empty or partial view instead of a wrong number.

## Test

```sh
python3 -m unittest discover -s plugins/turn-timing/tests
```

## Detailed report after a turn

The statusline stays compact. For a full breakdown, run the report from inside
the TUI with a local shell call (no model turn, nothing interrupted):

```
!turn-timing-report
```

It defaults to the current thread via `CODEX_THREAD_ID` and shows wall time,
first-token latency, tool share, per-category p50/p90/max, a duration
histogram, shell commands grouped by program (`cargo test`, `git push`, `rg`),
the slowest calls, and a chronological timeline.

Options:

- `--turns N` show the last N turns
- `--turn <id-prefix>` show one specific turn
- `--thread <id>` or `--file <path>` pick another log
- `--calls N` how many slow calls per turn
- `--full` do not truncate long commands

If `turn-timing-report` is not on `PATH`, run the bundled launcher:
`!plugins/turn-timing/bin/turn-timing-report`.
