#!/bin/bash
# MEMPALACE CURSOR PRE-COMPACT HOOK — Mine the transcript when Cursor compacts
#
# Cursor "preCompact" hook. Cursor's preCompact is documented as
# OBSERVATIONAL ONLY (cursor.com/docs/hooks.md fetched 2026-05-27):
#
#   * It cannot block compaction.
#   * Its only output field is `user_message` (no `followup_message`,
#     no `decision: block`).
#
# So unlike the Claude Code PreCompact hook (which can block the AI
# and force a save before compaction proceeds), the Cursor preCompact
# hook can only do two useful things at this moment:
#
#   1. Start `mempalace mine` in the BACKGROUND against the transcript
#      file. Cursor keeps that file when it summarises the
#      conversation, so the mine need not finish first — zero LLM
#      cost, no agent interaction needed. NOTE: this is BEST-EFFORT
#      for Cursor.
#      Cursor's transcript format is undocumented and normalize.py has
#      no Cursor parser, so this does not yet produce clean verbatim
#      drawers; it is a safety net, not the primary capture path.
#
#   2. Drop a `.pending` marker file keyed on conversation_id. The
#      next `stop` hook reads that marker and forces a save followup
#      regardless of its counter, so the AI still gets a "write a
#      diary entry now" nudge on the very next turn. THIS followup is
#      the load-bearing verbatim-capture path for Cursor (the agent
#      files its own in-context verbatim quotes via the MCP tools).
#
# === INSTALL ===
#
# Add to ~/.cursor/hooks.json (or .cursor/hooks.json for project
# scope) under "preCompact":
#
#   {
#     "version": 1,
#     "hooks": {
#       "preCompact": [
#         { "command": "/absolute/path/to/mempal_precompact_hook_cursor.sh" }
#       ]
#     }
#   }
#
# No loop_limit is needed; preCompact is not a looping hook.

_mempal_self="${BASH_SOURCE[0]:-$0}"
_mempal_dir="$(cd "$(dirname "$_mempal_self")" 2>/dev/null && pwd)"
# shellcheck source=lib/common.sh
. "$_mempal_dir/lib/common.sh"

# Optional additional project directory to mine on compaction
# (parity with the Claude Code hook's MEMPAL_DIR knob).
MEMPAL_DIR="${MEMPAL_DIR:-}"

if mempal_is_disabled; then
    mempal_emit '{}'
    exit 0
fi

# Opportunistic, daily-throttled GC of stale per-conversation state.
# Placed after the kill switch so a disabled hook touches nothing.
mempal_gc_stale_state

INPUT="$(cat)"
mempal_parse_stdin "$INPUT"

if [ "$MEMPAL_PARSE_OK" != "1" ]; then
    mempal_dump_bad_input "$INPUT" "preCompact"
    mempal_emit '{}'
    exit 0
fi

mempal_log "preCompact" "$MEMPAL_CONV_ID" \
    "trigger=${MEMPAL_TRIGGER:-?} transcript=$MEMPAL_TRANSCRIPT"

# ── Background mine ───────────────────────────────────────────────
#
# Never mine in the foreground here. Cursor kills a hook that outlives
# its timeout, and a mine killed while Chroma writes its vector index
# can leave that index damaged. The kill would also come before the
# pending-save marker and the reply below, so the diary nudge would be
# lost too.
#
# Compaction shortens the model's context, not the transcript file:
# Cursor keeps the whole conversation there. A mine that finishes after
# compaction therefore still reads the text from before it.
#
# The two mines run one after the other because a mine that finds the
# palace locked by another gives up. As in the stop hook, stdin, stdout
# and stderr are detached so Cursor is not left waiting on an open pipe.
if [ -n "${MEMPAL_PYTHON:-}" ] || command -v mempalace >/dev/null 2>&1; then
    (
        if mempal_is_valid_transcript "$MEMPAL_TRANSCRIPT" \
            && [ -f "$MEMPAL_TRANSCRIPT" ]; then
            mempal_cursor_mine "$(dirname "$MEMPAL_TRANSCRIPT")" --mode convos || \
                mempal_log "preCompact" "$MEMPAL_CONV_ID" \
                    "WARN: mempalace mine convos returned non-zero"
        elif [ -n "$MEMPAL_TRANSCRIPT" ]; then
            mempal_log "preCompact" "$MEMPAL_CONV_ID" \
                "skipping invalid transcript path: $MEMPAL_TRANSCRIPT"
        fi
        if [ -n "$MEMPAL_DIR" ] && [ -d "$MEMPAL_DIR" ]; then
            mempal_cursor_mine "$MEMPAL_DIR" --mode projects || \
                mempal_log "preCompact" "$MEMPAL_CONV_ID" \
                    "WARN: mempalace mine projects returned non-zero"
        fi
    ) >> "$MEMPAL_CURSOR_LOG" 2>&1 < /dev/null &
else
    mempal_log "preCompact" "$MEMPAL_CONV_ID" \
        "mempalace CLI not on PATH; skipping background mine"
fi

# ── Drop the pending-save marker ──────────────────────────────────
MEMPAL_NUDGE_QUEUED=false
if mempal_set_pending "$MEMPAL_CONV_ID"; then
    MEMPAL_NUDGE_QUEUED=true
else
    mempal_log "preCompact" "$MEMPAL_CONV_ID" \
        "WARN: could not write pending-save marker"
fi

# A blocked or skipped mine does not guarantee capture. user_message
# is the only output field Cursor's preCompact accepts.
"$MEMPAL_PYTHON_BIN" -c '
import sys
if sys.path and sys.path[0] == "": del sys.path[0]
import json
print(json.dumps({
    "user_message": (
        "MemPalace: compaction is starting. "
        + ("A diary nudge is queued for the next agent turn."
           if sys.argv[1] == "true"
           else "The diary reminder could not be queued; save a diary manually if needed.")
    )
}))
' "$MEMPAL_NUDGE_QUEUED"
