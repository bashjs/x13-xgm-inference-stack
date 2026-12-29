#!/usr/bin/env python3
"""gateway — unified inference gateway for the Flow X13 box.

Engines (internals; two contend for the GPU, one does not):
  basalt    :8080   text models      qwen4, inkling, gemma, qwen35-2b   ← GPU tenant
  comfyui   :8188   image model      flux3-klein-q4k-uncensored        ← GPU tenant
  whisper   :8081   speech-to-text   faster-whisper medium             ← CPU only,
                   always resident: no VRAM, never swapped, proxied through
                   unconditionally (works even while ComfyUI holds the card)

Clients speak OpenAI and name a *model*; the gateway decides which engine holds VRAM,
evicts the other tenant, verifies with nvidia-smi, serves, and hands it back.

  POST /v1/chat/completions    {"model": "qwen4", ...}          streaming passthrough
  POST /v1/images/generations  {"prompt": "...", "size": "1024x1024"}
                               add {"image": "<filename in ComfyUI input/>",
                                    "instruction": "replace the teal top with ..."} to EDIT
  POST /v1/audio/transcriptions (multipart) → whisper engine
  GET  /v1/models              every model, with modality + resident flag
  GET  /status                gateway internals: tenant, VRAM, queue, error log

State machine: tenant ∈ {basalt, comfy}. Transitions are measured by nvidia-smi,
never trusted from a response body. One GPU request in flight at a time.
"""

import base64
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------- configuration
#
# All paths are derived from the user's home directory (or env overrides), so
# the gateway runs for anyone without edits. Override any of them via environment:
#   COMFY_HOME      ComfyUI checkout (default: ~/ComfyUI)
#   GATEWAY_LOG     log file        (default: ~/gateway.log)

BASALT = "http://127.0.0.1:8080"
COMFY = "http://127.0.0.1:8188"
WHISPER = "http://127.0.0.1:8081"

COMFY_HOME = os.environ.get("COMFY_HOME", os.path.expanduser("~/ComfyUI"))
WORKFLOW = os.path.join(COMFY_HOME, "workflows", "klein_t2i_api.json")
COMFY_INPUT = os.path.join(COMFY_HOME, "input")   # LoadImage reads from here
UNET_NAME = "FLUX-3-Image-Klein-AD-Q4_K.gguf"
CLIP_NAME = "Qwen3-VL-4B-Instruct-Uncensored-AD-Q4_K.gguf"
VAE_NAME = "ae.safetensors"
IMAGE_MODEL_ID = "flux3-klein-q4k-uncensored"
UNET_FILE = "FLUX-3-Image-Klein-AD-Q4_K.gguf"

# Fallback text-model set, used only until Basalt's /v1/models answers (the
# gateway may start before the engine). refresh_text_models() replaces it with
# the live list, so this set can never drift from basalt_config.json again.
TEXT_MODELS = {"qwen4", "inkling", "gemma", "qwen35-2b"}


def refresh_text_models():
    """Pull the live text-model list from Basalt. Returns True on success.

    Call at startup and lazily from handle_models() when Basalt was unreachable
    at boot. On any failure the fallback set stays in place."""
    global TEXT_MODELS
    try:
        upstream = request_json(BASALT + "/v1/models", None, 10).get("data", [])
        ids = {e.get("id") for e in upstream if e.get("id")}
    except Exception:
        return False
    if not ids:
        return False
    if ids != TEXT_MODELS:
        log("  text models synced from Basalt: %s" % ", ".join(sorted(ids)))
    TEXT_MODELS = ids
    return True

# MiB thresholds measured on this box: Basalt resident ≈ 15.4 GB, Comfy ≈ 10.4 GB,
# idle card ≈ 300 MiB (driver + desktop-less baseline).
VRAM_TENANT_MAX = {
    "basalt": 2500,   # above this → Basalt is resident
    "comfy": 6000,    # with Basalt already out, anything under this means Comfy released
}

PORT = int(os.environ.get("GATEWAY_PORT", "8090"))
LOG_PATH = os.environ.get("GATEWAY_LOG", os.path.expanduser("~/gateway.log"))

# Engines that contend for VRAM. Whisper is deliberately absent: it runs on CPU,
# stays resident forever and needs no tenant arbitration.
GPU_ENGINES = ("basalt", "comfyui")

# ------------------------------------------------------------------ gateway state

_lock = threading.Lock()          # one GPU request at a time
_state = {
    "tenant": "unknown",          # basalt | comfy | unknown
    "loaded_model": None,         # which text model Basalt holds
    "since": None,                # tenant start epoch
    "requests": 0,
    "swaps": 0,
    "last_image": None,
    "errors": [],                 # ring of last 20
}


def log(msg):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG_PATH, "a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def note_error(where, err):
    _state["errors"].append({"at": time.time(), "where": where, "error": str(err)[:500]})
    del _state["errors"][:-20]


# ------------------------------------------------------------- low-level HTTP

def request(url, data=None, timeout=900, method=None, headers=None):
    body = None
    if isinstance(data, (dict, list)):
        body = json.dumps(data).encode()
    elif isinstance(data, bytes):
        body = data
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, method=method or ("POST" if body is not None else "GET"),
                                 headers=hdrs)
    return urllib.request.urlopen(req, timeout=timeout)


def request_json(url, data=None, timeout=900):
    try:
        with request(url, data, timeout) as resp:
            raw = resp.read()
            return json.loads(raw or b"{}")
    except Exception:
        return {}


# --------------------------------------------------------------- measurement

def vram_mib():
    """Used VRAM on GPU 0 in MiB — the source of truth for tenant state."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10).stdout.strip().splitlines()
        return int(out[0]) if out else -1
    except Exception:
        return -1


def wait_vram_under(limit_mib, timeout=90):
    deadline = time.time() + timeout
    last = vram_mib()
    while time.time() < deadline:
        last = vram_mib()
        if 0 <= last <= limit_mib:
            return last
        time.sleep(2)
    return last


def wait_basalt_loaded(timeout=300):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with request(BASALT + "/health", None, 15) as resp:
                if json.loads(resp.read() or b"{}").get("loaded"):
                    return True
        except Exception:
            pass
        time.sleep(2)
    return False


# ------------------------------------------------------------ tenant control

def evict_basalt(timeout=120):
    """Unload the text model and verify VRAM actually dropped.

    The wait budget is generous on purpose: a stale ComfyUI prompt can hold ~4.5 GB
    while Basalt unloads, so measuring '≤2500 MiB' takes longer than the unload itself.
    """
    # Ask Basalt what is actually loaded — the cached name goes stale when a
    # tier force-load or a direct :8080 call changes residency.
    model = _state.get("loaded_model") or "qwen4"
    try:
        with request(BASALT + "/health", None, 15) as resp:
            health = json.loads(resp.read() or b"{}")
        if health.get("loaded") and health.get("model"):
            model = health["model"]
    except Exception:
        pass
    try:
        request_json(BASALT + "/v1/unload", {"model": model})
    except Exception as exc:
        log("  evict_basalt call failed: %s" % exc)
    seen = wait_vram_under(VRAM_TENANT_MAX["basalt"], timeout)
    if seen > VRAM_TENANT_MAX["basalt"]:
        log("  WARN Basalt still holds %d MiB after unload" % seen)
    return seen


def evict_comfy():
    """Release ComfyUI's resident weights and verify."""
    try:
        request_json(COMFY + "/api/free", {"unload_models": True, "free_memory": True})
    except Exception as exc:
        log("  comfy /free failed: %s" % exc)
    return wait_vram_under(VRAM_TENANT_MAX["comfy"], 45)


def acquire_basalt(model):
    """Make Basalt the tenant. Frees Comfy first — fail-safe ordering."""
    if _state["tenant"] == "basalt":
        try:
            with request(BASALT + "/health", None, 15) as resp:
                health = json.loads(resp.read() or b"{}")
            if health.get("loaded"):
                return True
        except Exception:
            pass

    log("  acquire_basalt(%s): evicting comfy (VRAM %d MiB)" % (model, vram_mib()))
    evict_comfy()

    started = time.time()
    last_error = None
    for attempt in (1, 2):
        try:
            request_json(BASALT + "/v1/load", {"model": model}, timeout=300)
            if wait_basalt_loaded(300):
                _state.update(tenant="basalt", since=time.time(), loaded_model=model)
                log("  OK basalt(%s) ready in %.1fs, VRAM %d MiB" % (model, time.time() - started, vram_mib()))
                return True
            last_error = "health never reported loaded"
        except Exception as exc:
            last_error = str(exc)
        log("  acquire attempt %d failed (%s); evicting comfy and retrying" % (attempt, last_error))
        evict_comfy()

    note_error("acquire_basalt", last_error)
    return False


def acquire_comfy():
    """Make ComfyUI the tenant: free BOTH sides, then verify by measurement.

    Order matters: evicting Basalt first and *then* waiting for VRAM ≤2500 MiB stalls
    whenever a previous Comfy prompt still holds ~4.5 GB — the wait times out at 60 s
    while nothing is actually wrong. Free Comfy first (it is what usually lingers),
    then Basalt, with a 120 s budget.
    """
    seen = vram_mib()
    if _state["tenant"] == "comfy" and seen <= VRAM_TENANT_MAX["basalt"]:
        return True
    log("  acquire_comfy: freeing comfy, then basalt (VRAM %d MiB)" % seen)
    evict_comfy()
    evict_basalt(timeout=120)
    _state.update(tenant="comfy", since=time.time())
    ok = vram_mib() <= VRAM_TENANT_MAX["basalt"]
    if not ok:
        note_error("acquire_comfy", "VRAM still high after eviction (%d MiB)" % vram_mib())
    return ok


# -------------------------------------------------------------- image engine

def edit_workflow(image_name, instruction):
    """Klein image-edit graph: LoadImage → ReferenceMultiLatent → KSampler.

    Same weights and sampler settings as t2i; the reference latent is what carries
    the source picture. Node numbering matches ComfyUI's own Klein edit template.
    """
    return {
        "1":  {"class_type": "UnetLoaderGGUF", "inputs": {"unet_name": UNET_NAME}},
        "2":  {"class_type": "CLIPLoaderGGUF", "inputs": {"clip_name": CLIP_NAME, "type": "flux3"}},
        "3":  {"class_type": "VAELoader", "inputs": {"vae_name": VAE_NAME}},
        "11": {"class_type": "LoadImage", "inputs": {"image": image_name, "upload": "image"}},
        "4":  {"class_type": "CLIPTextEncode",
               "inputs": {"text": instruction, "clip": ["2", 0]}},
        "32": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["4", 0]}},
        # ReferenceMultiLatent takes a DynamicCombo 'resolution' and *outputs* the
        # empty latent (first reference latent × 0.0) — no separate EmptyLatentImage.
        # DynamicCombo in API JSON is flattened: the option key, then its
        # sub-inputs as dotted keys (resolution.megapixels), per ComfyUI's own template.
        "17": {"class_type": "ReferenceMultiLatent",
               "inputs": {"resolution": "resize", "resolution.megapixels": 1.0,
                          "positive": ["4", 0], "negative": ["32", 0],
                          "vae": ["3", 0], "images.image0": ["11", 0]}},
        "6":  {"class_type": "KSampler",
               "inputs": {"seed": random.randrange(2 ** 31), "steps": 16, "cfg": 1.0,
                          "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0,
                          "model": ["1", 0], "positive": ["17", 0], "negative": ["17", 1],
                          "latent_image": ["17", 2]}},
        "8":  {"class_type": "VAEDecode", "inputs": {"samples": ["6", 0], "vae": ["3", 0]}},
        "9":  {"class_type": "SaveImage", "inputs": {"filename_prefix": "klein_edit",
                                                      "images": ["8", 0]}},
    }


def upload_to_comfy(path, name=None):
    """Copy a local file into ComfyUI's input dir so LoadImage can see it.

    Accepts either an absolute path or a bare filename already sitting in
    COMFY_INPUT (the common case: Hermes uploads via /api/upload/image first).
    """
    import shutil
    os.makedirs(COMFY_INPUT, exist_ok=True)
    if not os.path.isabs(path):
        candidate = os.path.join(COMFY_INPUT, path)
        if os.path.exists(candidate):
            return os.path.basename(candidate)   # already there — nothing to copy
    name = name or os.path.basename(path)
    dest = os.path.join(COMFY_INPUT, name)
    if os.path.abspath(path) != os.path.abspath(dest):
        shutil.copyfile(path, dest)
    return name


def generate_image(prompt, size="1024x1024", steps=16, seed=None, negative="", prefix="gateway",
                   image=None, instruction=None):
    parts = re.split(r"[x×]", str(size)) if ("x" in str(size) or "×" in str(size)) else []
    width, height = (int(parts[0]), int(parts[1])) if len(parts) == 2 and parts[0].isdigit() else (1024, 1024)

    editing = bool(image)
    if editing:
        workflow = edit_workflow(upload_to_comfy(image), instruction or prompt)
        workflow["6"]["inputs"]["steps"] = int(steps) if steps else 16
        if isinstance(seed, int):
            workflow["6"]["inputs"]["seed"] = seed
    else:
        workflow = json.load(open(WORKFLOW))
        workflow["4"]["inputs"]["text"] = prompt
        workflow["7"]["inputs"]["text"] = negative or ""
        workflow["5"]["inputs"]["width"], workflow["5"]["inputs"]["height"] = width, height
        if steps:
            workflow["6"]["inputs"]["steps"] = int(steps)
        workflow["6"]["inputs"]["seed"] = int(seed) if isinstance(seed, int) else random.randrange(2 ** 31)

    prompt_id = request_json(COMFY + "/api/prompt", {"prompt": workflow}).get("prompt_id")
    if not prompt_id:
        raise RuntimeError("ComfyUI rejected the prompt (check /gateway.log)")

    filename, error = None, None
    deadline = time.time() + 900
    while time.time() < deadline:
        history = request_json(COMFY + "/api/history/%s" % prompt_id)
        if prompt_id in history:
            status = history[prompt_id].get("status", {})
            if status.get("status_str") == "success":
                images = history[prompt_id].get("outputs", {}).get("9", {}).get("images") or []
                filename = images[0]["filename"] if images else None
                break
            for message in status.get("messages", []):
                if message and message[0] == "execution_error":
                    error = "node %s: %s" % (message[1].get("node_id"), str(message[1].get("exception_message"))[:400])
        time.sleep(3)

    if not filename:
        evict_comfy()   # never leave Comfy holding VRAM after a failure
        raise RuntimeError(error or "generation timed out (%s)" % prompt_id)

    url = "%s/api/view?filename=%s&type=output&subfolder=" % (COMFY, urllib.parse.quote(filename))
    with request(url, None, 300) as resp:
        return resp.read(), {"prompt_id": prompt_id, "width": width, "height": height, "steps": steps}


def handle_images(body):
    prompt = body.get("prompt") or body.get("instruction") or ""
    if not prompt.strip() and not body.get("image"):
        raise ValueError("'prompt' is required")

    # Remember who held VRAM before we took it. Ask Basalt directly: the gateway's
    # cached tenant may be stale (a direct :8080 call can reload qwen4 behind our back).
    restore_model = None
    try:
        with request(BASALT + "/health", None, 15) as resp:
            health = json.loads(resp.read() or b"{}")
        if health.get("loaded"):
            restore_model = health.get("model") or _state.get("loaded_model") or "qwen4"
    except Exception:
        pass
    acquire_comfy()
    count = max(1, min(int(body.get("n") or 1), 8))
    seed = body.get("seed") if isinstance(body.get("seed"), int) else None
    images, meta = [], []
    started = time.time()

    image = body.get("image")            # filename in ComfyUI input/, or a local path
    instruction = body.get("instruction") or prompt
    for index in range(count):
        text = prompt if count == 1 else "%s (variant %d)" % (prompt, index + 1)
        png, info = generate_image(
            text, body.get("size", "1024x1024"), body.get("steps", 16),
            seed + index if seed is not None else None,
            body.get("negative_prompt", ""),
            image=image, instruction=instruction)
        images.append({"b64_json": base64.b64encode(png).decode()})
        meta.append(dict(info, bytes=len(png)))

    _state["last_image"] = {"at": time.time(), "prompt": prompt[:120], "n": count}

    # Hand VRAM back to the text tenant. Without this, a client that calls
    # /v1/images/generations directly leaves ComfyUI holding ~10 GB and the next chat
    # request dies with "the image encoder warm-up: out of device memory".
    # Opt out per-request with {"restore": false} when drawing several in a row.
    restored = None
    if body.get("restore", True) and restore_model:
        try:
            restored = acquire_basalt(restore_model)
        except Exception as exc:
            note_error("post-image restore", exc)
            log("  WARN could not restore basalt(%s): %s" % (restore_model, exc))

    return {
        "created": int(started),
        "timings": {"seconds": round(time.time() - started)},
        "data": images,
        "_gateway": meta,
        "_restored_model": restore_model if restored else None,
    }


# --------------------------------------------------------------- text engine

CAPTION_SYSTEM = (
    "You convert an image request into a prompt for FLUX.3 Klein, which is tuned for English.\n"
    "Rules: write in ENGLISH only — translate the request if it is in another language.\n"
    "Max 60 words. Describe subject, setting, style, lighting and composition.\n"
    "Output only the prompt itself: no quotes, no preamble, no explanation.")


def _caption_for(text, model="qwen4"):
    """Ask the LLM for an English caption (Klein's encoder is English-tuned).

    Basalt must be resident here: acquire it explicitly instead of hoping. If
    ComfyUI holds VRAM at this point the load would fail and we would silently
    feed the raw request through to Klein.
    """
    if not acquire_basalt(model):
        raise RuntimeError("caption step: Basalt did not become ready")
    response = request_json(BASALT + "/v1/chat/completions", {
        "model": model,
        "messages": [{"role": "system", "content": CAPTION_SYSTEM},
                     {"role": "user", "content": text}],
        "max_tokens": 140, "reasoning_effort": "none"})
    if not response.get("choices"):
        raise RuntimeError("caption step: empty completion (%s)" % json.dumps(response)[:200])
    caption = ((response["choices"][0].get("message") or {}).get("content") or text).strip()[:400]
    return re.sub(r'^["\'`*]+|["\'`*]+$|^prompt:\s*', "", caption, flags=re.I).strip()


def _drain_stream(resp):
    """Collect an SSE response body into plain bytes (for want_image flattening)."""
    chunks = []
    try:
        while True:
            chunk = resp.read(8192)
            if not chunk:
                break
            chunks.append(chunk)
    except Exception:
        pass
    return b"".join(chunks)


def _last_user_text(body):
    for message in reversed(body.get("messages") or []):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):   # multimodal blocks
            parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
            if any(parts):
                return " ".join(p for p in parts if p)
    return ""


def handle_chat(body_bytes):
    body = json.loads(body_bytes or b"{}") if isinstance(body_bytes, bytes) else (body_bytes or {})
    model = body.get("model") or _state.get("loaded_model") or "qwen4"

    # Convenience: one chat call may also ask for an image. The LLM answers first
    # (it is the resident tenant), then the gateway flips to ComfyUI and returns text +
    # image in a single OpenAI-shaped reply, so clients need only this endpoint.
    if body.pop("want_image", False):
        request_text = _last_user_text(body)
        caption = _caption_for(request_text or "", model) if request_text else ""
        result = handle_images({"prompt": caption or request_text,
                                **{k: body[k] for k in ("size", "steps", "seed", "negative_prompt") if k in body}})
        content = []
        # The reply text is generated after the image, so Basalt is re-acquired here.
        reply = _chat_inner(body, model=model)
        if isinstance(reply, tuple):          # streaming body — flatten to its JSON form
            reply = json.loads(_drain_stream(reply[2]))
        text_reply = (((reply.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        if text_reply:
            content.append({"type": "text", "text": text_reply})
        for image in result["data"]:
            content.append({"type": "image_url",
                            "image_url": {"url": "data:image/png;base64," + image["b64_json"]}})
        return {"id": "chatcmpl-gateway-%d" % int(time.time()), "object": "chat.completion",
                "created": int(time.time()), "model": model, "_caption": caption,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                             "finish_reason": "stop"}],
                "usage": result.get("timings"), "_gateway": result.get("_gateway")}

    return _chat_inner(body, model=model)


def _chat_inner(body, model=None):
    """Plain chat turn: acquire the text tenant, forward. JSON dict or stream tuple."""
    model = model or body.get("model") or _state.get("loaded_model") or "qwen4"
    if not acquire_basalt(model):
        raise RuntimeError("Basalt did not become ready: %s" % (_state["errors"][-1:] or ["unknown"]))

    _state["requests"] += 1
    if body.get("stream"):
        req = urllib.request.Request(BASALT + "/v1/chat/completions", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        resp = urllib.request.urlopen(req, timeout=1800)
        return ("stream", dict(resp.headers), resp)

    with request(BASALT + "/v1/chat/completions", body, 1800) as resp:
        return json.loads(resp.read() or b"{}")


def handle_ask(body):
    """Convenience: plain text in, optionally an image out (caption → generate)."""
    text = (body.get("text") or "").strip()
    if not text and body.get("want_image"):
        raise ValueError("'text' is required")

    if not body.get("want_image"):
        payload = {"model": body.get("model", "qwen4"),
                   "messages": [{"role": "user", "content": text}]}
        for key in ("max_tokens", "reasoning_effort", "temperature", "system"):
            if key in body:
                payload[key] = body[key]
        return handle_chat(json.dumps(payload).encode())

    caption = _caption_for(text)

    result = handle_images({"prompt": caption, **{key: body[key] for key in ("size", "steps", "seed", "n", "negative_prompt") if key in body}})
    result["_caption"] = caption
    result["_request"] = text
    return result


# ---------------------------------------------------------------- speech engine

def handle_transcription(raw, content_type):
    """Proxy multipart/form-data to the whisper engine untouched.

    No tenant arbitration and no gateway lock: Whisper lives on CPU with ~300 MiB of
    RAM and is always available, so a transcription may arrive while ComfyUI holds
    VRAM or even mid-generation. It is dispatched outside _lock for that reason.
    """
    url = WHISPER + "/v1/audio/transcriptions"
    req = urllib.request.Request(url, data=raw, method="POST", headers={"Content-Type": content_type})
    with urllib.request.urlopen(req, timeout=600) as resp:
        return json.loads(resp.read() or b"{}")


# ------------------------------------------------------------------ model list

def handle_models():
    resident = _state["tenant"]
    loaded_model = _state.get("loaded_model")
    data = []
    try:
        upstream = request_json(BASALT + "/v1/models").get("data", [])
    except Exception:
        upstream = []
    if upstream:
        refresh_text_models()   # keep the filter in sync if Basalt came up after we did

    for entry in upstream:
        model_id = entry.get("id")
        if model_id not in TEXT_MODELS:
            continue
        data.append({**entry, "object": "model", "modality": "text", "engine": "basalt",
                     "resident": resident == "basalt" and loaded_model == model_id})

    data.append({"id": IMAGE_MODEL_ID, "object": "model", "created": 0, "owned_by": "comfyui",
                 "modality": "image", "engine": "comfyui", "root": UNET_FILE,
                 "context_length": None, "resident": resident == "comfy"})
    return {"object": "list", "data": data}


# --------------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "gateway/1.0"

    def log_message(self, *args):  # quieter than stderr spam
        pass

    def send_json(self, code, payload):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_stream(self, headers, resp):
        self.send_response(200)
        for key in ("Content-Type", "Transfer-Encoding", "Cache-Control", "Connection"):
            if key in headers:
                self.send_header(key, headers[key])
        self.end_headers()
        try:
            while True:
                chunk = resp.read(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except Exception:
            pass

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")
        with _lock:
            try:
                if path in ("/status", "/health"):
                    engines = {}
                    for name, url, probe in (("basalt", BASALT, "/health"),
                                             ("comfyui", COMFY, "/api/system_stats"),
                                             ("whisper", WHISPER, "/health")):
                        try:
                            with request(url + probe, None, 8) as resp:
                                json.loads(resp.read() or b"{}")
                            engines[name] = {"url": url, "up": True,
                                             "resident": _state["tenant"] == ("basalt" if name == "basalt" else "comfy"),
                                             "gpu": name != "whisper"}
                        except Exception as exc:
                            engines[name] = {"url": url, "up": False, "error": str(exc)[:120],
                                             "resident": False, "gpu": name != "whisper"}
                    return self.send_json(200, {**_state, "vram_mib": vram_mib(), "engines": engines,
                                                "note": "whisper is CPU-only and always resident"})
                if path == "/v1/models":
                    return self.send_json(200, handle_models())
            except Exception as exc:
                note_error("GET %s" % path, exc)
                log("ERROR GET %s: %s\n%s" % (path, exc, traceback.format_exc()[-600:]))
        return self.send_json(404, {"error": {"message": "no route %s" % path}})

    def do_POST(self):
        raw = self.read_body()
        path = self.path.split("?")[0].rstrip("/")

        # Whisper: CPU engine, always resident — dispatched before the GPU lock so a
        # transcription never queues behind an image generation.
        if path == "/v1/audio/transcriptions":
            try:
                return self.send_json(200, handle_transcription(raw, self.headers.get("Content-Type", "")))
            except Exception as exc:
                note_error("POST /v1/audio/transcriptions", exc)
                log("ERROR transcription: %s\n%s" % (exc, traceback.format_exc()[-600:]))
                return self.send_json(502, {"error": {"message": str(exc)}})

        with _lock:
            try:
                if path == "/v1/chat/completions":
                    result = handle_chat(raw)
                    # Streaming passes through untouched; everything else is JSON.
                    return self.send_stream(*result[1:]) if isinstance(result, tuple) else self.send_json(200, result)

                if path in ("/v1/images/generations", "/images/generations"):
                    body = json.loads(raw or b"{}")
                    return self.send_json(200, handle_images(body))

                if path in ("/ask", "/v1/ask"):
                    return self.send_json(200, handle_ask(json.loads(raw or b"{}")))
            except Exception as exc:
                note_error("POST %s" % path, exc)
                log("ERROR POST %s: %s\n%s" % (path, exc, traceback.format_exc()[-900:]))
                return self.send_json(502, {"error": {"message": "%s: %s" % (type(exc).__name__, exc), "log": LOG_PATH}})
        return self.send_json(404, {"error": {"message": "no route %s" % path}})


def _reap_stale_gateways():
    """Kill any other gateway instance holding the port (e.g. a detached manual start).

    Two instances means one of them crash-loops on EADDRINUSE forever while systemd
    restarts it every 5 s, and whichever won the bind silently owns all traffic.
    """
    try:
        out = subprocess.run(["ss", "-tlnp", "sport = :%d" % PORT],
                             capture_output=True, text=True, timeout=10).stdout
        pids = set(re.findall(r"pid=(\d+)", out)) - {str(os.getpid())}
    except Exception:
        return
    for pid in pids:
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as fh:
                cmdline = fh.read().decode(errors="replace")
        except OSError:
            continue
        if "gateway" not in cmdline:
            continue
        log("  reaping stale gateway instance pid %s (%s)" % (pid, cmdline[:80]))
        try:
            os.kill(int(pid), 15)
        except OSError:
            pass
    if pids:
        time.sleep(2)


def main():
    log("=== gateway starting on :%d ===" % PORT)
    _reap_stale_gateways()
    refresh_text_models()   # Basalt may not be up yet; handle_models() retries lazily
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    log("=== gateway listening on :%d (pid %d) ===" % (PORT, os.getpid()))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("=== gateway stopping ===")


if __name__ == "__main__":
    main()