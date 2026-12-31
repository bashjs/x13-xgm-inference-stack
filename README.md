# x13-xgm-inference-stack

Generic template for an ASUS ROG Flow X13-class laptop with an XG Mobile eGPU:
a headless Arch Linux inference server where the eGPU is activated
**automatically at every boot**, engines serve behind one OpenAI-compatible
gateway, and the laptop screen stays **fully dark** — no matter what the
console prints. All user-specific paths are placeholders: `install.sh` prompts
for the username and substitutes it into the unit files as it installs them.

Everything here is glue and documentation around two upstream projects:

- **[xgm-egpu](https://github.com/ItzSkyeYT/xgm-egpu)** — activates the XG
  Mobile port on plain Linux (installed clean, byte-identical to the repo;
  no patches). This repo only adds the boot-activation unit and the
  dark-screen stack.
- **[Basalt-Ampere](https://github.com/dunkman/Basalt-Ampere)** — the text
  inference engine (`:8080`).

## What boots, in order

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

Text version of the same order:

```
xgm-go.service          xgm-egpu go --force-kill   → RTX 3080 live (Gen3 x8, P0)
  ├─ gateway           :8090  OpenAI gateway; owns VRAM arbitration between the
  │    │                      two GPU tenants (loads/unloads models via their APIs,
  │    │                      every transition verified by nvidia-smi):
  │    ├─ basalt-server :8080  text tenant (qwen4 / inkling / gemma / qwen35-2b)
  │    └─ comfyui       :8188  image tenant (FLUX-3 Klein Q4_K)
  └─ whisper (outside arbitration) :8081  STT, faster-whisper medium, CPU —
       always resident, proxied through the gateway, works even mid-generation
xgm-egpu-active (shutdown guard)  runs 'off' before shutdown/reboot
screen-off + console-blank        backlight 0, console blanked, panel DPMS-off
```

The gateway is the single client entry point: name a *model*, it decides which
engine holds VRAM, evicts the other tenant, loads, serves, and hands the card
back. basalt-server is never stopped — the gateway unloads/loads *models* through
its API (`/v1/unload`, `/v1/load`); with `lazy: true` + `idle-unload: 1800`
nothing is resident at boot, the first request pays the load time.

**Model notes:** the big models (qwen4 35B, inkling, gemma) target the 16 GB
eGPU. `qwen35-2b` is the small helper (~3.1 GB) — it also fits the laptop's
**internal RTX 3050 Ti (4 GB)** for when the eGPU is off or unavailable, so a
lightweight model is always reachable without the dock.

## The files

| File | What it is |
|---|---|
| `install.sh` | One-shot setup: prompts for the service username, checks prerequisites, installs all units with that username substituted, copies the gateway + whisper scripts, enables services, masks the phantom network-wait failure. |
| `xgm-go.service` | Boots the eGPU. **Critical:** no `After=multi-user.target` — that forms an ordering cycle with the engine units and systemd's cycle breaker *deletes their start jobs* (red `[SKIP]` lines at boot). `Before=` alone is enough. |
| `console-blank.service` | 15 s after boot: ANSI-blank the console, zero the backlight, blank fb0; re-asserts at 45 s. Keeps the panel dark regardless of late console writes. |
| `gateway.py` | The inference gateway (stdlib-only Python): client picks a *model*, the gateway decides which engine holds VRAM, evicts the other tenant, verifies with `nvidia-smi`, serves, hands it back. `install.sh` places it as `~/bin/gateway`. |
| `whisper_server.py` | The STT server (faster-whisper, CPU, OpenAI-compatible `:8081`). `install.sh` places it in `~/Basalt-Ampere/`. |
| `basalt-server.service`, `gateway.service`, `comfyui.service`, `whisper-server.service` | The four engine units. `User=CHANGE_ME` and `%h` (home-dir placeholders) are both substituted by `install.sh` — note `%h` in a *system* unit would otherwise expand to root's home, so it must be replaced at install time, not left to systemd. |
| `basalt_config.json` | The live Basalt model config (qwen4 / inkling / gemma / qwen35-2b; `lazy`, `idle-unload`, per-model KV + context). Copy to `~/Basalt-Ampere/`. |
| `extra_model_paths.yaml` | Points ComfyUI at `~/models/flux3-klein` (unet / text_encoders / vae). Copy to `~/ComfyUI/`. |
| `klein_t2i_api.json` | The ComfyUI workflow template the gateway edits per image request. Copy to `~/ComfyUI/workflows/`. |
| `comfysweep.service` | Optional: [ComfySweep](https://github.com/mkamranr/comfysweep) cleans ComfyUI's `output/`/`input/`/`temp/` on a schedule (ComfyUI never deletes anything itself). `install.sh` clones the repo + venv, installs this unit, and enables it. **Dry-run-only by default** — open `http://<host>:8191`, run the wizard, preview, then disable dry-run in Settings → Safety. Binds to localhost; reach it via SSH tunnel or a reverse proxy. |
| `xgm-idle-watch.sh` | The idle-sleep trigger: tails `journalctl -u basalt-server`, arms a countdown on basalt's own `model unloads after N s idle` (startup) and `model unloaded after N s idle` (timer fired) lines, cancels on any load activity, and `systemctl suspend`s after N×2 seconds of idle. No VRAM polling; matches only lines basalt already prints — the engine source is never patched. |
| `xgm-idle-watch.service` | Runs the watcher (oneshot loop, `Restart=on-failure`). |
| `xgm-egpu-sleep.sh` | System-sleep hook: `pre` — stops the four engines, then `xgm-egpu off` (the eGPU must leave the bus first or suspend wedges the GPU: Xid 154, needs a dock power-cycle); `post` — starts `xgm-idle-resume.service` with `--no-block` so the resume path stays fast. |
| `xgm-idle-resume.service` | After wake: `xgm-egpu go`, wait for the driver to settle, restart the four engines, then pre-warm the default model with a tiny request so the first real request lands on a resident model. The watcher's journal tail sees the engines' startup lines and re-arms the countdown, so a woken machine that stays unused sleeps again. |
| `ampere-wake.py` | Deterministic wake tool: sends a Wake-on-LAN magic packet for the server's NIC, then polls its OpenAI-compatible gateway until it answers. Stdlib only. All machine-specific values come from the environment (`WAKE_MAC`, `WAKE_GATEWAY`, optional `WAKE_BROADCAST`/`WAKE_UNICAST`) — nothing hardcoded. Exit 0 = awake, 2 = timeout, 3 = send/config error. |
| `ampere-sleep.py` | Deterministic sleep tool: SSHes into the server and suspends it, secured by a dedicated command-restricted SSH key + narrow NOPASSWD sudoers rule. Connection details from the environment (`SLEEP_SSH_HOST`/`USER`/`KEY`, optional `WAKE_GATEWAY` to tell "already asleep" from "network broken"). Idempotent: reports "already asleep" as success. |
| `hermes-plugin/wake-inference/` | Optional Hermes agent plugin: auto-wakes the server when a model call fails at the transport level (machine asleep), and registers `/provider-wake` + `/provider-sleep` slash commands. Paths and all machine-specific values come from the environment — nothing hardcoded. |
| `egpu-boot-plan.md` | Full build history: every failure observed (ordering cycles, the ACPI-eject wedge, the screen re-lighting), the diagnosis, and the RECOVERY.md escape hatches. |

## Two rules learned the hard way

1. **Never add `After=multi-user.target` to `xgm-go.service`.** Every engine
   unit is `WantedBy=multi-user.target`; combined with `Before=` it is an
   ordering cycle, and the cycle breaker silently drops the engines.
2. **Don't run anything that holds `/dev/nvidia*` right before the eGPU
   activation** (e.g. `nvidia-smi -pm 1` in a boot unit). It races the ACPI
   eject and wedges the write in D-state. `xgm-egpu go --freeze-link` locks
   clocks itself.

## Safe-by-default shutdown

Every successful `go` arms xgm-egpu's shutdown guard: a reboot/power-off runs
`off` first. Consequence (accepted): after a *cold* power-off with the dock
attached, the EC reads "off" and the 3080 comes up when Linux runs `go` at
boot. Masking `xgm-egpu-active.service` would let firmware remember "on"
across power-offs — at the cost of the boot-with-dock failure mode documented
in xgm-egpu's `docs/RECOVERY.md`. This stack keeps the safe option.

## Fresh install

One script does everything:

```bash
git clone https://github.com/bashjs/x13-xgm-inference-stack
cd x13-xgm-inference-stack
./install.sh
sudo reboot
```

`install.sh` prompts for the username the services should run as (defaults to
your current user), checks prerequisites, installs the systemd units with that
username substituted, sets up the dark-screen stack, copies the gateway script,
enables all services, and masks the phantom network-wait failure. It exits
with a clear error if anything is missing (xgm-egpu, Basalt-Ampere build,
ComfyUI + models, whisper venv, `basalt_config.json`).

**Prerequisites** (install these first):

```bash
sudo pacman -S --needed base-devel cmake ninja git gcc cuda linux-headers \
    nvidia nvidia-utils nvidia-prime python uv openssh networkmanager
```

Then set up the four engines (one-time, ~30 min for the Basalt build):

- **4a. Basalt-Ampere** (text engine :8080) — clone, build with cmake (sm_86),
  `uv sync`, copy this repo's `basalt_config.json` → `~/Basalt-Ampere/`
- **4b. ComfyUI** (image engine :8188) — clone, install ComfyUI-GGUF node,
  venv + torch cu128, download Klein Q4_K models → `~/models/flux3-klein/`,
  copy this repo's `extra_model_paths.yaml` → `~/ComfyUI/` and
  `klein_t2i_api.json` → `~/ComfyUI/workflows/`
- **4c. Whisper** (STT :8081) — `uv venv ~/whisper-env`, install
  faster-whisper + flask + gunicorn (the server script ships in this repo)
- **4d. Gateway** — nothing to do: `install.sh` copies `gateway.py` →
  `~/bin/gateway` and `whisper_server.py` → `~/Basalt-Ampere/`
- **4e. ComfySweep** (optional cleaner) — nothing to do: `install.sh` clones
  [ComfySweep](https://github.com/mkamranr/comfysweep) → `~/comfysweep`, builds
  its venv, installs `comfysweep.service`, and enables it. After reboot, open
  `http://<host>:8191` (or `ssh -L 8191:127.0.0.1:8191 <user>@<host>` →
  `http://localhost:8191`), run the wizard, **preview**, then disable
  Dry-run-only in Settings → Safety when satisfied. It's dry-run by default,
  so nothing is deleted until you say so.

Full step-by-step commands for each engine are in `egpu-boot-plan.md`.

**After reboot**, verify:

```bash
journalctl -b | grep -c 'ordering cycle'     # 0
systemctl is-active xgm-go basalt-server gateway comfyui whisper-server comfysweep
xgm-egpu status                              # egpu_enable 1, RTX 3080 on the bus
ss -tln | grep -cE ':(8080|8081|8090|8188)'  # 4
curl -s http://127.0.0.1:8090/status         # gateway up, all engines reported
curl -s http://127.0.0.1:8191/api/ping       # ComfySweep up (optional)
cat /sys/class/graphics/fb0/blank            # 4 — panel dark
```

## Idle sleep (suspend + WoL wake)

The machine sleeps when it has been idle, and wakes over LAN (WoL) in seconds:

```
basalt journal event (idle-unload fired, or startup with lazy:true)
  → xgm-idle-watch arms a countdown of N×2 s   (N = the idle-unload timer)
  → any model activity cancels the countdown
  → countdown expiry: systemctl suspend
      sleep hook (pre): stop engines → xgm-egpu off   ← eGPU must leave the
        bus first; suspend-with-eGPU-on wedges it (Xid 154, dock power-cycle)
  → machine sleeps; WoL (dock NIC, MAC reserved in DHCP) wakes it in <5 s
  → xgm-idle-resume.service: xgm-egpu go → settle → restart engines
  → watcher re-arms from the engines' startup lines
```

Why off-first works: with the eGPU removed from the bus, the internal GPU takes
over and suspend/resume is clean (zero NVRM errors); re-activating the dock
after wake brings the 3080 back without a power-cycle. WoL from *full power-off*
does **not** work on this firmware (no S5-wake option), hence idle-suspend
rather than shutdown.

Wake it remotely with a magic packet for the dock NIC's MAC on port 9
(broadcast, or unicast to the reserved DHCP address). The `ampere-wake.py`
tool in this repo does exactly that — it reads the MAC and gateway URL from
the environment, sends the packet, and polls until the server answers. For
manual control from an agent, the optional `hermes-plugin/wake-inference/`
plugin registers `/provider-wake` and `/provider-sleep` commands; both the
wake and sleep tools take every machine-specific value from the environment,
so nothing here is tied to one deployment.

**Driver requirement:** with `NVreg_PreserveVideoMemoryAllocations` set (the
mode this driver ships), s2idle refuses a plain PCI suspend — the internal
NVIDIA GPU answers `nv_pmops_suspend` with -5 and the whole suspend aborts ~1 s
after entry. The suspend must go through the driver's procfs interface:
`systemctl enable nvidia-suspend.service nvidia-resume.service` (the package's
`nvidia-sleep.sh` wrappers). `install.sh` enables both.

## Recovery

`egpu_enable` is persistent EC state. If the machine ever boots with the dock
attached and no GPU shows up: force power off, **unplug the dock**, boot, run
`sudo xgm-egpu off` (it blocks for a long time — let it), reboot. Full
procedure: xgm-egpu `docs/RECOVERY.md` and `egpu-boot-plan.md`.

## License

MIT for the glue in this repo. xgm-egpu is MIT (ItsSkyeYT); Basalt-Ampere
follows its upstream license.