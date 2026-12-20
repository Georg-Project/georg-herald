#!/bin/sh
# Optional reference idle-shutdown watchdog for self-hosted Herald.
# Off by default: set HERALD_IDLE_SHUTDOWN_COMMAND deliberately on the host.
# Example: HERALD_IDLE_SHUTDOWN_COMMAND='systemctl poweroff'
set -eu

COMPOSE_DIR=${HERALD_COMPOSE_DIR:-/opt/georg-herald/deploy}
COMPOSE_FILES=${HERALD_COMPOSE_FILES:---env-file .env.prod -f docker-compose.prod.yml}

cd "$COMPOSE_DIR"
if docker compose $COMPOSE_FILES exec -T herald python -m herald.idle_check >/dev/null 2>&1; then
    if [ -n "${HERALD_IDLE_SHUTDOWN_COMMAND:-}" ]; then
        sh -c "$HERALD_IDLE_SHUTDOWN_COMMAND"
    fi
fi
