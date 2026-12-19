"""Test harness.

Starts (once per session):
  * the mock universe (fake LLMs / embeddings / TTS / STT / ClamAV / SMTP) on free ports,
  * the real NEURONYX app (uvicorn, own thread + event loop) pointed at the mocks,
    a throw-away PostgreSQL database and a dedicated Redis DB.
Tests talk to the app over real HTTP / WebSocket, exactly like a browser.

Requires the docker compose services `db` and `redis` (`docker compose up -d db redis`).
Set NYX_TEST_DB / NYX_TEST_REDIS_DB to run several suites in parallel.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _dotenv() -> dict[str, str]:
    values: dict[str, str] = {}
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                name, _, value = line.partition("=")
                values[name.strip()] = value.strip()
    return values


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


DOTENV = _dotenv()
DB_PASSWORD = os.environ.get("NYX_DB_PASSWORD", DOTENV.get("NYX_DB_PASSWORD", "neuronyx"))
REDIS_PASSWORD = os.environ.get("NYX_REDIS_PASSWORD", DOTENV.get("NYX_REDIS_PASSWORD", ""))
TEST_DB = os.environ.get("NYX_TEST_DB", "neuronyx_test")
TEST_REDIS_DB = os.environ.get("NYX_TEST_REDIS_DB", "15")
MOCK_PORT, CLAM_PORT, SMTP_PORT, APP_PORT = free_port(), free_port(), free_port(), free_port()
DATA_DIR = ROOT / ".pytest_data" / f"{TEST_DB}-{os.getpid()}"
MOCK = f"http://127.0.0.1:{MOCK_PORT}"
APP_URL = f"http://127.0.0.1:{APP_PORT}"
USERNAME = "tester"
PASSWORD = "correct horse battery staple"
REDIS_AUTH = f":{REDIS_PASSWORD}@" if REDIS_PASSWORD else ""
REDIS_PORT = DOTENV.get("NYX_REDIS_URL", "").rpartition(":")[2].partition("/")[0] or "16379"  # wherever this machine runs it

os.environ.update({
    "NYX_ENV": "test",
    "NYX_DATABASE_URL": f"postgresql+asyncpg://neuronyx:{DB_PASSWORD}@127.0.0.1:55432/{TEST_DB}",
    "NYX_REDIS_URL": f"redis://{REDIS_AUTH}127.0.0.1:{REDIS_PORT}/{TEST_REDIS_DB}",
    "NYX_DATA_DIR": str(DATA_DIR),
    "NYX_ADMIN_USERNAME": USERNAME,
    "NYX_ADMIN_PASSWORD": PASSWORD,
    "NYX_ADMIN_PASSWORD_HASH": "",
    "NYX_SECRET_KEY": "test-secret-key-not-for-production-0123456789",
    "NYX_GATEWAY_BASE_URL": f"{MOCK}/gemma/v1",
    "NYX_GATEWAY_API_KEY": "mock",
    "NYX_QWEN_BASE_URL": f"{MOCK}/qwen/v1",
    "NYX_OPENAI_BASE_URL": f"{MOCK}/openai/v1",
    "NYX_OPENAI_API_KEY": "mock-openai",
    "NYX_GEMINI_BASE_URL": f"{MOCK}/gemini/v1",
    "NYX_GEMINI_API_KEY": "mock-gemini",
    "NYX_ANTHROPIC_API_KEY": "mock-anthropic",
    "NYX_ANTHROPIC_BASE_URL": f"{MOCK}/anthropic",
    "NYX_EMBED_BASE_URL": f"{MOCK}/embed/v1",
    "NYX_KOKORO_BASE_URL": f"{MOCK}/kokoro/v1",
    "NYX_CLONE_TTS_URL": f"{MOCK}/clone",
    "NYX_IMAGE_BASE_URL": f"{MOCK}/image",
    "NYX_IMAGE_API_KEY": "mock-image",
    "NYX_SD_SERVER_EXE": "",
    "NYX_VOICECLONE_PYTHON": "",  # never the real GPU voice server (tests turn on a fake one where they need it)
    "NYX_VOICECLONE_HOME": "",
    "NYX_BROWSER_TEST_ALLOW": f"127.0.0.1:{MOCK_PORT}",  # the mock websites; every other private address stays blocked
    "NYX_BROWSER_SEARCH_URL": f"{MOCK}/web/ddg/html/",
    "NYX_BROWSER_EASYLIST_URL": f"{MOCK}/web/filters/easylist.txt",  # the ad-blocker lists come from the mock universe
    "NYX_BROWSER_EASYPRIVACY_URL": f"{MOCK}/web/filters/easyprivacy.txt",
    "NYX_STT_URL": f"{MOCK}/stt",
    "NYX_STT_FLAVOR": "raw",
    "NYX_CLAMAV_ENABLED": "true",
    "NYX_CLAMAV_HOST": "127.0.0.1",
    "NYX_CLAMAV_PORT": str(CLAM_PORT),
    "NYX_SMTP_HOST": "127.0.0.1",
    "NYX_SMTP_PORT": str(SMTP_PORT),
    "NYX_SMTP_STARTTLS": "false",
    "NYX_SMTP_SSL": "false",
    "NYX_SMTP_USERNAME": "",
    "NYX_MAIL_FROM": "nyx@neuronyx.test",
    "NYX_IMAP_HOST": "",
    "NYX_WORKERS": "6",
    "NYX_JOB_HEARTBEAT_S": "0.5",
    "NYX_JOB_STALE_S": "3",
    "NYX_JOB_SWEEP_S": "1",
    "NYX_CIRCUIT_COOLDOWN_S": "1",
    "NYX_LIVE_ACTION_WAIT_S": "1.0",
    "NYX_FORCE_HTTPS": "false",
    "NYX_HOST": "127.0.0.1",
    "NYX_PORT": str(APP_PORT),
})


async def _reset_database() -> None:
    import asyncpg

    admin = await asyncpg.connect(user="neuronyx", password=DB_PASSWORD, host="127.0.0.1", port=55432, database="neuronyx")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{TEST_DB}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{TEST_DB}"')
    finally:
        await admin.close()
    from redis.asyncio import Redis

    redis = Redis.from_url(os.environ["NYX_REDIS_URL"])
    await redis.flushdb()
    await redis.aclose()


class AppServer:
    def __init__(self) -> None:
        import uvicorn

        config = uvicorn.Config("neuronyx.main:app", host="127.0.0.1", port=APP_PORT, log_level="warning", lifespan="on", ws_max_size=16 * 1024 * 1024)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True, name="nyx-app")

    def start(self) -> None:
        self.thread.start()
        deadline = time.time() + 60
        while not self.server.started and time.time() < deadline:
            if not self.thread.is_alive():
                raise RuntimeError("app server crashed during startup")
            time.sleep(0.05)
        if not self.server.started:
            raise RuntimeError("app server did not start")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=20)


@pytest.fixture(scope="session", autouse=True)
def services():
    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR, ignore_errors=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    asyncio.run(_reset_database())
    from tests.mock_universe import MockHandle

    mock = MockHandle(MOCK_PORT, CLAM_PORT, SMTP_PORT).start()
    app = AppServer()
    app.start()
    yield {"app": APP_URL, "mock": MOCK}
    app.stop()
    mock.stop()
    shutil.rmtree(DATA_DIR, ignore_errors=True)


@pytest.fixture(scope="session")
def app_url() -> str:
    return APP_URL


@pytest.fixture(scope="session")
def data_dir() -> Path:
    return DATA_DIR


@pytest.fixture(scope="session")
async def client():
    """A signed-in client (terms accepted) with the CSRF header preset."""
    from tests.helpers import login

    session = await login(APP_URL)
    try:
        yield session
    finally:
        await session.aclose()


@pytest.fixture
async def anon():
    import httpx

    async with httpx.AsyncClient(base_url=APP_URL, timeout=30) as session:
        yield session


@pytest.fixture(scope="session")
async def mock():
    from tests.helpers import MockControl

    control = MockControl(MOCK)
    yield control
    await control.close()


@pytest.fixture(autouse=True)
async def _reset_mock_modes(mock):
    await mock.reset()
    from neuronyx.services import tts

    tts._LIBRARY.clear()  # whether the (mock) clone engine has a voice library is re-checked after a mode change
    yield


@pytest.fixture(scope="session")
async def db():
    import asyncpg

    conn = await asyncpg.connect(user="neuronyx", password=DB_PASSWORD, host="127.0.0.1", port=55432, database=TEST_DB)
    yield conn
    await conn.close()


@pytest.fixture(scope="session")
async def redis():
    from redis.asyncio import Redis

    conn = Redis.from_url(os.environ["NYX_REDIS_URL"])
    yield conn
    await conn.aclose()
