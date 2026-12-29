#!/bin/sh
# /usr/lib/systemd/system-sleep/xgm-egpu-sleep
# Idle-sleep cycle for ROG Flow X13 + XG Mobile RTX 3080:
#   suspend: stop engines, then remove eGPU from bus (clean suspend, WoL-friendly)
#   resume:  re-activate eGPU + engines via xgm-idle-resume.service (async, keeps resume fast)
set -u

ENGINES="basalt-server gateway comfyui whisper-server"
EGPU="/usr/local/bin/xgm-egpu"

case "$1/$2" in
  pre/*)
    # Stop engines FIRST so the 3080 is idle before it leaves the bus.
    systemctl stop $ENGINES
    sleep 2
    "$EGPU" off
    ;;
  post/*)
    # Don't block resume: the resume unit runs in the background.
    systemctl start --no-block xgm-idle-resume.service
    ;;
esac
exit 0