#!/bin/sh
# Optional reference idle-shutdown watchdog for self-hosted Herald.
#
# FAIL-SAFE BY DEFAULT: unless HERALD_IDLE_SHUTDOWN_COMMAND is deliberately set
# on the host, this script only logs idle-safe state and never powers anything
# off. Do not install or enable for Georg-hosted always-on Herald.
#
# Idle readiness is checked either by:
#   - docker compose exec herald python -m herald.idle_check   (default), or
#   - an HTTP health URL (HERALD_IDLE_HEALTHZ_URL) whose JSON body must contain
#     "idle_safe": true.
#
# Safety rails:
#   - HERALD_IDLE_REQUIRED_CHECKS consecutive idle checks are required before
#     shutdown (any busy check or error resets the counter to 0), so a transient
#     gap between blasts never triggers a premature shutdown.
#   - HERALD_IDLE_MIN_UPTIME_SECONDS of host uptime must elapse before any
#     shutdown, so a freshly booted host never powers off before an admin can
#     log in and start a blast.
#
# Configuration (environment):
#   HERALD_COMPOSE_DIR              compose project dir (default /opt/georg-herald/deploy)
#   HERALD_COMPOSE_FILES            compose file args (default "--env-file .env.prod -f docker-compose.prod.yml")
#   HERALD_IDLE_HEALTHZ_URL         optional HTTP(S) health URL, e.g. http://127.0.0.1:8000/healthz
#   HERALD_IDLE_REQUIRED_CHECKS     consecutive idle checks required (default 3)
#   HERALD_IDLE_STATE_FILE          consecutive-idle counter file (default /run/herald-idle-watchdog/idle.count)
#   HERALD_IDLE_MIN_UPTIME_SECONDS  minimum host uptime before shutdown (default 600)
#   HERALD_IDLE_UPTIME_FILE         file to read uptime from (default /proc/uptime; testing only)
#   HERALD_IDLE_SHUTDOWN_COMMAND    shutdown command, e.g. 'systemctl poweroff' (unset = never shuts down)
#   HERALD_IDLE_DRY_RUN             set to 1 to log actions without executing shutdown
# Flags:
#   --dry-run                       same as HERALD_IDLE_DRY_RUN=1
set -eu

DRY_RUN=${HERALD_IDLE_DRY_RUN:-0}
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        *) echo "herald-idle-watchdog: unknown argument: $arg" >&2; exit 2 ;;
    esac
done

COMPOSE_DIR=${HERALD_COMPOSE_DIR:-/opt/georg-herald/deploy}
COMPOSE_FILES=${HERALD_COMPOSE_FILES:---env-file .env.prod -f docker-compose.prod.yml}
HEALTHZ_URL=${HERALD_IDLE_HEALTHZ_URL:-}
REQUIRED_CHECKS=${HERALD_IDLE_REQUIRED_CHECKS:-3}
STATE_FILE=${HERALD_IDLE_STATE_FILE:-/run/herald-idle-watchdog/idle.count}
MIN_UPTIME=${HERALD_IDLE_MIN_UPTIME_SECONDS:-600}
UPTIME_FILE=${HERALD_IDLE_UPTIME_FILE:-/proc/uptime}
SHUTDOWN_COMMAND=${HERALD_IDLE_SHUTDOWN_COMMAND:-}

log() {
    echo "herald-idle-watchdog: $*" >&2
}

read_count() {
    if [ -f "$STATE_FILE" ]; then
        count=$(cat "$STATE_FILE" 2>/dev/null || echo 0)
        case "$count" in
            ''|*[!0-9]*) echo 0 ;;
            *) echo "$count" ;;
        esac
    else
        echo 0
    fi
}

write_count() {
    mkdir -p "$(dirname "$STATE_FILE")" 2>/dev/null || true
    echo "$1" > "$STATE_FILE"
}

check_idle() {
    if [ -n "$HEALTHZ_URL" ]; then
        body=$(curl -fsS --max-time 10 "$HEALTHZ_URL" 2>/dev/null) || return 1
        printf '%s' "$body" | tr -d '[:space:]' | grep -q '"idle_safe":true'
    else
        (cd "$COMPOSE_DIR" && docker compose $COMPOSE_FILES exec -T herald python -m herald.idle_check >/dev/null 2>&1)
    fi
}

host_uptime_seconds() {
    uptime_raw=$(cut -d' ' -f1 "$UPTIME_FILE" 2>/dev/null || echo 0)
    echo "${uptime_raw%%.*}"
}

count=$(read_count)

if check_idle; then
    count=$((count + 1))
    write_count "$count"
    log "idle-safe check passed ($count/$REQUIRED_CHECKS consecutive)"
else
    write_count 0
    log "busy or idle check failed; consecutive idle counter reset to 0"
    exit 0
fi

if [ "$count" -lt "$REQUIRED_CHECKS" ]; then
    log "below required consecutive idle threshold; no action"
    exit 0
fi

uptime=$(host_uptime_seconds)
if [ "$uptime" -lt "$MIN_UPTIME" ]; then
    log "host uptime ${uptime}s below minimum ${MIN_UPTIME}s grace window; shutdown blocked"
    exit 0
fi

# Reset the counter so the shutdown command runs at most once per threshold
# crossing, even if the host stays up afterwards.
write_count 0

if [ -z "$SHUTDOWN_COMMAND" ]; then
    log "idle threshold reached but HERALD_IDLE_SHUTDOWN_COMMAND is unset; no shutdown (fail-safe)"
    exit 0
fi

if [ "$DRY_RUN" = "1" ]; then
    log "dry-run: would execute shutdown command: $SHUTDOWN_COMMAND"
    exit 0
fi

log "idle threshold reached; executing shutdown command: $SHUTDOWN_COMMAND"
sh -c "$SHUTDOWN_COMMAND"
