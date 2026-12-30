#!/bin/sh
# /usr/lib/systemd/system-sleep/xgm-egpu-sleep
# Idle-sleep cycle for ROG Flow X13 + XG Mobile RTX 3080:
#   suspend: stop engines, then remove eGPU from bus (clean suspend, WoL-friendly)
#   resume:  re-activate eGPU + engines via xgm-idle-resume.service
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
    # By the time post runs, systemd-suspend.service has already finished, so a
    # plain start is not dropped by the closing transaction. The resume unit is
    # a oneshot WITHOUT RemainAfterExit, so it returns to inactive after each
    # run and `start` re-fires it every cycle. `stop` first is a belt-and-braces
    # reset in case a previous run left it active.
    systemctl stop xgm-idle-resume.service 2>/dev/null
    systemctl start xgm-idle-resume.service \
        || logger -t xgm-egpu-sleep "warning: xgm-idle-resume start failed ($?)"
    ;;
esac
exit 0