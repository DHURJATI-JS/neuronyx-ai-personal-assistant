"""Voice cloning run by NEURONYX itself: ``scripts/voiceclone_server.py`` (Chatterbox) with the Python of a separate
venv that holds torch for the local GPU (ROCm on AMD, CUDA on NVIDIA) - set ``NYX_VOICECLONE_PYTHON``.

* Started on demand (the first cloned-voice request, or when live talk opens with a cloned voice) and stopped after
  ``NYX_VOICECLONE_IDLE_S`` without use, so the GPU memory goes back to the LLM and FLUX.
* Listens on 127.0.0.1 at ``NYX_CLONE_TTS_URL``'s port and needs a fresh random key per start; the child exits by
  itself when this process dies, and a leftover one is only ever killed after its command line proves what it is.
* Its environment is stripped of NEURONYX's secrets (database, admin, API keys): it needs none of them.
* While it is stopped, voices are written to / removed from its library folder directly, so creating or changing a
  character never wakes the GPU.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path

import httpx

from ..config import get_settings
from ..core.paths import get_paths
from ..state import state

log = logging.getLogger("neuronyx.voiceclone")

ROOT_DIR = Path(__file__).resolve().parents[2]
SCRIPT = ROOT_DIR / "scripts" / "voiceclone_server.py"
LOG_FILE = ROOT_DIR / ".logs" / "voiceclone.log"
NAME_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-_")
SECRET_MARKERS = ("PASSWORD", "SECRET", "TOKEN", "API_KEY", "APIKEY", "CREDENTIAL")
RETRY_AFTER_S = 60.0


class VoiceCloneUnavailable(RuntimeError):
    pass


RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}


def valid_name(name: str) -> bool:
    """Library names (also file names): a-z 0-9 - _ only - no path can be smuggled in, no Windows device name."""
    return 0 < len(name) <= 64 and all(ch in NAME_CHARS for ch in name) and name[0] not in "-_" and name not in RESERVED


def home() -> Path:
    configured = get_settings().voiceclone_home.strip()
    return Path(configured) if configured else get_paths().root / "voiceclone"


def library() -> Path:
    return home() / "voices"


def pid_file() -> Path:
    """Next to the server's own files: two NEURONYX instances with different homes never take each other's server
    for a leftover."""
    return home() / "server.pid"


def child_env(key: str) -> dict[str, str]:
    """The child's environment: no NEURONYX settings and nothing that looks like a secret."""
    env = {name: value for name, value in os.environ.items()
           if not name.upper().startswith("NYX_") and not any(marker in name.upper() for marker in SECRET_MARKERS)}
    env.update({"NYX_VOICECLONE_KEY": key, "HF_HOME": str(home() / "hf"), "PYTHONIOENCODING": "utf-8",
                "HF_HUB_DISABLE_TELEMETRY": "1", "TOKENIZERS_PARALLELISM": "false"})
    return env


class VoiceCloneServer:
    """One voice-clone child process, started lazily, stopped when idle (the same life cycle as FLUX's sd-server)."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.key = secrets.token_urlsafe(24)
        self.lock = asyncio.Lock()
        self.inflight = 0
        self.last_used = 0.0
        self.watcher: asyncio.Task | None = None
        self.last_error = ""
        self.failed_at = 0.0

    @property
    def managed(self) -> bool:
        return bool(get_settings().voiceclone_python.strip())

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def installed(self) -> tuple[bool, str]:
        if not self.managed:
            return False, "NYX_VOICECLONE_PYTHON is not set"
        python = Path(get_settings().voiceclone_python.strip())
        if not python.is_file():
            return False, f"NYX_VOICECLONE_PYTHON does not exist: {python}"
        if not SCRIPT.is_file():
            return False, f"missing {SCRIPT}"
        return True, ""

    def available(self) -> bool:
        """Can cloned voices be used? (also while the server sleeps: it starts on demand)"""
        ok, _ = self.installed()
        return ok and not (self.last_error and time.monotonic() - self.failed_at < RETRY_AFTER_S)

    def port(self) -> int:
        tail = get_settings().clone_tts_url.rstrip("/").rpartition(":")[2]
        return int(tail) if tail.isdigit() else 14123

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key}"} if self.managed else {}

    async def _reachable(self) -> bool:
        try:
            resp = await state().http.get(f"http://127.0.0.1:{self.port()}/voices", headers=self.headers(),
                                          timeout=httpx.Timeout(3.0, connect=1.0))
        except httpx.HTTPError:
            return False
        return resp.status_code == 200  # our key works: it is OUR server, not something else on the port

    async def ensure(self) -> None:
        if not self.managed:
            return
        async with self.lock:
            if self.running:
                return
            if self.last_error and time.monotonic() - self.failed_at < RETRY_AFTER_S:
                raise VoiceCloneUnavailable(self.last_error)  # do not make every sentence wait for a broken start
            ok, why = self.installed()
            if not ok:
                raise VoiceCloneUnavailable(why)
            await asyncio.to_thread(kill_stale)
            settings = get_settings()
            self.key = secrets.token_urlsafe(24)
            home().mkdir(parents=True, exist_ok=True)
            args = [settings.voiceclone_python.strip(), str(SCRIPT), "--port", str(self.port()), "--home", str(home()),
                    "--device", settings.voiceclone_device, "--model", settings.voiceclone_model, "--parent-pid", str(os.getpid())]
            if settings.voiceclone_fake:
                args.append("--fake")
            LOG_FILE.parent.mkdir(exist_ok=True)
            out = open(LOG_FILE, "ab")  # noqa: SIM115 - handed to the child
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            log.info("starting the voice-clone server on port %s (%s)", self.port(), settings.voiceclone_device)
            try:
                self.proc = subprocess.Popen(args, cwd=str(home()), stdout=out, stderr=subprocess.STDOUT,
                                             creationflags=flags, env=child_env(self.key))
            finally:
                out.close()  # the child keeps its own handle
            pid_file().write_text(str(self.proc.pid), encoding="ascii")
            started = time.monotonic()
            deadline = started + max(30, settings.voiceclone_start_s)
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    self._failed(f"the voice-clone server exited with code {self.proc.returncode} (see .logs/voiceclone.log)")
                    self.proc = None
                    raise VoiceCloneUnavailable(self.last_error)
                if await self._reachable():
                    break
                await asyncio.sleep(0.5)
            else:
                await self.stop()
                self._failed(f"the voice-clone server did not become ready in {settings.voiceclone_start_s}s")
                raise VoiceCloneUnavailable(self.last_error)
            log.info("voice-clone server ready in %.1fs", time.monotonic() - started)
            self.last_error = ""
            self.last_used = time.monotonic()
            if self.watcher is None or self.watcher.done():
                self.watcher = asyncio.create_task(self._idle_watch())

    def _failed(self, message: str) -> None:
        self.last_error = message
        self.failed_at = time.monotonic()
        log.warning(message)

    @contextlib.asynccontextmanager
    async def use(self) -> AsyncIterator[None]:
        """Keep the server up while a request runs (the idle timer only counts from the end of the last one)."""
        await self.ensure()
        self.inflight += 1
        try:
            yield
        finally:
            self.inflight -= 1
            self.last_used = time.monotonic()

    async def _idle_watch(self) -> None:
        while self.running:
            await asyncio.sleep(5)
            idle = max(10, get_settings().voiceclone_idle_s)
            if self.inflight == 0 and time.monotonic() - self.last_used > idle:
                log.info("voice-clone server idle for %ss - stopping it to free GPU memory", idle)
                await self.stop()

    async def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(Exception):
                await asyncio.to_thread(proc.wait, 15)
            if proc.poll() is None:
                proc.kill()
        with contextlib.suppress(FileNotFoundError):
            pid_file().unlink()

    # ------------------------------------------------------------- library while stopped
    def store_voice(self, name: str, wav: bytes) -> None:
        """Put a voice straight into the library folder (the server reads it on first use)."""
        if not valid_name(name):
            raise VoiceCloneUnavailable("invalid voice name")
        folder = library()
        folder.mkdir(parents=True, exist_ok=True)
        part = folder / f"{name}.part"
        part.write_bytes(wav)
        os.replace(part, folder / f"{name}.wav")

    def drop_voice(self, name: str) -> None:
        if valid_name(name):
            with contextlib.suppress(FileNotFoundError):
                (library() / f"{name}.wav").unlink()


SERVER = VoiceCloneServer()


def _is_voiceclone_server(pid: int) -> bool:
    """Only ever kill a process whose command line proves it is our server: PIDs get reused after a reboot."""
    try:
        import psutil

        return any("voiceclone_server.py" in part for part in psutil.Process(pid).cmdline())
    except Exception:  # noqa: BLE001 - gone, or not ours to inspect
        return False


def kill_stale() -> None:
    """A NEURONYX that died (hard) may have left its voice-clone server holding the GPU."""
    try:
        pid = int(pid_file().read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return
    if SERVER.proc is not None and SERVER.proc.pid == pid:
        return
    if _is_voiceclone_server(pid):
        log.info("stopping a stale voice-clone server (pid %s) left by an earlier run", pid)
        with contextlib.suppress(Exception):
            import psutil

            psutil.Process(pid).kill()
    with contextlib.suppress(FileNotFoundError):
        pid_file().unlink()


async def prewarm() -> None:
    """Start the server ahead of the first sentence (live talk with a cloned voice); failures only get logged."""
    if not SERVER.managed:
        return
    try:
        await SERVER.ensure()
        SERVER.last_used = time.monotonic()
    except VoiceCloneUnavailable as exc:
        log.info("voice-clone prewarm failed: %s", exc)


async def shutdown() -> None:
    await SERVER.stop()
