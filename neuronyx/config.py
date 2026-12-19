"""Runtime configuration, loaded from the environment and the `.env` file.

Every setting can be overridden with an environment variable named ``NYX_<FIELD>``
(for example ``NYX_GATEWAY_BASE_URL``). Cloud provider keys also accept their
conventional names (``ANTHROPIC_API_KEY``, ``OPENAI_API_KEY``, ``GEMINI_API_KEY``).
"""

from __future__ import annotations

import secrets
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent
PACKAGE_DIR = Path(__file__).resolve().parent

KNOWN_PROVIDERS = ("gemma", "qwen", "claude", "openai", "gemini")


def _split_csv(value: Any) -> Any:
    """Accept ``"a, b ,c"`` as well as JSON lists for list settings (no regex)."""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            stripped = stripped[1:-1]
        items = []
        for part in stripped.split(","):
            cleaned = part.strip().strip('"').strip("'").strip()
            if cleaned:
                items.append(cleaned)
        return items
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT_DIR / ".env"),
        env_file_encoding="utf-8",
        env_prefix="NYX_",
        extra="ignore",
        case_sensitive=False,
    )

    # ------------------------------------------------------------------ app
    app_name: str = "NEURONYX"
    env: Literal["dev", "prod", "test"] = "dev"
    host: str = "0.0.0.0"
    port: int = 8770
    public_url: str = ""  # e.g. https://nyx.example.com when behind a tunnel
    secret_key: SecretStr = Field(default_factory=lambda: SecretStr(secrets.token_urlsafe(48)))
    author_name: str = "Dhurjati"  # credit shown in the footer / about page
    user_display_name: str = ""  # how the AI signs e-mails for you (falls back to the address only)
    author_github: str = "https://github.com/DHURJATI-JS"

    # ----------------------------------------------------------------- auth
    admin_username: str = "admin"
    admin_password: SecretStr | None = None
    admin_password_hash: str | None = None  # argon2id hash; wins over the plain password
    session_ttl_hours: int = 12
    max_login_failures: int = 5
    lockout_minutes: int = 15

    # ------------------------------------------------------------------ TLS
    ssl_certfile: Path | None = None
    ssl_keyfile: Path | None = None
    force_https: bool = False
    trust_proxy_headers: bool = False  # honour X-Forwarded-Proto (Cloudflare tunnel etc.)
    cookie_secure: bool | None = None  # None = automatic (True when TLS is on)

    # -------------------------------------------------------------- storage
    database_url: str = "postgresql+asyncpg://neuronyx:neuronyx@127.0.0.1:55432/neuronyx"
    redis_url: str = "redis://127.0.0.1:16379/0"
    redis_max_connections: int = 512
    data_dir: Path = ROOT_DIR / "data"
    db_pool_size: int = 10
    db_echo: bool = False

    # -------------------------------------------------------- LLM: gateway
    gateway_base_url: str = "http://127.0.0.1:8000/v1"
    gateway_api_key: SecretStr = SecretStr("change-me-gateway-key")
    gateway_model: str = "gemma"
    gateway_context_tokens: int = 8192
    gateway_max_output_tokens: int = 1536

    # ---------------------------------------------------- LLM: qwen coder
    qwen_base_url: str = "http://127.0.0.1:18082/v1"
    qwen_api_key: SecretStr = SecretStr("")
    qwen_model: str = "qwen-coder"
    qwen_context_tokens: int = 16384
    qwen_max_output_tokens: int = 4096

    # ------------------------------------------------------ LLM: fallbacks
    anthropic_api_key: SecretStr = Field(
        default=SecretStr(""), validation_alias=AliasChoices("NYX_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY")
    )
    anthropic_model: str = "claude-opus-5-5"
    anthropic_base_url: str = ""  # optional override (proxies, tests)
    anthropic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    anthropic_max_tokens: int = 16000  # thinking is always on for Opus 5.5 and shares this budget
    anthropic_use_profile: bool = False  # allow `ant auth login` credentials when no key is set
    openai_api_key: SecretStr = Field(
        default=SecretStr(""), validation_alias=AliasChoices("NYX_OPENAI_API_KEY", "OPENAI_API_KEY")
    )
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-5-mini"
    gemini_api_key: SecretStr = Field(
        default=SecretStr(""), validation_alias=AliasChoices("NYX_GEMINI_API_KEY", "GEMINI_API_KEY")
    )
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    gemini_model: str = "gemini-2.5-flash"
    cloud_context_tokens: int = 32000
    cloud_max_output_tokens: int = 4096

    # ----------------------------------------------------- LLM: routing
    general_chain: Annotated[list[str], NoDecode] = ["gemma", "claude", "openai", "gemini"]
    coding_chain: Annotated[list[str], NoDecode] = ["qwen", "gemma", "claude", "openai", "gemini"]
    # messages with pictures: only models that can see (local Gemma 3 is multimodal; Qwen Coder is text-only)
    vision_chain: Annotated[list[str], NoDecode] = ["gemma", "claude", "openai", "gemini"]
    router_llm_classifier: bool = True
    llm_timeout_s: float = 180.0
    llm_connect_timeout_s: float = 4.0
    llm_max_concurrency: int = 2
    circuit_cooldown_s: int = 30

    # --------------------------------------------------------- embeddings
    embed_base_url: str = "http://127.0.0.1:18081/v1"
    embed_api_key: SecretStr = SecretStr("")
    embed_model: str = "embeddinggemma"
    embed_dim: int = 768
    embed_query_prefix: str = "task: search result | query: "
    embed_doc_prefix: str = "title: none | text: "
    embed_max_chars: int = 6000
    embed_batch: int = 16

    # ---------------------------------------------------------- speech
    kokoro_base_url: str = "http://127.0.0.1:18880/v1"
    kokoro_default_voice: str = "af_heart"
    kokoro_format: Literal["mp3", "wav", "opus"] = "mp3"
    clone_tts_url: str = "http://127.0.0.1:14123"
    clone_tts_flavor: Literal["chatterbox", "generic"] = "chatterbox"
    clone_tts_text_field: str = "text"
    clone_tts_audio_field: str = "speaker_wav"
    # Voice cloning run by NEURONYX itself (scripts/voiceclone_server.py) on the local GPU: set the Python of a venv
    # holding torch (ROCm / CUDA build) + chatterbox-tts. It listens on clone_tts_url's port, starts on demand, stops
    # after voiceclone_idle_s so the GPU memory goes back to the other models. Empty = an external clone engine.
    voiceclone_python: str = ""
    voiceclone_home: str = ""  # voice library + model weights (~3 GB); empty = DATA/voiceclone
    voiceclone_device: str = "auto"  # auto (GPU when torch sees one) | cuda | cpu
    voiceclone_model: Literal["standard", "turbo"] = "turbo"  # turbo = Chatterbox-Turbo (~2x faster); standard = original (emotion dial)
    voiceclone_idle_s: int = 900
    voiceclone_start_s: int = 600  # the first start downloads the weights
    voiceclone_fake: bool = False  # tests only: tones instead of a model
    stt_url: str = "http://127.0.0.1:19000"
    stt_flavor: Literal["raw", "openai"] = "raw"
    stt_model: str = "whisper-1"
    stt_api_key: SecretStr = SecretStr("")
    tts_cache_seconds: int = 3600
    live_action_wait_s: float = 5.0

    # ------------------------------------------------------ image generation (FLUX)
    models_dir: str = "./models"  # same folder docker compose mounts (GGUF / safetensors)
    image_base_url: str = "http://127.0.0.1:18610"  # A1111-compatible (/sdapi/v1/txt2img): stable-diffusion.cpp sd-server, Forge, A1111
    image_api_key: SecretStr = SecretStr("")
    sd_server_exe: str = ""  # path to sd-server(.exe): NEURONYX then starts it on demand and stops it when idle
    sd_server_flags: str = "--auto-fit on --flash-attn on --vae-tiling --mmap"
    sd_server_dll_dirs: str = ""  # ";"-separated folders put in front of PATH for sd-server (e.g. ROCm runtime DLLs)
    flux_model: str = "flux-2-klein-4b-Q4_K_M.gguf"
    flux_llm: str = "Qwen3-4B-Q4_K_M.gguf"  # FLUX.2 klein's text encoder
    flux_vae: str = "flux2-vae.safetensors"
    image_steps: int = 6
    image_idle_s: int = 180
    image_timeout_s: float = 420.0

    # ------------------------------------------------------ built-in browser (reader mode)
    browser_allow_private: bool = False  # LAN pages (10.x, 192.168.x, fc00::/7); loopback + link-local stay blocked
    browser_test_allow: str = ""  # test suites only (NYX_ENV=test): exact "ip:port" pairs that may be fetched anyway
    browser_search_url: str = "https://html.duckduckgo.com/html/"
    browser_max_mb: int = 5
    browser_timeout_s: float = 15.0
    browser_cache_s: int = 600
    browser_history_cap: int = 5000  # newest history rows kept
    browser_download_max_mb: int = 200  # per download (then malware-scanned into workspace/downloads)
    browser_download_timeout_s: float = 600.0
    browser_reading_cap: int = 1000  # reading-list items kept (read ones are pruned first)
    browser_reading_copy_kb: int = 300  # offline copy per reading-list item (Markdown + plain text)
    browser_engine: str = "chromium"  # chromium = live pages in headless Chromium (Playwright) | reader = reader mode only
    browser_engine_tabs: int = 6  # live Chromium tabs at once
    browser_engine_idle_s: int = 600  # a live tab nobody watches is closed after this
    browser_engine_stop_s: int = 300  # Chromium stops this long after its last tab closed
    browser_audio: str = "local"  # local = live tabs play sound on the computer running NEURONYX | off = muted
    browser_easylist_url: str = "https://easylist.to/easylist/easylist.txt"
    browser_easyprivacy_url: str = "https://easylist.to/easylist/easyprivacy.txt"

    # ---------------------------------------------------------- antivirus
    clamav_enabled: bool = True
    clamav_host: str = "127.0.0.1"
    clamav_port: int = 13310
    clamav_timeout_s: float = 30.0

    # --------------------------------------------------------------- mail
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_starttls: bool = True
    smtp_ssl: bool = False
    mail_from: str = ""
    imap_host: str = ""
    imap_port: int = 993
    imap_username: str = ""
    imap_password: SecretStr = SecretStr("")
    imap_ssl: bool = True
    mail_send_limit_per_hour: int = 30

    # ------------------------------------------------------------- limits
    max_upload_mb: int = 200
    max_media_upload_mb: int = 4096
    max_image_mb: int = 12
    chat_image_max_mb: int = 20  # per picture attached in chat
    chat_images_per_message: int = 6
    chat_image_model_px: int = 1280  # longest side sent to the model (Gemma 3 works at 896 px internally)
    max_voice_mb: int = 8
    max_version_mb: int = 40
    voice_min_seconds: float = 5.5
    voice_max_seconds: float = 10.5

    # -------------------------------------------------------------- jobs
    workers: int = 4
    job_max_attempts: int = 3
    job_heartbeat_s: float = 5.0
    job_stale_s: float = 45.0
    job_sweep_s: float = 20.0
    run_workers: bool = True  # set False when running `python -m neuronyx worker` separately

    @field_validator("general_chain", "coding_chain", "vision_chain", mode="before")
    @classmethod
    def _chains(cls, value: Any) -> Any:
        return _split_csv(value)

    @field_validator("general_chain", "coding_chain", "vision_chain")
    @classmethod
    def _known(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for name in value:
            low = name.lower()
            if low not in KNOWN_PROVIDERS:
                raise ValueError(f"unknown provider {name!r}; choose from {', '.join(KNOWN_PROVIDERS)}")
            if low not in cleaned:
                cleaned.append(low)
        return cleaned

    @model_validator(mode="after")
    def _paths(self) -> "Settings":
        if not self.data_dir.is_absolute():
            self.data_dir = (ROOT_DIR / self.data_dir).resolve()
        return self

    # ----------------------------------------------------------- helpers
    @property
    def tls_enabled(self) -> bool:
        return bool(self.ssl_certfile and self.ssl_keyfile)

    @property
    def secure_cookies(self) -> bool:
        if self.cookie_secure is not None:
            return self.cookie_secure
        return self.tls_enabled or self.force_https

    @property
    def is_test(self) -> bool:
        return self.env == "test"

    def provider_configured(self, name: str) -> bool:
        if name == "gemma":
            return bool(self.gateway_base_url)
        if name == "qwen":
            return bool(self.qwen_base_url)
        if name == "claude":
            return bool(self.anthropic_api_key.get_secret_value()) or self.anthropic_use_profile
        if name == "openai":
            return bool(self.openai_api_key.get_secret_value())
        if name == "gemini":
            return bool(self.gemini_api_key.get_secret_value())
        return False

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_host and (self.mail_from or self.smtp_username))

    @property
    def imap_configured(self) -> bool:
        return bool(self.imap_host and self.imap_username)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
