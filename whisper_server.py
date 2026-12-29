#!/usr/bin/env python3
"""OpenAI-compatible STT server using faster-whisper (CPU mode).

Runs on Flow X13, serves /v1/audio/transcriptions for Hermes.
Model runs on CPU (Ryzen 9 5980HS) since Basalt uses ~94% of VRAM.

Usage:
    ~/whisper-env/bin/python whisper_server.py --model medium --port 8081
"""

import argparse
import logging
import os
import tempfile
import time

from flask import Flask, jsonify, request
from faster_whisper import WhisperModel

app = Flask(__name__)
log = logging.getLogger("whisper")
logging.basicConfig(level=logging.INFO, format="[%(name)s] %(message)s")

MODEL = None
MODEL_NAME = None


def get_model(name):
    global MODEL, MODEL_NAME
    if MODEL is not None and MODEL_NAME == name:
        return MODEL
    log.info(f"Loading whisper '{name}' on CPU (int8)...")
    t0 = time.time()
    m = WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=8)
    dt = time.time() - t0
    log.info(f"Loaded in {dt:.1f}s")

    # Probe VAD (Silero ONNX) — if it fails to load, disable vad_filter globally
    try:
        import numpy as np
        segs, _ = m.transcribe(np.zeros(16000, dtype=np.float32), vad_filter=True)
        list(segs)  # force evaluation
        log.info("VAD OK")
        app.config["VAD_OK"] = True
    except Exception as e:
        log.warning(f"VAD unavailable ({e}), disabling vad_filter")
        app.config["VAD_OK"] = False

    MODEL, MODEL_NAME = m, name
    return m


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "model": MODEL_NAME or "not loaded",
        "device": "cpu",
        "compute_type": "int8",
        "vad": app.config.get("VAD_OK", False),
    })


@app.route("/v1/models", methods=["GET"])
def models():
    return jsonify({
        "object": "list",
        "data": [{"id": MODEL_NAME or "whisper", "object": "model"}],
    })


@app.route("/v1/audio/transcriptions", methods=["POST"])
def transcribe():
    f = request.files.get("file")
    if f is None:
        return jsonify({"error": {"message": "no file provided"}}), 400

    name = request.form.get("model") or MODEL_NAME or "medium"
    lang = request.form.get("language") or None  # None = auto-detect

    t0 = time.time()
    m = get_model(name)
    vad = app.config.get("VAD_OK", False)

    fd, path = tempfile.mkstemp(suffix=".ogg", prefix="whisper_")
    os.close(fd)
    try:
        f.save(path)
        file_size = os.path.getsize(path)
        log.info(f"Transcribing {file_size} bytes (lang={lang or 'auto'}, vad={vad})...")

        segments, info = m.transcribe(
            path,
            language=lang,
            vad_filter=vad,
            vad_parameters=dict(min_silence_duration_ms=500) if vad else None,
        )
        text_parts = []
        for seg in segments:
            text_parts.append(seg.text.strip())

        text = " ".join(text_parts).strip()
        elapsed = time.time() - t0
        log.info(f"Done: {len(text)} chars in {elapsed:.1f}s (lang={info.language})")
    finally:
        os.unlink(path)

    return jsonify({"text": text, "language": info.language})


# Load model on import (for gunicorn) — use env var or default to medium
MODEL_ENV = os.environ.get("WHISPER_MODEL", "medium")
get_model(MODEL_ENV)
log.info(f"Model ready: {MODEL_NAME}")
if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Whisper STT server (CPU)")
    ap.add_argument("--model", default="medium",
                    help="tiny | base | small | medium | large-v3 | turbo")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8081)
    a = ap.parse_args()

    # Warm-up: load model immediately so first request isn't slow
    get_model(a.model)
    log.info(f"Listening on {a.host}:{a.port}")

    app.run(host=a.host, port=a.port, threaded=True)