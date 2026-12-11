"""NEURONYX speech-to-text server: faster-whisper (CTranslate2, int8 on CPU) behind a tiny HTTP API.

    GET  /health                          -> {"ready": bool, "model": str, "detail": str}
    POST /transcribe?language=xx          body: one audio clip (wav/webm/ogg/mp3/m4a, <= 16 MB)
                                          -> {"text", "language", "probability", "seconds"}

Bind it to 127.0.0.1 (docker compose does): it has no authentication of its own.
Environment: WHISPER_MODEL (small), WHISPER_THREADS (8), WHISPER_DEVICE (cpu), WHISPER_COMPUTE (int8), PORT (9000).
"""

from __future__ import annotations

import io
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

MODEL_NAME = os.getenv("WHISPER_MODEL", "small")
THREADS = int(os.getenv("WHISPER_THREADS", "8"))
DEVICE = os.getenv("WHISPER_DEVICE", "cpu")
COMPUTE = os.getenv("WHISPER_COMPUTE", "int8")
PORT = int(os.getenv("PORT", "9000"))
MAX_BYTES = 16 * 1024 * 1024

STATE: dict = {"model": None, "detail": f"loading {MODEL_NAME} (first start downloads it)"}
LOCK = threading.Semaphore(int(os.getenv("WHISPER_PARALLEL", "2")))


def load_model() -> None:
    try:
        from faster_whisper import WhisperModel

        STATE["model"] = WhisperModel(MODEL_NAME, device=DEVICE, compute_type=COMPUTE, cpu_threads=THREADS)
        STATE["detail"] = f"{MODEL_NAME} ready ({COMPUTE} on {DEVICE}, {THREADS} threads)"
    except Exception as exc:  # report, keep serving /health
        STATE["detail"] = f"{MODEL_NAME} failed to load: {type(exc).__name__}: {exc}"[:400]
    print(STATE["detail"], flush=True)


def decode(data: bytes):
    """Any container PyAV/ffmpeg understands -> 16 kHz mono float32 numpy array."""
    import av
    import numpy as np

    chunks = []
    with av.open(io.BytesIO(data)) as container:
        resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
        for frame in container.decode(audio=0):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32) / 32768.0


def transcribe(data: bytes, language: str | None) -> dict:
    model = STATE["model"]
    audio = decode(data)
    seconds = round(len(audio) / 16000, 2)
    if seconds < 0.2:
        return {"text": "", "language": language, "probability": 0.0, "seconds": seconds}
    with LOCK:
        segments, info = model.transcribe(audio, language=language or None, beam_size=1, vad_filter=True,
                                          condition_on_previous_text=False)
        text = " ".join(segment.text.strip() for segment in segments).strip()
    return {"text": text, "language": info.language, "probability": round(info.language_probability, 3), "seconds": seconds}


class Handler(BaseHTTPRequestHandler):
    server_version = "nyx-stt/1.0"

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # quieter logs
        return

    def do_GET(self):  # noqa: N802 - http.server API
        if urlsplit(self.path).path == "/health":
            self._json(200, {"ready": STATE["model"] is not None, "model": MODEL_NAME, "detail": STATE["detail"]})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802 - http.server API
        parts = urlsplit(self.path)
        if parts.path != "/transcribe":
            self._json(404, {"error": "not found"})
            return
        if STATE["model"] is None:
            self._json(503, {"error": STATE["detail"]})
            return
        try:
            length = int(self.headers.get("content-length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BYTES:
            self._json(413 if length > MAX_BYTES else 400, {"error": "send one audio clip (max 16 MB)"})
            return
        data = self.rfile.read(length)
        language = (parse_qs(parts.query).get("language") or [""])[0].strip().lower()[:8] or None
        if language and not language.isalpha():
            language = None
        started = time.monotonic()
        try:
            result = transcribe(data, language)
        except Exception as exc:
            self._json(422, {"error": f"could not decode audio: {type(exc).__name__}"})
            return
        result["elapsed"] = round(time.monotonic() - started, 3)
        self._json(200, result)


def main() -> None:
    threading.Thread(target=load_model, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"nyx-stt listening on :{PORT} (model {MODEL_NAME})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
