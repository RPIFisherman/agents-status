# Agent Status Dashboard
<img width="1887" height="924" alt="image" src="https://github.com/user-attachments/assets/43d8f303-2a91-4b55-9939-1415c354085a" />

A local web dashboard that monitors AI coding agents running in tmux — Claude Code, Codex, Gemini CLI, OpenCode, and OpenClaw.

![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue) ![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-green) ![Zero Build](https://img.shields.io/badge/frontend-zero%20build-orange)

## What it does

- Detects AI agents across all tmux sessions/windows/panes
- Shows real-time status: **WAIT** (needs input), **WORK** (thinking), **DONE** (finished), **ERR** (failed)
- Displays what each agent is working on (from Claude session logs, OpenClaw SQLite DB, or git context)
- Trend chart showing status history over 1h / 5h / 24h
- Activity log of state transitions

## Quick start

```bash
cd ~/projects/agents-status
python3 server.py
# → http://localhost:7890
```

Or run persistently in tmux:

```bash
tmux new-window -n dashboard -c ~/projects/agents-status "exec python3 server.py"
```

## How status detection works

Three signal sources, in priority order:

1. **Hook-driven status files** (highest priority) — Claude Code hooks write `WAIT`/`WORK`/`DONE` to `/run/user/$UID/tmux-agent-status/<pane_id>` on lifecycle events. Instant, accurate, no guessing.

2. **Process tree walking** — For agents running under wrapper processes (Codex and Gemini run as `node`), the server walks the process tree to identify the actual agent from child process names and command-line args.

3. **Regex pattern matching** (fallback) — Captures the bottom 18 lines of a pane and matches against `wait_patterns`/`done_patterns`/`err_patterns` from agent config files. Same logic as the tmux status bar reader.

## Agent-specific data sources

| Agent | Task summary source | Detection method |
|-------|-------------------|-----------------|
| Claude Code | `~/.claude/projects/<path>/<session>.jsonl` (last user prompt) | Process name or hook file |
| OpenClaw | `~/.openclaw/tasks/runs.sqlite` (latest task label + progress) | Process name |
| Codex | Git repo + branch from pane working directory | Process tree (node → codex child) |
| Gemini | Git repo + branch from pane working directory | Process tree (node → gemini in args) |
| OpenCode | Git repo + branch from pane working directory | Process name |

## Setting up Claude Code hooks

The hooks make Claude Code report its state directly instead of relying on screen scraping:

```bash
# 1. Install the hook script
cp hooks/tmux-agent-state.sh ~/.claude/hooks/
chmod +x ~/.claude/hooks/tmux-agent-state.sh

# 2. Merge hooks into Claude Code settings
jq -s '.[0] * .[1]' ~/.claude/settings.json configs/settings.fragment.json \
  > ~/.claude/settings.json.new && mv ~/.claude/settings.json.new ~/.claude/settings.json

# 3. Restart Claude Code sessions to pick up new hooks
```

## API endpoints

| Endpoint | Description |
|----------|-------------|
| `GET /` | Dashboard HTML |
| `GET /api/status` | Current status of all agent panes (JSON) |
| `GET /api/history?period=1h\|5h\|24h` | Time-series snapshots for trend chart |
| `GET /api/activity` | Recent state transition log |

## Agent configs

Agent detection is configured via `~/.config/tmux-agent-status/agents/*.conf`. Each file defines:

- `process_names` — process names to match against `pane_current_command` or descendants
- `identity_hints` — keywords to search in pane title/label
- `wait_patterns` / `done_patterns` / `err_patterns` — regex patterns for screen-based detection
- `binary_status=true` — skip regex, just check if process is running (used for OpenClaw)

## Dependencies

- Python 3.10+ with `fastapi` and `uvicorn` (`pip install fastapi uvicorn`)
- tmux (for pane queries)
- Chart.js (loaded from CDN, no npm needed)

## Related

- `~/projects/.tmux/` — tmux status bar integration (`.tmux-agent-status.sh`) and popup dashboard (`.tmux-agent-popup.sh`)
