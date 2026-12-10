#!/usr/bin/env bash
# Operator/dev tool: show the latest DM full-news deliveries (read-only).
# Every send_full_news call is appended to state/dm_audit.log by mcp_matinta.
# Usage: scripts/cn-dm-audit.sh [N]   (default: last 20 lines)
# Resolves paths from THIS script's location (not $HERMES_HOME) so a globally
# exported HERMES_HOME can't silently point it at the wrong profile.
set -euo pipefail
N="${1:-20}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
AUDIT="$ROOT/state/dm_audit.log"
if [[ ! -f "$AUDIT" ]]; then
    echo "No audit log yet at $AUDIT" >&2
    exit 0
fi
echo "# $AUDIT"
tail -n "$N" "$AUDIT"
