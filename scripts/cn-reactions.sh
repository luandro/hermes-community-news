#!/usr/bin/env bash
HERMES_HOME="${HERMES_HOME:-$(cd "$(dirname "$0")/.." && pwd)}"
export HERMES_HOME
set -euo pipefail
export -n TELEGRAM_BOT_TOKEN CN_BOT_TOKEN CN_CHANNEL_ID ZAI_API_KEY TELEGRAM_ALLOWED_USERS
source "$HERMES_HOME/.env"
export CN_BOT_TOKEN CN_CHANNEL_ID
export CN_REACTIONS_POLL=1
BOT="$HERMES_HOME/bot"
cd "$BOT"
exec "$BOT/.venv/bin/python" bin/poll_reactions.py "$@"
