# ROG Flow X13 (GV301QH) + XG Mobile RTX 3080 dock — build log
# Final state, achieved and verified 2026-12-29 (~14:25 EET).
# Reference build on a specific box; the repo's units are generic templates
# (CHANGE_ME for the user, %h for the home dir — both substituted by
# install.sh; note %h in a system unit expands to root's home, so it must be
# replaced at install time) — see README.md.
#
# GOAL (all met):
#   - clean xgm-egpu install, no patches to the tool
#   - basalt-server + gateway + comfyui + whisper (CPU) up at boot
#   - 3080 enabled automatically at boot
#   - screen fully off (DPMS Off, backlight 0, console blanked), no matter what prints
#
# ── xgm-egpu ────────────────────────────────────────────────────────────────
# Tool: /usr/local/bin/xgm-egpu byte-identical to repo bin/xgm-egpu (clean).
# Rules: /etc/udev/rules.d/99-xgm-egpu-pm.rules, modprobe.d nvidia-xgm-{drm,pcie}.conf.
# Boot activation: /etc/systemd/system/xgm-go.service (LOCAL glue unit, the only
#   one needed — the project deliberately leaves boot activation to the user):
#     ExecStart=/usr/local/bin/xgm-egpu go --force-kill, WantedBy=multi-user.target,
#     Before=basalt-server.service gateway.service comfyui.service.
#   CRITICAL: no After=multi-user.target — that formed an ordering cycle with the
#   three engine units (all WantedBy=multi-user.target); systemd's cycle breaker
#   deleted THEIR start jobs and they never ran (the red [SKIP] lines). Fixed
#   2026-12-29; zero cycles since.
# Shutdown guard: xgm-egpu-active.service (static, armed by every successful go)
#   runs 'off' at shutdown — SAFE option, kept by user decision. Consequence:
#   after a COLD power-off with the dock attached, the EC says 'off' and the 3080
#   comes up only when Linux runs 'go' at boot. (The alternative — masking the
#   guard so firmware remembers 'on' across power-offs — was rejected: RECOVERY.md
#   boot-with-dock risk.)
# linux-headers 7.3.9.arch1-1 installed → external-GPU hook builds and fires;
#   a PCIe link drop is recoverable without a reboot.
# nvidia-gpu-tune.service DISABLED (was locking clocks/persistence one second
#   before go ran at boot — a /dev/nvidia* holder race during the ACPI eject;
#   go --freeze-link locks clocks itself, the unit is redundant).
#
# ── engines ─────────────────────────────────────────────────────────────────
# All system units, enabled, active at boot:
#   basalt-server  :8080   (Qwen4-35B-A3B)
#   comfyui        :8188   (FLUX-3 Klein q4k-uncensored)
#   whisper-server :8081   (CPU only, always resident)
#   gateway       :8090   (canonical script ~/bin/gateway, source in this
#                           repo as gateway.py)
# Gateway /status verified: all engines up, VRAM ~166 MiB idle.
#
# ── screen ──────────────────────────────────────────────────────────────────
# Panel = card1 (amdgpu iGPU) card1-eDP-1; eGPU card0 is render-only (modeset=0),
#   so amdgpu is the only source that can light the panel.
# True connector-off is NOT available: /sys/class/drm/card1-eDP-1/{enabled,dpms,
#   status} are read-only on this kernel; no modetest/drmctl on the box.
# What IS in place:
#   screen-off.service      — backlight 0 at multi-user.target (pre-existing).
#   console-blank.service   — LOCAL unit (staged + installed 2026-12-29):
#                             sleep 15 → ANSI blank + backlight 0 + fb0 blank=4,
#                             re-assert after 30s. Panel ends DPMS Off.
#   cardwired.service.d/10-after-xgm-go.conf — After=xgm-go.service, so cardwired
#                             starts after the 3080 is live instead of failing
#                             twice against a GPU mid-eject (those [FAILED] lines
#                             were re-lighting the panel).
#   systemd-networkd-wait-online.service MASKED — it was a phantom: enabled by
#                             preset, pulled by network-online.target (basalt-server
#                             Wants=), timed out 120s after boot because systemd-
#                             networkd AND NetworkManager both run and fight over
#                             the interfaces. NM is the real manager (wlp6s0
#                             connected). Its late [FAILED] line re-lit the panel.
# Verified: panel fully dark, DPMS Off, backlight 0, fb blanked, no late messages.
# NOTE: systemd-networkd itself is still active+enabled alongside NM — recommended
#   follow-up: mask/disable it too so the two managers stop conflicting (left out
#   of the applied changes; user decision).
#
# ── boot verification checklist (next reboot) ───────────────────────────────
#   journalctl -b | grep -c 'ordering cycle'        → 0
#   systemctl is-active xgm-go                      → active
#   xgm-egpu status                                 → egpu_enable 1, 3080 on bus
#   systemctl is-active basalt-server gateway comfyui whisper-server → all active
#   ss -tln | grep -cE ':(8080|8081|8090|8188)'     → 4
#   cat /sys/class/graphics/fb0/blank               → 4   (panel dark)
#   journalctl -b | grep 'Failed to start'          → none
#
# ── recovery (from xgm-egpu docs/RECOVERY.md) ───────────────────────────────
# egpu_enable is persistent EC state. If the machine ever boots with the dock
# attached and no GPU shows up: force power off, UNPLUG the dock, boot, run
# 'sudo xgm-egpu off' (it blocks for a long time — let it), reboot.
# A D-state wedge during activation: 'sudo systemctl kill xgm-go', escalate to
# 'sudo systemctl reboot -ff' if needed.