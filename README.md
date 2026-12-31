# x13-xgm-inference-stack

Turns an ASUS ROG Flow X13-class laptop with an XG Mobile eGPU into a headless
inference server:

- **eGPU live at every boot** — the RTX 3080 activates automatically via
  [xgm-egpu](https://github.com/ItzSkyeYT/xgm-egpu) (installed clean, no
  patches); this repo adds the boot unit and shutdown guard.
- **One OpenAI-compatible port** (`:8090`) in front of all engines — the
  gateway arbitrates the 16 GB VRAM between the text and image tenants.
- **Dark screen** — backlight 0, console blanked, panel DPMS-off, no matter
  what the console prints.
- **Idle sleep + remote wake** — the machine suspends after an hour of idleness
  and wakes over LAN (WoL) in seconds, eGPU and engines included.
- **Agent integration** — an optional Hermes plugin auto-wakes the server when
  a model call fails, plus `/provider-wake` / `/provider-sleep` commands.

Everything is driven by `install.sh`, which prompts for your username and
substitutes it into the unit files. No machine-specific values are hardcoded
anywhere — the wake/sleep tools and plugin read everything from the
environment.

Built around two upstream projects:

- **[xgm-egpu](https://github.com/ItzSkyeYT/xgm-egpu)** — XG Mobile port
  activation on plain Linux.
- **[Basalt-Ampere](https://github.com/dunkman/Basalt-Ampere)** — the text
  inference engine (`:8080`).

## Architecture

```mermaid
graph TB
    subgraph CLIENTS["Clients — one OpenAI-compatible port"]
        C["Hermes / Atomic Chat / curl / scripts"]
    end

    subgraph BOOT["systemd boot order"]
        XGM["xgm-go.service<br/>xgm-egpu go --force-kill<br/>RTX 3080 live · Gen3 x8 · P0"]
        GUARD["xgm-egpu-active (shutdown guard)<br/>runs 'off' before shutdown/reboot"]
        DARK["screen-off + console-blank<br/>backlight 0 · console blanked · panel DPMS-off"]
    end

    subgraph GWSUB["gateway :8090 — the ingress"]
        GW["OpenAI entry point<br/>owns VRAM arbitration between the two GPU tenants<br/>loads/unloads models via their APIs<br/>every transition verified by nvidia-smi"]
    end

    subgraph ENGINES["Engines"]
        BASALT["basalt-server :8080 — text tenant<br/>qwen4 / inkling / gemma / qwen35-2b"]
        COMFY["comfyui :8188 — image tenant<br/>FLUX-3 Klein Q4_K"]
        WHISPER["whisper :8081 — STT, outside arbitration<br/>faster-whisper medium · CPU · always resident<br/>proxied through the gateway, works mid-generation"]
    end

    subgraph GPU["RTX 3080 XG Mobile — 16 GB VRAM"]
        VRAM["one tenant at a time:<br/>text ≈ 15.4 GB  ·  image ≈ 10.4 GB"]
    end

    C -->|"POST /v1/chat/completions, /v1/images/generations,<br/>/v1/audio/transcriptions — name a model"| GW
    XGM ==>|"Before= engines"| GW
    GW ==>|"text tenant: /v1/load, /v1/unload"| BASALT
    GW ==>|"image tenant: /api/free, workflow"| COMFY
    GW -.->|"STT passthrough, no lock"| WHISPER
    BASALT --- VRAM
    COMFY --- VRAM

    style GW fill:#2d6a4f,stroke:#1b4332,color:#fff
    style XGM fill:#7b2cbf,stroke:#5a189a,color:#fff
    style VRAM fill:#e9c46a,stroke:#b58b00,color:#1a1a1a
    style WHISPER fill:#457b9d,stroke:#1d3557,color:#fff
```

The short version:

```
clients
   │  POST /v1/chat/completions, /v1/images/generations, /v1/audio/transcriptions
   ▼
gateway :8090 ── VRAM arbitration: names a model, decides which engine holds
   │            the GPU, evicts the other tenant, verifies with nvidia-smi
   ├─ basalt-server :8080   text tenant   (qwen4 / inkling / gemma / qwen35-2b)
   ├─ comfyui       :8188   image tenant  (FLUX-3 Klein Q4_K)
   └─ whisper       :8081   STT, CPU, always resident, proxied — works even
                            mid-generation (outside arbitration)
RTX 3080 XG Mobile — 16 GB VRAM, one tenant at a time: text ≈ 15.4 GB,
image ≈ 10.4 GB.
```

Boot order: `xgm-go.service` brings the eGPU up (Gen3 x8, P0) → gateway and
engines start behind it → screen-off stack blanks the panel. A shutdown guard
runs `xgm-egpu off` before every shutdown/reboot.

**Model notes:** the big models (qwen4 35B, inkling, gemma) target the 16 GB
eGPU. `qwen35-2b` is the small helper (~3.1 GB) — it also fits the laptop's
internal RTX 3050 Ti (4 GB), so a lightweight model stays reachable even
without the dock.

## Features

### Idle sleep cycle

The machine sleeps when idle and wakes in seconds:

```
basalt logs "model unloads after N s idle"
  → xgm-idle-watch arms a countdown of N×2 s (no VRAM polling; event-driven)
  → any model activity cancels it
  → expiry: systemctl suspend
      sleep hook (pre): stop engines → xgm-egpu off
        (the eGPU must leave the bus first — suspend-with-eGPU-on wedges it:
        Xid 154, dock power-cycle needed)
  → WoL magic packet wakes it in <5 s
  → xgm-idle-resume.service: eGPU on → engines up → default model pre-warmed
  → watcher re-arms from the engines' startup lines
```

Why off-first works: with the eGPU off the bus, the internal GPU takes over
and suspend/resume is clean; re-activating the dock after wake brings the 3080
back without a power-cycle. WoL from *full power-off* does **not** work on this
firmware (no S5-wake), hence idle-suspend rather than shutdown.

**Driver requirement:** with `NVreg_PreserveVideoMemoryAllocations` set, s2idle
refuses a plain PCI suspend (the internal NVIDIA GPU answers `nv_pmops_suspend`
with -5). `install.sh` enables `nvidia-suspend.service` / `nvidia-resume.service`
to route suspend through the driver's procfs interface.

### Wake / sleep tools

Both are stdlib-only Python, safe to run from any terminal, and take every
machine-specific value from the environment:

- **`ampere-wake.py`** — sends a WoL magic packet for the server's NIC, then
  polls its gateway until it answers.
  Env: `WAKE_MAC`, `WAKE_GATEWAY`, optional `WAKE_BROADCAST` / `WAKE_UNICAST`.
  Exit: 0 = awake, 2 = timeout, 3 = send/config error.
- **`ampere-sleep.py`** — SSHes into the server and suspends it, secured by a
  dedicated command-restricted SSH key (may only run `sudo systemctl suspend`)
  plus a narrow NOPASSWD sudoers rule. Idempotent: an already-asleep machine
  reports success.
  Env: `SLEEP_SSH_HOST` / `SLEEP_SSH_USER` / `SLEEP_SSH_KEY`, optional
  `WAKE_GATEWAY` (tells "already asleep" from "network broken").

Setting up the restricted key on the target:

1. Generate a keypair; put the public key in the target user's
   `authorized_keys` with a command restriction:
   `command="sudo systemctl suspend",no-port-forwarding,no-X11-forwarding,no-agent-forwarding <key>`
2. Add a sudoers rule (e.g. `/etc/sudoers.d/suspend`):
   `<user> ALL=(root) NOPASSWD: /usr/bin/systemctl suspend`
3. The private key must be readable **only by the user that runs the tool**
   (mode 600, correct owner) — OpenSSH refuses any key it can't read safely.
   If the tool runs inside a container as a non-root user, chown the key to
   that user, not to root.

### Hermes plugin (optional)

`hermes-plugin/wake-inference/` keeps an idle-suspending server reachable for
an AI agent:

- **Auto-wake:** when a model call fails at the transport level (no HTTP
  status = machine asleep), it posts "😴 Trying to wake inference." and runs
  the wake script asynchronously — the agent's retry loop keeps running and
  its backoff lands on the awake server. One wake per sleep episode, no WoL
  spam; a failed wake suppresses retries for 30 min.
- **`/provider-wake`** — wake manually and wait until the server answers.
- **`/provider-sleep`** — suspend the server remotely (uses `ampere-sleep.py`).

Note: `/wake` is a reserved built-in command in Hermes — a plugin command with
that name fails to load the whole plugin, hence the `provider-` prefix.

## The files

| File | What it is |
|---|---|
| `install.sh` | One-shot setup: prompts for the service username, checks prerequisites, installs all units with that username substituted, copies the gateway + whisper scripts, enables services, masks the phantom network-wait failure. |
| `xgm-go.service` | Boots the eGPU. **Critical:** no `After=multi-user.target` — that forms an ordering cycle with the engine units and systemd's cycle breaker *deletes their start jobs*. `Before=` alone is enough. |
| `console-blank.service` | 15 s after boot: ANSI-blank the console, zero the backlight, blank fb0; re-asserts at 45 s. |
| `gateway.py` | The inference gateway (stdlib-only Python): VRAM arbitration between the text and image tenants, every transition verified by `nvidia-smi`. Installed as `~/bin/gateway`. |
| `whisper_server.py` | STT server (faster-whisper, CPU, OpenAI-compatible `:8081`). Installed into `~/Basalt-Ampere/`. |
| `basalt-server.service`, `gateway.service`, `comfyui.service`, `whisper-server.service` | The four engine units. `User=CHANGE_ME` and `%h` placeholders are substituted by `install.sh` (`%h` in a *system* unit would otherwise expand to root's home). |
| `basalt_config.json` | Basalt model config (qwen4 / inkling / gemma / qwen35-2b; `lazy`, `idle-unload: 1800`, per-model KV + context). Copy to `~/Basalt-Ampere/`. |
| `extra_model_paths.yaml` | Points ComfyUI at `~/models/flux3-klein`. Copy to `~/ComfyUI/`. |
| `klein_t2i_api.json` | ComfyUI workflow template the gateway edits per image request. Copy to `~/ComfyUI/workflows/`. |
| `comfysweep.service` | Optional: [ComfySweep](https://github.com/mkamranr/comfysweep) cleans ComfyUI's output dirs on a schedule. `install.sh` sets it up; **dry-run-only by default** — open `http://<host>:8191` (localhost-bound; use an SSH tunnel), run the wizard, preview, then disable dry-run in Settings → Safety. |
| `xgm-idle-watch.sh` + `.service` | Idle-sleep trigger: tails `journalctl -u basalt-server`, arms a countdown on basalt's own idle-unload lines, cancels on load activity, suspends on expiry. Event-driven, no VRAM polling, engine source never patched. |
| `xgm-egpu-sleep.sh` | System-sleep hook: `pre` — stop engines → `xgm-egpu off`; `post` — start `xgm-idle-resume.service` (synchronously — with `--no-block` the job gets dropped in the closing transaction). |
| `xgm-idle-resume.service` | After wake: eGPU on → engines up → pre-warm the default model so the first real request lands on a resident model. Oneshot **without** `RemainAfterExit` (with it, `systemctl start` becomes a no-op and later cycles silently skip it). |
| `ampere-wake.py` | WoL wake tool (see above). |
| `ampere-sleep.py` | SSH suspend tool (see above). |
| `hermes-plugin/wake-inference/` | Optional Hermes agent plugin (see above). |
| `egpu-boot-plan.md` | Full build history: every failure observed, the diagnosis, and the escape hatches. |

## Two rules learned the hard way

1. **Never add `After=multi-user.target` to `xgm-go.service`.** Every engine
   unit is `WantedBy=multi-user.target`; combined with `Before=` it is an
   ordering cycle, and the cycle breaker silently drops the engines.
2. **Don't run anything that holds `/dev/nvidia*` right before eGPU activation**
   (e.g. `nvidia-smi -pm 1` in a boot unit). It races the ACPI eject and wedges
   the write in D-state. `xgm-egpu go --freeze-link` locks clocks itself.

## Safe-by-default shutdown

Every successful `go` arms xgm-egpu's shutdown guard: a reboot/power-off runs
`off` first. Consequence (accepted): after a *cold* power-off with the dock
attached, the EC reads "off" and the 3080 comes up when Linux runs `go` at
boot. Masking `xgm-egpu-active.service` would let firmware remember "on"
across power-offs — at the cost of the boot-with-dock failure mode documented
in xgm-egpu's `docs/RECOVERY.md`. This stack keeps the safe option.

## Fresh install

```bash
git clone https://github.com/bashjs/x13-xgm-inference-stack
cd x13-xgm-inference-stack
./install.sh
sudo reboot
```

`install.sh` prompts for the username the services run as (defaults to your
current user), checks prerequisites, installs everything, and exits with a
clear error if something is missing.

**Prerequisites** (install these first):

```bash
sudo pacman -S --needed base-devel cmake ninja git gcc cuda linux-headers \
    nvidia nvidia-utils nvidia-prime python uv openssh networkmanager
```

Then set up the engines (one-time, ~30 min for the Basalt build):

- **Basalt-Ampere** (text, :8080) — clone, build with cmake (sm_86),
  `uv sync`, copy `basalt_config.json` → `~/Basalt-Ampere/`
- **ComfyUI** (image, :8188) — clone, install the ComfyUI-GGUF node, venv +
  torch cu128, download Klein Q4_K models → `~/models/flux3-klein/`, copy
  `extra_model_paths.yaml` → `~/ComfyUI/` and `klein_t2i_api.json` →
  `~/ComfyUI/workflows/`
- **Whisper** (STT, :8081) — `uv venv ~/whisper-env`, install faster-whisper +
  flask + gunicorn (the server script ships in this repo)
- **Gateway + ComfySweep** — nothing to do; `install.sh` handles both.

Full step-by-step commands for each engine are in `egpu-boot-plan.md`.

**After reboot**, verify:

```bash
journalctl -b | grep -c 'ordering cycle'     # 0
systemctl is-active xgm-go basalt-server gateway comfyui whisper-server comfysweep
xgm-egpu status                              # egpu_enable 1, RTX 3080 on the bus
ss -tln | grep -cE ':(8080|8081|8090|8188)'  # 4
curl -s http://127.0.0.1:8090/status         # gateway up, all engines reported
cat /sys/class/graphics/fb0/blank            # 4 — panel dark
```

## Recovery

`egpu_enable` is persistent EC state. If the machine ever boots with the dock
attached and no GPU shows up: force power off, **unplug the dock**, boot, run
`sudo xgm-egpu off` (it blocks for a long time — let it), reboot. Full
procedure: xgm-egpu `docs/RECOVERY.md` and `egpu-boot-plan.md`.

## License

MIT for the glue in this repo. xgm-egpu is MIT (ItsSkyeYT); Basalt-Ampere
follows its upstream license.