#!/usr/bin/env bash
# Keep the packaged runner beside its interpreter resolver.
set -uo pipefail
here="${BASH_SOURCE[0]%/*}"
[ "$here" = "${BASH_SOURCE[0]}" ] && here=.
exec "${BASH:-bash}" "$here/../../.codex-plugin/hooks/mempal-hook.sh" "$@"
