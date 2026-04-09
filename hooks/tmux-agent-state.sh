#!/usr/bin/env bash
# tmux-agent-state.sh — Claude Code hook → tmux agent status bridge
#
# Wired into ~/.claude/settings.json as command hooks so Claude's own
# lifecycle events (UserPromptSubmit / Notification / Stop) publish semantic
# state to the file-based channel that ~/.tmux-agent-status.sh already reads
# as its highest-priority signal source.
#
# Contract with the reader (see .tmux-agent-status.sh read_file_status()):
#   path:    $XDG_RUNTIME_DIR/tmux-agent-status/<safe_pane_id>
#   format:  <agent>\t<status>\t<unix_ts>\n
#   status:  WAIT | ERR | DONE | WORK | IDLE
#   agent:   must match an agent name in ~/.config/tmux-agent-status/agents/*.conf
#            (claude by default)
#
# Usage (from settings.json):
#   ~/.claude/hooks/tmux-agent-state.sh WAIT
#
# Silently no-ops when not running inside tmux — safe to wire unconditionally.

set -u

status="${1:-}"
if [[ -z "$status" ]]; then
  cat >&2 <<'USAGE'
Usage: tmux-agent-state.sh <STATUS>

  STATUS: WAIT | DONE | WORK | ERR | IDLE

This script is called automatically by Claude Code hooks
(configured in ~/.claude/settings.json), not run by hand.

To test manually:
  ~/.claude/hooks/tmux-agent-state.sh WAIT   # simulate permission prompt
  ~/.claude/hooks/tmux-agent-state.sh DONE   # simulate turn complete
  ~/.claude/hooks/tmux-agent-state.sh WORK   # simulate thinking
USAGE
  exit 0
fi

case "$status" in
  WAIT|ERR|DONE|WORK|IDLE) ;;
  *)
    printf 'tmux-agent-state.sh: unknown status %q (expected WAIT|DONE|WORK|ERR|IDLE)\n' "$status" >&2
    exit 2
    ;;
esac

pane_id="${TMUX_PANE:-}"
if [[ -z "$pane_id" ]]; then
  # Fall back to asking tmux directly — works if TMUX is set even when
  # TMUX_PANE got stripped somewhere up the chain.
  pane_id="$(tmux display-message -p '#{pane_id}' 2>/dev/null || true)"
fi
[[ -n "$pane_id" ]] || exit 0

agent_name="${TMUX_AGENT_NAME:-claude}"
status_dir="${XDG_RUNTIME_DIR:-/tmp}/tmux-agent-status"
mkdir -p "$status_dir" || exit 0
safe_id="${pane_id//%/_}"

printf '%s\t%s\t%s\n' "$agent_name" "$status" "$(date +%s)" \
  > "$status_dir/$safe_id"

# Optional: refresh the tmux status line immediately so the new colour shows
# up without waiting for status-interval. Cheap no-op if not in tmux.
tmux refresh-client -S 2>/dev/null || true

exit 0
