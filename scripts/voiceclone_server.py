"""NEURONYX voice-clone server: Chatterbox TTS running natively on the local GPU (ROCm / CUDA) or the CPU.

NEURONYX starts this script on demand with the Python of a separate venv that holds torch + chatterbox-tts (see
README, "Voice cloning on your GPU") and stops it when it has been idle, so the GPU memory goes back to other models.
It speaks the same API as the Chatterbox TTS API server that NEURONYX already supports:

  GET    /health                      {"status": "healthy", "server": "neuronyx-voiceclone", "device": ...}
  GET    /voices                      the voice library
  POST   /voices                      multipart voice_name + voice_file (+ language): add / replace a voice
  DELETE /voices/{name}
  POST   /v1/audio/speech             JSON {"input", "voice", "exaggeration", "cfg_weight", "temperature"} -> WAV
  POST   /v1/audio/speech/upload      multipart input + voice_file (+ the same numbers) -> WAV

An unknown voice is an error (404), never the model's own default voice. The server listens on 127.0.0.1 only; when
NYX_VOICECLONE_KEY is set every route but /health needs "Authorization: Bearer <key>" (so no web page can use it).
With --parent-pid it exits as soon as that process is gone (a crashed NEURONYX never leaves it holding the GPU).
--fake answers with tones instead of loading a model (tests; no torch needed). Generated speech keeps Chatterbox's
built-in Perth watermark.
"""

# no "from __future__ import annotations": FastAPI must see the real Request / UploadFile classes, which are imported
# inside create_app (so the module stays importable without the web stack)
import argparse
import asyncio
import hmac
import io
import logging
import math
import os
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any

log = logging.getLogger("voiceclone")

MAX_INPUT_CHARS = 4000
MAX_CHUNK_CHARS = 280
MAX_VOICE_BYTES = 25 * 1024 * 1024
MAX_VOICES = 500
NAME_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-_")
SENTENCE_ENDS = set(".!?…")
GAP_SECONDS = 0.12
REPO_ID = "ResembleAI/chatterbox"
MODEL_FILES = ["ve.safetensors", "t3_cfg.safetensors", "s3gen.safetensors", "tokenizer.json", "conds.pt"]


class VoiceError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ text
def split_sentences(text: str) -> list[str]:
    out, start = [], 0
    for i, ch in enumerate(text):
        if ch == "\n" or (ch in SENTENCE_ENDS and (i + 1 == len(text) or text[i + 1].isspace())):
            out.append(text[start:i + 1].strip())
            start = i + 1
    out.append(text[start:].strip())
    return [s for s in out if s]


def chunks(text: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    """Sentences packed into pieces of at most ``limit`` characters (the model speaks ~40 s at most per call)."""
    parts: list[str] = []
    current = ""
    for sentence in split_sentences(text):
        while len(sentence) > limit:  # one very long sentence: cut at a space
            cut = sentence.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            if current:
                parts.append(current)
                current = ""
            parts.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if current and len(current) + 1 + len(sentence) > limit:
            parts.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        parts.append(current)
    return parts


RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}


def valid_name(name: str) -> bool:
    """a-z 0-9 - _ (file names: no path can be smuggled in, and no Windows device name like con / nul)."""
    return 0 < len(name) <= 64 and all(ch in NAME_CHARS for ch in name) and name[0] not in "-_" and name not in RESERVED


def wav_bytes(samples: Any, rate: int) -> bytes:
    """float samples in [-1, 1] -> 16-bit mono WAV."""
    import numpy as np

    pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm.tobytes())
    return buf.getvalue()


def check_wav(data: bytes) -> float:
    """A readable WAV of 2-60 s; returns its length in seconds."""
    if len(data) > MAX_VOICE_BYTES:
        raise VoiceError("the voice sample is larger than 25 MB", 413)
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            rate, width, channels = w.getframerate(), w.getsampwidth(), w.getnchannels()
            # measured from the data itself: streaming encoders (Kokoro, browsers) write a placeholder length
            audio = w.readframes(min(w.getnframes(), len(data)))
    except (wave.Error, EOFError) as exc:
        raise VoiceError(f"the voice sample is not a WAV file ({exc})", 422) from exc
    seconds = len(audio) / float((rate * width * channels) or 1)
    if not 2.0 <= seconds <= 60.0:
        raise VoiceError(f"the voice sample must be 2-60 s long (this one is {seconds:.1f} s)", 422)
    return seconds


# ------------------------------------------------------------------ engines
class FakeEngine:
    """Tones instead of speech: the pitch tells which voice spoke (tests, no torch)."""

    sr = 24000
    device = "fake"

    def __init__(self) -> None:
        self.conds: dict[str, float] = {}

    def prepare(self, key: str, wav_path: Path) -> None:
        with wave.open(str(wav_path), "rb") as w:
            self.conds[key] = 200.0 + (w.getnframes() % 400)

    def generate(self, key: str, text: str, exaggeration: float, cfg_weight: float, temperature: float) -> Any:
        import numpy as np

        freq = self.conds[key]
        n = int(self.sr * min(4.0, 0.05 * len(text) + 0.2))
        return np.sin(2 * math.pi * freq * np.arange(n) / self.sr) * 0.3

    def info(self) -> dict[str, Any]:
        return {"device": self.device, "gpu": None}


class ChatterboxEngine:
    """``standard`` = Chatterbox (any exaggeration / CFG), ``turbo`` = Chatterbox-Turbo (English, much faster: no CFG
    pass, one-step decoder). Both keep the Perth watermark."""

    def __init__(self, device: str, model_dir: Path, variant: str = "standard", miopen: bool = False) -> None:
        os.environ.setdefault("HF_HOME", str(model_dir))
        import torch
        from huggingface_hub import hf_hub_download, snapshot_download

        if device == "auto":
            device = "cuda" if torch.cuda.is_available() else "cpu"
        if torch.version.hip and not miopen:
            # AMD ROCm: MIOpen's LSTM fails on Windows (miopenStatusUnknownError) and its convolution kernels are
            # compiled at runtime for many minutes - PyTorch's own GPU kernels run this model well without it
            torch.backends.cudnn.enabled = False
        self.torch = torch
        self.device = device
        self.variant = variant
        started = time.monotonic()
        if variant == "turbo":
            from chatterbox.tts_turbo import REPO_ID as TURBO_REPO, ChatterboxTurboTTS

            patterns = ["*.safetensors", "*.json", "*.txt", "*.pt", "*.model"]
            try:  # offline first: no network round trip when the weights are already here
                ckpt = snapshot_download(TURBO_REPO, allow_patterns=patterns, local_files_only=True)
            except Exception:  # noqa: BLE001 - first start: download the weights
                log.info("downloading the Chatterbox-Turbo weights into %s (first start only)", model_dir)
                ckpt = snapshot_download(TURBO_REPO, allow_patterns=patterns)
            self.model = ChatterboxTurboTTS.from_local(ckpt, device)
            loudness = self.model.norm_loudness  # pyloudnorm hands back float64, which the speech tokenizer rejects

            def norm_loudness_f32(wav: Any, sr: int, target_lufs: float = -27) -> Any:
                return loudness(wav, sr, target_lufs).astype("float32")

            self.model.norm_loudness = norm_loudness_f32
        else:
            try:
                ckpt = Path(hf_hub_download(REPO_ID, MODEL_FILES[1], local_files_only=True)).parent
                for name in MODEL_FILES:
                    hf_hub_download(REPO_ID, name, local_files_only=True)
            except Exception:  # noqa: BLE001 - first start: download the weights (~3 GB)
                log.info("downloading the Chatterbox weights into %s (first start only)", model_dir)
                for name in MODEL_FILES:
                    ckpt = Path(hf_hub_download(REPO_ID, name)).parent
            from chatterbox.tts import ChatterboxTTS

            self.model = ChatterboxTTS.from_local(ckpt, device)
        self.sr = self.model.sr
        self.conds: dict[str, Any] = {}
        log.info("Chatterbox %s loaded on %s in %.1fs", variant, device, time.monotonic() - started)
        self.warm_up()

    def warm_up(self) -> None:
        """One throw-away sentence with the model's built-in conditioning: the GPU kernels get loaded now, not
        during the first real reply."""
        if self.model.conds is None:
            return
        started = time.monotonic()
        with self.torch.inference_mode():
            self.model.generate("Ready.")
        log.info("warmed up in %.1fs", time.monotonic() - started)

    def prepare(self, key: str, wav_path: Path) -> None:
        try:
            self.model.prepare_conditionals(str(wav_path), exaggeration=0.5)
        except AssertionError as exc:  # Turbo: "Audio prompt must be longer than 5 seconds!"
            raise VoiceError(f"the voice sample does not suit this model: {exc}", 422) from exc
        self.conds[key] = self.model.conds

    def generate(self, key: str, text: str, exaggeration: float, cfg_weight: float, temperature: float) -> Any:
        self.model.conds = self.conds[key]
        with self.torch.inference_mode():
            if self.variant == "turbo":
                wav = self.model.generate(text, temperature=temperature)
            else:
                wav = self.model.generate(text, exaggeration=exaggeration, cfg_weight=cfg_weight, temperature=temperature)
        return wav.squeeze(0).detach().cpu().numpy()

    def info(self) -> dict[str, Any]:
        torch = self.torch
        if self.device.startswith("cuda") and torch.cuda.is_available():
            return {"device": self.device, "model": self.variant, "gpu": torch.cuda.get_device_name(0),
                    "vram_allocated_gb": round(torch.cuda.memory_allocated() / 1024 ** 3, 2),
                    "vram_reserved_gb": round(torch.cuda.memory_reserved() / 1024 ** 3, 2)}
        return {"device": self.device, "model": self.variant, "gpu": None}


# ------------------------------------------------------------------ voices + speech
class Voices:
    """The library: reference WAVs on disk; conditionals computed on first use and kept in memory."""

    def __init__(self, engine: Any, folder: Path) -> None:
        self.engine = engine
        self.folder = folder
        self.folder.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()  # one model call at a time (GPU memory, and the model keeps state)
        self.ready: set[str] = set()

    def path(self, name: str) -> Path:
        if not valid_name(name):
            raise VoiceError("voice names use a-z, 0-9, - and _ (at most 64)", 422)
        return self.folder / f"{name}.wav"

    def names(self) -> list[str]:
        return sorted(p.stem for p in self.folder.glob("*.wav") if valid_name(p.stem))

    def add(self, name: str, data: bytes) -> float:
        seconds = check_wav(data)
        target = self.path(name)
        if not target.exists() and len(self.names()) >= MAX_VOICES:
            raise VoiceError(f"the library is full ({MAX_VOICES} voices)", 409)
        tmp = target.with_suffix(".part")
        tmp.write_bytes(data)
        os.replace(tmp, target)
        with self.lock:
            self.ready.discard(name)
            self.engine.prepare(name, target)  # fails early on audio the model cannot use
            self.ready.add(name)
        return seconds

    def remove(self, name: str) -> bool:
        target = self.path(name)
        with self.lock:
            self.ready.discard(name)
            if isinstance(self.engine.conds, dict):
                self.engine.conds.pop(name, None)
        if target.exists():
            target.unlink()
            return True
        return False

    def speak(self, name: str | None, text: str, numbers: dict[str, float], upload: bytes | None = None) -> bytes:
        text = " ".join(text.split())
        if not text:
            raise VoiceError("nothing to say", 422)
        if len(text) > MAX_INPUT_CHARS:
            raise VoiceError(f"at most {MAX_INPUT_CHARS} characters per request", 413)
        exaggeration = min(2.0, max(0.25, float(numbers.get("exaggeration", 0.5))))
        cfg_weight = min(1.0, max(0.0, float(numbers.get("cfg_weight", 0.5))))
        temperature = min(5.0, max(0.05, float(numbers.get("temperature", 0.8))))
        import numpy as np

        with self.lock:
            if upload is not None:
                check_wav(upload)
                key = "__upload__"
                scratch = self.folder.parent / "tmp"  # never in the library folder: it would list as a voice
                scratch.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(suffix=".wav", dir=scratch, delete=False) as handle:
                    handle.write(upload)
                    temp = Path(handle.name)
                try:
                    self.engine.prepare(key, temp)
                finally:
                    temp.unlink(missing_ok=True)
            else:
                key = str(name or "")
                target = self.path(key)
                if not target.exists():
                    raise VoiceError(f"unknown voice {key!r} - register it with POST /voices first", 404)
                if key not in self.ready:
                    self.engine.prepare(key, target)
                    self.ready.add(key)
            pieces = []
            gap = np.zeros(int(self.engine.sr * GAP_SECONDS), dtype=np.float32)
            for piece in chunks(text):
                if pieces:
                    pieces.append(gap)
                pieces.append(np.asarray(self.engine.generate(key, piece, exaggeration, cfg_weight, temperature), dtype=np.float32))
            if upload is not None and isinstance(self.engine.conds, dict):
                self.engine.conds.pop("__upload__", None)
        return wav_bytes(np.concatenate(pieces), self.engine.sr)


# ------------------------------------------------------------------ web app
def create_app(voices: Voices, key: str) -> Any:
    from fastapi import FastAPI, File, Form, Request, UploadFile
    from fastapi.responses import JSONResponse, Response

    app = FastAPI(title="NEURONYX voice clone", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if key and request.url.path != "/health":
            sent = request.headers.get("authorization", "")
            if not hmac.compare_digest(sent.encode(), f"Bearer {key}".encode()):
                return JSONResponse({"detail": "a valid key is required"}, status_code=401)
        try:
            return await call_next(request)
        except VoiceError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    def failed(exc: VoiceError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.get("/health")
    async def health():
        return {"status": "healthy", "server": "neuronyx-voiceclone", "model_loaded": True, **voices.engine.info()}

    @app.get("/voices")
    async def list_voices():
        names = voices.names()
        return {"voices": [{"name": n} for n in names], "count": len(names)}

    @app.post("/voices", status_code=201)
    async def add_voice(voice_name: str = Form(...), voice_file: UploadFile = File(...), language: str = Form("en")):
        data = await voice_file.read(MAX_VOICE_BYTES + 1)
        try:
            seconds = await asyncio.to_thread(voices.add, voice_name, data)
        except VoiceError as exc:
            return failed(exc)
        return {"message": "voice added", "voice": {"name": voice_name, "seconds": round(seconds, 1), "language": language[:8]}}

    @app.delete("/voices/{name}")
    async def delete_voice(name: str):
        try:
            removed = voices.remove(name)
        except VoiceError as exc:
            return failed(exc)
        return JSONResponse({"message": "deleted" if removed else "not found"}, status_code=200 if removed else 404)

    @app.post("/v1/audio/speech")
    async def speech(request: Request):
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"detail": "send JSON"}, status_code=422)
        if not isinstance(body, dict):
            return JSONResponse({"detail": "send a JSON object"}, status_code=422)
        try:
            audio = await asyncio.to_thread(voices.speak, body.get("voice"), str(body.get("input") or ""), _numbers(body))
        except VoiceError as exc:
            return failed(exc)
        return Response(audio, media_type="audio/wav")

    @app.post("/v1/audio/speech/upload")
    async def speech_upload(input: str = Form(...), voice_file: UploadFile = File(...), exaggeration: float = Form(0.5),  # noqa: A002 - API field
                            cfg_weight: float = Form(0.5), temperature: float = Form(0.8)):
        data = await voice_file.read(MAX_VOICE_BYTES + 1)
        numbers = {"exaggeration": exaggeration, "cfg_weight": cfg_weight, "temperature": temperature}
        try:
            audio = await asyncio.to_thread(voices.speak, None, input, numbers, data)
        except VoiceError as exc:
            return failed(exc)
        return Response(audio, media_type="audio/wav")

    return app


def _numbers(body: dict) -> dict[str, float]:
    out = {}
    for name in ("exaggeration", "cfg_weight", "temperature"):
        value = body.get(name)
        if isinstance(value, (int, float)) and math.isfinite(float(value)):
            out[name] = float(value)
    return out


# ------------------------------------------------------------------ lifecycle
def watch_parent(pid: int) -> None:
    """Exit with the process that started us (NEURONYX), so a crash never leaves the model on the GPU."""
    def run() -> None:
        if os.name == "nt":
            import ctypes

            synchronize, infinite = 0x00100000, 0xFFFFFFFF
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(synchronize, False, pid)
            if not handle:
                os._exit(0)  # already gone
            kernel32.WaitForSingleObject(handle, infinite)
            os._exit(0)
        while True:
            time.sleep(2)
            if os.getppid() != pid:
                os._exit(0)

    threading.Thread(target=run, name="parent-watch", daemon=True).start()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=14123)
    parser.add_argument("--home", default=str(Path(__file__).resolve().parent.parent / "data" / "voiceclone"),
                        help="folder for the voice library and the model weights")
    parser.add_argument("--device", default="auto", help="auto | cuda | cpu")
    parser.add_argument("--model", default="standard", choices=["standard", "turbo"],
                        help="standard = Chatterbox; turbo = Chatterbox-Turbo (English only, faster)")
    parser.add_argument("--miopen", action="store_true", help="AMD: keep MIOpen on (off by default, see ChatterboxEngine)")
    parser.add_argument("--parent-pid", type=int, default=0)
    parser.add_argument("--fake", action="store_true", help="tones instead of a model (tests)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    if args.parent_pid:
        watch_parent(args.parent_pid)
    home = Path(args.home)
    engine = FakeEngine() if args.fake else ChatterboxEngine(args.device, home / "hf", args.model, args.miopen)
    voices = Voices(engine, home / "voices")
    key = os.environ.get("NYX_VOICECLONE_KEY", "")
    import uvicorn

    log.info("voice clone server on 127.0.0.1:%s (%s, %d voices)", args.port, engine.device, len(voices.names()))
    uvicorn.run(create_app(voices, key), host="127.0.0.1", port=args.port, log_level="warning", access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
