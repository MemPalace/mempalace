#!/usr/bin/env bash
# MemPalace hook for the Codex plugin: `mempal-hook.sh <hook-name>`.
# `mempalace hook run` does the work; mempal_hook_run.sh next to this file
# picks the interpreter. A missing mempalace exits 1 so Codex reports it.
set -uo pipefail
HOOK_NAME="${1:?Usage: mempal-hook.sh <hook-name>}"
here="${BASH_SOURCE[0]%/*}"
[ "$here" = "${BASH_SOURCE[0]}" ] && here=.
if [ "$HOOK_NAME" = session-end ]; then
    # Codex stops a SessionEnd hook after 3 seconds at most, and a cold start can
    # take longer. Read the payload, save in the background and return at once.
    payload="$(cat)"
    (
        printf '%s' "$payload" | "${BASH:-bash}" "$here/mempal_hook_run.sh" --hook session-end --harness codex
    ) >/dev/null 2>&1 </dev/null &
    disown 2>/dev/null || true
    printf '{}'
    exit 0
fi
exec "${BASH:-bash}" "$here/mempal_hook_run.sh" --on-missing=error --hook "$HOOK_NAME" --harness codex
