#!/usr/bin/env bash
# install.sh — one-shot setup for the Flow X13 + XG Mobile inference stack.
# Run as your regular user (sudo is called where needed).
#
# What this does:
#   1. Installs xgm-egpu (clean, no patches) + boot activation unit
#   2. Sets up the dark-screen stack (screen-off + console-blank)
#   3. Builds/installs all four engines (Basalt, ComfyUI, whisper, gateway)
#   4. Installs and enables all systemd units
#   5. Masks the phantom network-wait failure
#
# Prerequisites (install these first):
#   sudo pacman -S --needed base-devel cmake ninja git gcc cuda linux-headers \
#       nvidia nvidia-utils nvidia-prime python uv openssh networkmanager
#
# After install: reboot, then verify with the checklist in README.md.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOME_DIR="$HOME"

# Colours for output
G='\033[0;32m'; Y='\033[1;33m'; R='\033[0;31m'; N='\033[0m'
ok()   { echo -e "${G}  ok${N}  $*"; }
warn() { echo -e "${Y}  !!${N}  $*"; }
err()  { echo -e "${R}  ERROR${N}  $*"; exit 1; }
step() { echo -e "\n${G}==>${N} $*"; }

# ---------------------------------------------------------------- 0. username
step "0/5  Username"

# Prompt for username (defaults to current user)
DEFAULT_USER="${USER:-$(whoami)}"
read -p "Username for the inference services [$DEFAULT_USER]: " INPUT_USER
SERVICE_USER="${INPUT_USER:-$DEFAULT_USER}"

# Validate the user exists
if ! id "$SERVICE_USER" &>/dev/null; then
    err "User '$SERVICE_USER' does not exist. Create it first or use an existing username."
fi

ok "Services will run as: $SERVICE_USER"

# ---------------------------------------------------------------- 1. xgm-egpu
step "1/5  xgm-egpu (clean install + boot activation)"

if ! command -v xgm-egpu &>/dev/null; then
    warn "xgm-egpu not found. Clone and install it first:"
    echo "    git clone https://github.com/ItzSkyeYT/xgm-egpu && cd xgm-egpu"
    echo "    sudo ./install.sh"
    echo "    cd -"
    exit 1
fi

ok "xgm-egpu found: $(command -v xgm-egpu)"

# Boot activation unit
sudo install -Dm644 "$REPO_DIR/xgm-go.service" /etc/systemd/system/xgm-go.service
ok "xgm-go.service installed"

# ---------------------------------------------------------------- 2. dark screen
step "2/5  Dark-screen stack"

sudo install -Dm644 "$REPO_DIR/console-blank.service" /etc/systemd/system/console-blank.service
ok "console-blank.service installed"

# screen-off.service (backlight 0 at boot) — create if not present
if [[ ! -f /etc/systemd/system/screen-off.service ]]; then
    sudo tee /etc/systemd/system/screen-off.service >/dev/null <<'EOF'
[Unit]
Description=Screen always off (backlight 0) after boot
After=multi-user.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c "echo 0 > /sys/class/backlight/amdgpu_bl1/brightness"

[Install]
WantedBy=multi-user.target
EOF
    ok "screen-off.service created"
else
    ok "screen-off.service already present"
fi

# ---------------------------------------------------------------- 3. engines
step "3/5  Engines"

# 3a. Basalt-Ampere (text engine :8080)
if [[ ! -d "$HOME_DIR/Basalt-Ampere" ]]; then
    warn "Basalt-Ampere not found at ~/Basalt-Ampere."
    echo "    Clone and build it first (see README.md step 4a), then re-run."
    exit 1
fi
ok "Basalt-Ampere found"

if [[ ! -f "$HOME_DIR/Basalt-Ampere/basalt_config.json" ]]; then
    warn "basalt_config.json missing — create it before enabling the service."
    echo "    See README.md for the skeleton (port 8080, 0.0.0.0, lazy: true)."
    exit 1
fi
ok "basalt_config.json found"

# 3b. ComfyUI (image engine :8188)
if [[ ! -d "$HOME_DIR/ComfyUI" ]]; then
    warn "ComfyUI not found at ~/ComfyUI."
    echo "    Clone and set up it first (see README.md step 4b), then re-run."
    exit 1
fi
ok "ComfyUI found"

if [[ ! -f "$HOME_DIR/ComfyUI/extra_model_paths.yaml" ]]; then
    warn "extra_model_paths.yaml missing — ComfyUI won't find the Klein models."
    echo "    Create it pointing at ~/models/flux3-klein/{unet,text_encoders,vae}."
    exit 1
fi
ok "extra_model_paths.yaml found"

# 3c. Whisper (STT :8081)
if [[ ! -d "$HOME_DIR/whisper-env" ]]; then
    warn "whisper-env not found at ~/whisper-env."
    echo "    Create it first: uv venv ~/whisper-env --python 3.14"
    echo "    ~/whisper-env/bin/pip install faster-whisper flask gunicorn"
    exit 1
fi
ok "whisper-env found"

# 3d. Gateway (:8090) — install to the service user's home
SERVICE_HOME="$(getent passwd "$SERVICE_USER" | cut -d: -f6)"
mkdir -p "$SERVICE_HOME/bin"
cp "$REPO_DIR/gateway.py" "$SERVICE_HOME/bin/gateway"
chmod +x "$SERVICE_HOME/bin/gateway"
chown "$SERVICE_USER:$SERVICE_USER" "$SERVICE_HOME/bin/gateway"
ok "gateway installed to $SERVICE_HOME/bin/gateway"

# 3e. ComfySweep (optional output/input cleaner) — clone + venv if absent.
# Dry-run-only by default; configure via the web wizard after install.
if [[ ! -d "$SERVICE_HOME/comfysweep" ]]; then
    sudo -u "$SERVICE_USER" git clone --depth 1 https://github.com/mkamranr/comfysweep.git "$SERVICE_HOME/comfysweep"
    ok "comfysweep cloned to $SERVICE_HOME/comfysweep"
else
    ok "comfysweep already present"
fi
if [[ ! -x "$SERVICE_HOME/comfysweep/.venv/bin/uvicorn" ]]; then
    sudo -u "$SERVICE_USER" env HOME="$SERVICE_HOME" PATH="$SERVICE_HOME/.local/bin:/usr/bin:/bin" \
        "$SERVICE_HOME/.local/bin/uv" venv "$SERVICE_HOME/comfysweep/.venv" --python 3.12
    sudo -u "$SERVICE_USER" env HOME="$SERVICE_HOME" VIRTUAL_ENV="$SERVICE_HOME/comfysweep/.venv" \
        "$SERVICE_HOME/.local/bin/uv" pip install --python "$SERVICE_HOME/comfysweep/.venv/bin/python" \
        -r "$SERVICE_HOME/comfysweep/requirements.txt"
    ok "comfysweep venv ready"
else
    ok "comfysweep venv already present"
fi
mkdir -p "$SERVICE_HOME/comfysweep-data"
chown "$SERVICE_USER:$SERVICE_USER" "$SERVICE_HOME/comfysweep-data"

# ---------------------------------------------------------------- 4. units
step "4/5  Systemd units"

# Install all four engine units + the boot/dark-screen units. Two
# substitutions: User=CHANGE_ME → the username entered at the start, and %h →
# the service user's home directory. (%h in a SYSTEM unit expands to the
# *manager's* home — /root — not the User= 's home, so it must be replaced
# here, not left for systemd.)
for unit in basalt-server.service gateway.service comfyui.service whisper-server.service comfysweep.service xgm-idle-resume.service xgm-idle-watch.service; do
    sed -e "s|User=CHANGE_ME|User=$SERVICE_USER|" -e "s|%h|$SERVICE_HOME|g" "$REPO_DIR/$unit" | sudo tee "/etc/systemd/system/$unit" >/dev/null
    ok "$unit installed (User=$SERVICE_USER, home=$SERVICE_HOME)"
done

# Idle-sleep stack: system-sleep hook (eGPU off before suspend, engines stop)
# + the event-driven watcher that arms the countdown from basalt's journal lines.
sudo install -m755 "$REPO_DIR/xgm-egpu-sleep.sh" /usr/lib/systemd/system-sleep/xgm-egpu-sleep
ok "xgm-egpu-sleep.sh installed as system-sleep hook"
sudo install -m755 "$REPO_DIR/xgm-idle-watch.sh" /usr/local/bin/xgm-idle-watch.sh
ok "xgm-idle-watch.sh installed to /usr/local/bin"

# Whisper server script → the service user's Basalt-Ampere checkout
if [[ -f "$SERVICE_HOME/Basalt-Ampere/whisper_server.py" ]]; then
    ok "whisper_server.py already in $SERVICE_HOME/Basalt-Ampere"
else
    cp "$REPO_DIR/whisper_server.py" "$SERVICE_HOME/Basalt-Ampere/whisper_server.py"
    chown "$SERVICE_USER:$SERVICE_USER" "$SERVICE_HOME/Basalt-Ampere/whisper_server.py"
    ok "whisper_server.py installed to $SERVICE_HOME/Basalt-Ampere"
fi

# Config files → their destinations (never overwrite an existing config)
install_config() {   # $1=repo file  $2=dest  $3=label
    if [[ -f "$2" ]]; then
        ok "$3 already present at $2 — left untouched"
    else
        cp "$REPO_DIR/$1" "$2"
        chown "$SERVICE_USER:$SERVICE_USER" "$2"
        ok "$3 installed to $2"
    fi
}
install_config basalt_config.json      "$SERVICE_HOME/Basalt-Ampere/basalt_config.json"        "basalt_config.json"
install_config extra_model_paths.yaml  "$SERVICE_HOME/ComfyUI/extra_model_paths.yaml"          "extra_model_paths.yaml"
install_config klein_t2i_api.json      "$SERVICE_HOME/ComfyUI/workflows/klein_t2i_api.json"    "klein_t2i_api.json"

sudo systemctl daemon-reload
ok "daemon-reload done"

# Enable all units
sudo systemctl enable basalt-server gateway comfyui whisper-server \
    xgm-go screen-off console-blank comfysweep xgm-idle-watch
ok "all units enabled"

# NVIDIA PM units: with PreserveVideoMemoryAllocations set (the default the
# driver ships), s2idle refuses plain PCI suspend (nv_pmops_suspend -5) unless
# the suspend goes through the driver's procfs interface — which is exactly
# what nvidia-suspend.service / nvidia-resume.service (nvidia-sleep.sh) do.
# Without them, suspend fails ~1 s after entry and the machine stays awake.
sudo systemctl enable nvidia-suspend.service nvidia-resume.service
ok "nvidia-suspend/resume enabled (required for s2idle with this driver)"

# ---------------------------------------------------------------- 5. mask phantom
step "5/5  Mask phantom network-wait failure"

sudo systemctl mask systemd-networkd-wait-online.service
ok "systemd-networkd-wait-online.service masked"

# ---------------------------------------------------------------- done
echo
echo -e "${G}==>${N} Install complete (services run as: $SERVICE_USER)."
echo
echo "Next steps:"
echo "  1. Reboot:           sudo reboot"
echo "  2. After reboot, verify (see README.md 'Fresh install' section):"
echo "     - journalctl -b | grep -c 'ordering cycle'     # should be 0"
echo "     - systemctl is-active xgm-go basalt-server gateway comfyui whisper-server"
echo "     - xgm-egpu status                              # egpu_enable 1, RTX 3080 on bus"
echo "     - ss -tln | grep -cE ':(8080|8081|8090|8188)'  # should be 4"
echo "     - curl -s http://127.0.0.1:8090/status         # gateway up, all engines reported"
echo "     - cat /sys/class/graphics/fb0/blank            # should be 4 (panel dark)"
echo "  3. ComfySweep (optional cleaner): open http://<host>:8191 (or via SSH tunnel"
echo "     ssh -L 8191:127.0.0.1:8191 <user>@<host>), run the wizard, preview, then"
echo "     disable Dry-run-only in Settings → Safety when satisfied."
echo
echo -e "${Y}Note:${N} The eGPU activates at boot via xgm-go.service. The shutdown guard"
echo "      (xgm-egpu-active.service) runs 'off' before shutdown/reboot — safe by default."
echo "      See README.md 'Safe-by-default shutdown' for the trade-off."