#!/bin/bash
# /usr/local/bin/xgm-idle-watch.sh
# Event-driven idle sleep trigger for ROG Flow X13 + XG Mobile RTX 3080.
# No VRAM polling: watches basalt-server's journal for events it already prints.
# basalt is never modified; all strings matched come from serve/service_load.py
# and serve/router.py as they are today.
#
# Countdown arms on:
#   "model unloads after N s idle"  - server startup announcement (per model):
#                                     the idle clock starts, even if no model
#                                     was ever loaded (lazy: true)
#   "model unloaded after N s idle" - the idle-unload timer fired
# Countdown cancels on:
#   "loading ...", "swap ... ready in", "before_load:" - any model activity
# On expiry (N x MULT, MULT=2): systemctl suspend; the sleep hook stops the
# engines and removes the eGPU; xgm-idle-resume brings them back after wake.
set -u

FIFO=$(mktemp -u /tmp/xgm-idle-watch.fifo.XXXX)
mkfifo "$FIFO"
journalctl -u basalt-server -f -n 0 -o cat > "$FIFO" &
JPID=$!
cleanup() { kill "$JPID" 2>/dev/null; rm -f "$FIFO"; }
trap cleanup EXIT

exec 3<>"$FIFO"

MULT=2                 # wait factor over the idle-unload timer (2 x 1800 = 3600 s)
deadline=0             # 0 = not counting down
line=""

log() { logger -t xgm-idle-watch "$*"; }

arm() {                # arm() <idle_seconds> <reason>
    local idle_s=$1 reason=$2 wait_s
    [ -n "$idle_s" ] || return 0
    wait_s=$(awk -v s="$idle_s" -v m="$MULT" 'BEGIN { printf "%d", s * m }')
    deadline=$(( $(date +%s) + wait_s ))
    log "$reason - suspending in ${wait_s}s unless activity returns"
}

restart_follower() {
    kill "$JPID" 2>/dev/null
    wait "$JPID" 2>/dev/null
    journalctl -u basalt-server -f -n 0 -o cat > "$FIFO" &
    JPID=$!
}

log "watcher started (event-driven; arms on startup + idle-unload lines)"

while true; do
    read -t 5 -u 3 line
    rc=$?

    if [ "$rc" -eq 0 ]; then
        case "$line" in
            *"model unloads after"*)
                # startup announcement: "[server] model unloads after 1800.0 s idle"
                idle_s=$(printf '%s' "$line" | sed -n 's/.*model unloads after \([0-9][0-9.]*\) s idle.*/\1/p')
                arm "$idle_s" "server idle since start (${idle_s}s timer)"
                ;;
            *"model unloaded after"*)
                # idle-unload fired: "[server] model unloaded after 1800 s idle, ..."
                idle_s=$(printf '%s' "$line" | sed -n 's/.*model unloaded after \([0-9][0-9.]*\) s idle.*/\1/p')
                arm "$idle_s" "idle-unload seen (${idle_s}s timer)"
                ;;
            *"swap:"*"ready in"*|*"loading "*|*"before_load:"*)
                # model activity during the countdown: cancel
                if [ "$deadline" -gt 0 ]; then
                    log "model activity - countdown cancelled"
                fi
                deadline=0
                ;;
        esac
        continue
    fi

    if [ "$rc" -gt 128 ]; then
        # timeout (read -t fires with 142 = 128+SIGALRM): check the countdown
        if [ "$deadline" -gt 0 ] && [ "$(date +%s)" -ge "$deadline" ]; then
            log "countdown expired - suspending"
            systemctl suspend
            # back from suspend: sleep hook did engines off + eGPU off;
            # xgm-idle-resume restarts the engines, whose startup lines re-arm.
            deadline=0
            log "resumed from suspend; watcher continues"
        fi
        continue
    fi

    # rc 1..127: EOF or error on the fifo (follower died / rotation): restart it
    restart_follower
    exec 3<>"$FIFO"
    sleep 2
done