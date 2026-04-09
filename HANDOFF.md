# Handoff — Agent Status Dashboard

**Date**: 2026-04-09
**Session**: Built from scratch in one session, starting from a question about better ways to detect AI agent states in tmux.

## What was built

A web dashboard + hook system for monitoring AI agents in tmux, replacing screen-scraping with event-driven status detection.

### Deliverables

1. **`server.py`** — FastAPI server with 3 API endpoints, process tree walking, Claude JSONL reader, OpenClaw SQLite reader, regex fallback, staleness detection
2. **`index.html`** — Dark-themed dashboard with Chart.js trends, rich stat cards, agent detail grid, activity log
3. **`hooks/tmux-agent-state.sh`** — Claude Code hook that writes semantic state to status files
4. **`configs/`** — Agent detection configs for 5 agents + Claude settings fragment
5. **Bug fixes** to `~/.tmux-agent-status.sh` — staleness detection for stale hook files
6. **Bug fixes** to `~/.tmux-agent-popup.sh` — eliminated flicker and unwanted key-triggered refreshes

## Problems encountered and lessons for next time

### 1. Stale status files (cost: ~30 min debugging)

**Problem**: Hook writes status file when Claude changes state, but nothing cleans it up when Claude exits. The file lingers with old data, causing phantom agents.

**Root cause**: Claude Code has no "session exit" hook. `Stop` fires at end of each response, not on exit.

**Fix applied**: Reader-side staleness check — if pane is running a shell AND file is >60s old, delete it.

**Avoid next time**: Any write-without-cleanup pattern needs a TTL or reader-side invalidation. Don't assume writers will clean up after themselves.

### 2. Node-wrapped agents invisible (cost: ~20 min)

**Problem**: Codex and Gemini run as `node /path/to/codex` — tmux reports `pane_current_command=node`, not `codex`. Agent detection matched on process name only and missed them.

**Root cause**: Config has `process_names=codex` but the foreground process is `node`. Only child processes contain `codex`/`gemini`.

**Fix applied**: Process tree walker that BFS-traverses children, checking both `comm` names AND command-line argument basenames. Catches Codex (spawns native binary) and Gemini (appears in args path).

**Avoid next time**: Any agent that runs through a language runtime (node, python, java) will have this problem. Always include process tree walking, not just foreground command matching.

### 3. No regex fallback in dashboard (cost: ~15 min)

**Problem**: Panes without hook files (sessions started before hooks were installed) showed WORK when they were actually WAIT/DONE. The `infer_status()` function was too simplistic — just shell=IDLE, else=WORK.

**Root cause**: The tmux reader `.tmux-agent-status.sh` has full regex fallback via `status_for()`. The dashboard server didn't port this logic.

**Fix applied**: Added `_capture_pane()` + regex pattern matching using the same `wait_patterns`/`done_patterns`/`err_patterns` from agent configs.

**Avoid next time**: When building a second consumer of the same data, ensure feature parity with the first consumer's fallback paths.

### 4. Background server dying in Claude sandbox (cost: ~10 min)

**Problem**: `python3 server.py &` in Bash tool kept getting killed with exit code 144 (sandbox timeout).

**Root cause**: Claude Code's Bash tool sandbox terminates background processes when the command finishes.

**Fix applied**: Start the server in a dedicated tmux window (`tmux new-window ... "exec python3 server.py"`).

**Avoid next time**: For persistent servers, always use tmux or systemd, not shell backgrounding from Claude.

### 5. Garbled tmux send-keys (cost: ~5 min)

**Problem**: `tmux send-keys` to a pane that had an active Claude session injected escape sequences into the command.

**Fix applied**: Used `tmux new-window` with `-c` for cwd instead of sending keys to existing panes.

**Avoid next time**: Never `send-keys` to a pane running a TUI application. Create a new window/pane instead.

## Architecture decisions and rationale

| Decision | Rationale |
|----------|-----------|
| FastAPI over stdlib `http.server` | Proper routing, async background tasks, easy to add WebSocket later. Already installed. |
| Vanilla HTML + Chart.js CDN over React/Vue | No build step, no npm, single file. Dashboard is simple enough. |
| In-memory history buffer over SQLite | Dashboard is ephemeral — no need to persist trends across restarts. 24h of 30s snapshots = ~50KB. |
| Process tree via `ps` over `/proc` parsing | Portable, simpler, fast enough with 10s cache. |
| Claude JSONL reading over hook-passed context | Hooks can't pass context (no stdin). Reading JSONL directly gives the full user prompt. |
| OpenClaw SQLite over screen capture | SQLite is structured, reliable, doesn't break when TUI changes. |

## Known limitations / future work

- **No persistent history**: Trend chart resets when server restarts. Could add SQLite for persistence.
- **No WebSocket**: Currently polls every 2s. Works fine but WebSocket would be instant.
- **Claude task summary is last user prompt**: Could be stale if Claude ran many tool calls since. Could read the last assistant message instead.
- **OpenCode has no task data**: No session logs or DB found. Falls back to git context only.
- **No auth**: Dashboard is localhost-only. If exposed to network, add auth.
- **No mobile responsive**: Works on desktop. Needs media queries for phone.

## File locations quick reference

```
~/projects/agents-status/          Source repo (this)
~/projects/.tmux/                  Tmux integration repo
~/.claude/hooks/                   Installed Claude hooks
~/.claude/settings.json            Claude settings with hooks block
~/.config/tmux-agent-status/       Installed agent configs
/run/user/1000/tmux-agent-status/  Runtime status files (volatile)
~/.openclaw/tasks/runs.sqlite      OpenClaw task database (read-only)
~/.claude/sessions/                Claude session metadata
~/.claude/projects/                Claude conversation JSONL logs
```
