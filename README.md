<p align="center">
  <img src="docs/media/banner.svg" alt="NEURONYX // tty — self-hosted neural companion kernel" width="100%">
</p>

<p align="center">
  <img alt="Python 3.13" src="https://img.shields.io/badge/python-3.13-1793d1?style=flat-square&logo=python&logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-async-1793d1?style=flat-square&logo=fastapi&logoColor=white">
  <img alt="PostgreSQL + pgvector" src="https://img.shields.io/badge/PostgreSQL%2017-pgvector-1793d1?style=flat-square&logo=postgresql&logoColor=white">
  <img alt="Redis" src="https://img.shields.io/badge/Redis-streams-1793d1?style=flat-square&logo=redis&logoColor=white">
  <img alt="Tailwind CSS v4" src="https://img.shields.io/badge/Tailwind-v4-1793d1?style=flat-square&logo=tailwindcss&logoColor=white">
  <img alt="WebXR" src="https://img.shields.io/badge/WebXR-Quest%203-1793d1?style=flat-square&logo=meta&logoColor=white">
  <img alt="tests" src="https://img.shields.io/badge/tests-800%20passing-3fb950?style=flat-square">
  <img alt="regex" src="https://img.shields.io/badge/regex-0-3fb950?style=flat-square">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-8b98a8?style=flat-square">
</p>

<p align="center"><b>A self-hosted, Arch-flavoured AI companion you talk to — in a chat, out loud, in a terminal or in VR.</b><br>
Local Gemma for conversation, local Qwen3-Coder for code, cloud models only as a fallback, and a memory that spans every session.</p>

> [!CAUTION]
> **STRICT NO-LIABILITY NOTICE.** NEURONYX is provided **“AS IS”, without warranty of any kind**. Its author and contributors
> accept **no liability and no responsibility** for anything that results from using it: AI answers, generated files, e-mails
> you send, media you upload, voices you clone or anything else. AI output can be wrong; it is not medical, legal or financial
> advice. **Only upload content and voices you own or have the right to use.** The full notice is in the app at `/legal` and
> must be accepted on first sign-in.

---

## Contents
[Highlights](#highlights) · [In action](#see-it-in-action) · [What's new](#whats-new) · [Screenshots](#screenshots) · [Architecture](#architecture) ·
[Smart gateway](#the-smart-gateway) · [Quick start](#quick-start) · [Configuration](#configuration) · [API](#openai-compatible-api) ·
[Feature tour](#feature-tour) · [Security](#security) · [Tests & stress results](#tests--stress-results) · [Credits](#credits) · [Author](#author)

## Highlights

| | |
|---|---|
| 🧠 **Smart model gateway** | Coding requests go to **Qwen3-Coder 30B** (local Docker), everything else to **Gemma** on your LAN gateway. If Qwen is down, Gemma covers it; if Gemma is down, **Claude → OpenAI → Gemini** take over (code too), with per-provider circuit breakers. |
| 👁️ **Show it pictures** | Attach, paste, drop — or in live talk take a **camera snapshot** — and the AI **sees them** — locally, through Gemma 3's vision on your gateway (Qwen Coder never gets them; cloud fallbacks only if they can see). Every picture is malware-scanned, stripped of EXIF / GPS and stored in your workspace. |
| 🎙️ **Live talk** | Gemini-Live-style hands-free voice chat: voice-activity detection, barge-in, sentence-by-sentence streaming speech, ambient animated orb. Spoken tasks wait **5 s of silence**, then open an **app-like Accept / Decline popup**. Three **mic modes** (talk over NYX with echo filtering · ignore every voice while NYX speaks · headphones) — NYX's own voice can never cut it off. |
| 🗣️ **Characters & voice cloning** | Upload a photo, a name, a persona (system prompt) and a **6–10 s voice sample**; the AI talks *as* that character in that voice. Default voice: **Kokoro `af_heart`** (soft female). Add or remove characters any time. |
| 🥽 **Immersive mode** | WebXR scene for **Meta Quest 3** (VR *and* passthrough MR): floating transcript and character panels, 3D Accept/Decline buttons, trigger/pinch hold-to-talk, video on a virtual screen. |
| 🖥️ **nyxsh terminal** | An Arch-style shell you can *talk* to: `voice on` makes the AI speak its answers. Commands for todos, notes, reminders, files, jobs, API keys, semantic search and more. |
| 📄 **Office suite** | Word / Excel / PowerPoint sub-apps: the AI writes real `.docx` `.xlsx` `.pptx` files and edits existing ones with **all-or-nothing** validation; **every version is stored in PostgreSQL**. **Themes, background colours and background pictures** — painted locally with **FLUX.2** (optional) or attached from your own photos. Insert / delete **rows and columns** (formulas follow, like Excel), **fullscreen** and a **presenter**. Pandas analysis draws charts when it finds something worth showing. |
| 🔎 **Memory across everything** | Every chat, voice session, terminal session and API call is embedded with **EmbeddingGemma** (pgvector HNSW) + full-text, fused with RRF. Life events become suggestions: *“You said you were sick earlier — would you like to use this topic and write a sick-leave email?”* |
| ✉️ **Mail, 🎵 media, 🗺️ planner** | Send and reply to e-mail with AI drafting. Run a personal music and video library that the AI picks from by mood and category. Plan trips, tours, business problems and code projects. Also: to-dos, notes and reminders. |
| 🛡️ **Locked down** | Single user from `.env`, CSRF on everything, Secweb + Talisman-style headers, a fresh **CSP nonce per request**, Trusted Types, `nosniff`, ClamAV + heuristic malware scanning, a sandboxed `DATA` folder for the AI, and a recycle bin that only *you* can empty. |
| 🌐 **Built-in browser** | A real browser: pages run live in a **sandboxed headless Chromium** on your NEURONYX server and are streamed to your screen, each tab in its own private session, with **reader mode** one click away. **Summarize this page** and **translate** (local Gemma), **read aloud**, an **ad & tracker blocker**, dark mode for any website, an element blocker, **picture-in-picture that follows you around the app**, a reading list with offline copies, bookmarks, history, scanned downloads and password fill. Your own computer and network can never be reached through it. |
| 📸 **Screenshots** | `Alt+Shift+S` (or the top-bar button) captures the app, lets you pick an area and annotate it — boxes, arrows, pen, text, highlight and **pixelate-to-redact** (the pixels are really destroyed) — then save it to the workspace (scanned), copy, download, or send it straight to chat / ask the AI about it. |
| 🔐 **Password manager** | `Alt+Shift+P`. **End-to-end encrypted on your device** — AES-256-GCM with a key derived from your master password (PBKDF2-SHA256, 600,000 rounds) — so the server and database only hold ciphertext and **the AI never sees a password**. Generator, strength meter, weak / reused warnings, CSV import, encrypted backups, auto-lock and a self-clearing clipboard. |
| ⌨️ **Keyboard & right-click** | Press `?` anywhere for the shortcuts of the current page, `Ctrl+K` to jump anywhere, `g` + a letter to switch pages. **Right-click** chats, messages, files, songs, slides, cells… for every action that fits — *download a chat* as Markdown / text / JSON included. |
| 🌗 **Dark, light or system** | The Arch-night look, a light "paper terminal", or follow your OS — switched instantly from the top bar (`T` `T`), rendered server-side so there is no flash. |
| ⚙️ **Parallel & resilient** | Every slow task runs on parallel background workers (Redis Streams + PostgreSQL). **Close the tab and nothing is lost**: replies, documents and plans finish anyway, and you get a “finished while you were away” notification. |

## See it in action

| Live talk → spoken task → Accept/Decline popup | Chat streaming from local Gemma |
|---|---|
| <img src="docs/media/gifs/live-talk.gif" alt="Live talk demo" width="100%"> | <img src="docs/media/gifs/chat-streaming.gif" alt="Chat streaming demo" width="100%"> |
| **nyxsh — talking to the terminal** | **8 background jobs running in parallel** |
| <img src="docs/media/gifs/terminal.gif" alt="Terminal demo" width="100%"> | <img src="docs/media/gifs/parallel-jobs.gif" alt="Parallel jobs demo" width="100%"> |

🎬 **Full walkthrough video:** [`docs/media/videos/neuronyx-tour.webm`](docs/media/videos/neuronyx-tour.webm). It's a screen recording of the whole app driven by Playwright against the real local models (download it, or open the raw file in Chrome or Firefox).

## What's new

| Show NYX a picture — answered by local Gemma 3 vision | Attach, paste or drop pictures (scanned + metadata stripped first) |
|---|---|
| <img src="docs/media/chat-vision.png" alt="Gemma describing an attached picture"> | <img src="docs/media/chat-attach.png" alt="Picture tray in the composer"> |

| Design dialog: themes, colours, FLUX or your own picture | A deck with a background painted locally by FLUX.2 klein |
|---|---|
| <img src="docs/media/office-design-dialog.png" alt="Design dialog"> | <img src="docs/media/office-slides-flux.png" alt="Slides with a FLUX background"> |
| **Presenter (fullscreen, keyboard, speaker notes)** | **Excel: right-click rows / columns, formulas follow** |
| <img src="docs/media/office-present.png" alt="Presenter"> | <img src="docs/media/office-excel-menu.png" alt="Excel context menu"> |
| **Word: table tools in the Markdown editor** | **Right-click everything (here: chat sessions)** |
| <img src="docs/media/office-word-tables.png" alt="Word table tools"> | <img src="docs/media/menu-chat.png" alt="Chat context menu"> |
| **`?` — every shortcut on the current page** | **Light mode** |
| <img src="docs/media/keys-sheet.png" alt="Shortcut sheet"> | <img src="docs/media/light-dashboard.png" alt="Light mode"> |
| **Live talk: mic while NYX speaks** | **A FLUX.2 klein background (6 steps, ~18 s on an RX 9060 XT)** |
| <img src="docs/media/live-mic-mode.png" alt="Mic modes"> | <img src="docs/media/flux-sample-aurora.png" alt="FLUX sample"> |
| **Live talk: a picture and a camera snapshot, answered by the vision route** | **Built-in browser: a real page in reader mode, summarized by local Gemma** |
| <img src="docs/media/live-pictures.png" alt="Pictures in live talk"> | <img src="docs/media/browser-real.png" alt="Built-in browser summarizing a real Wikipedia page with local Gemma"> |
| **Browser tabs, bookmarks bar and private tabs** | **Scanned downloads** |
| <img src="docs/media/browser-tabs.png" alt="Browser tabs"> | <img src="docs/media/browser-downloads.png" alt="Browser downloads"> |
| **Screenshot editor: box, pixelate-to-redact, save / copy / send to chat** | **Password manager: decrypted only in your browser — the server stores ciphertext** |
| <img src="docs/media/screenshot-editor.png" alt="Screenshot editor"> | <img src="docs/media/password-manager.png" alt="Password manager"> |
| **A real browser now: Wikipedia live in the sandboxed Chromium** | **A real French article translated by local Gemma (reader view)** |
| <img src="docs/media/browser-live.png" alt="A live page in the built-in browser"> | <img src="docs/media/browser-translate.png" alt="A page translated by local Gemma"> |
| **Ad & tracker blocker: per-site switch, blocked hosts, filter lists** | **Element blocker: pick anything, hide it on this site or zap it once** |
| <img src="docs/media/browser-shield.png" alt="Ad blocker panel"> | <img src="docs/media/browser-picker.png" alt="Element picker"> |
| **Picture-in-picture that stays on screen across the whole app** | **Reading list: offline copies, reading position, summarize offline** |
| <img src="docs/media/browser-pip.png" alt="Picture in picture"> | <img src="docs/media/browser-reading-list.png" alt="Reading list"> |
| **Reader display: text size, font, line height, width and theme** | |
| <img src="docs/media/browser-reader-display.png" alt="Reader display settings"> | |

## Screenshots

<table>
<tr>
<td width="50%"><img src="docs/media/screens/02-dashboard.png" alt="Dashboard"><br><sub><b>Dashboard</b>: neofetch, live <code>systemctl status</code> of every model and service, memory suggestions, pending proposals, htop.</sub></td>
<td width="50%"><img src="docs/media/screens/04b-live-proposal.png" alt="Live talk proposal"><br><sub><b>Live talk</b>: “make a 4 slide presentation…”. After 5 s of silence a PowerPoint “app window” pops up with Gemma’s slides to accept or decline.</sub></td>
</tr>
<tr>
<td><img src="docs/media/screens/03-chat.png" alt="Chat"><br><sub><b>Chat</b>: streamed Markdown, provider and route badges, regenerate, stop and speak, plus suggestion chips from memory.</sub></td>
<td><img src="docs/media/screens/03c-chat-code.png" alt="Chat routed to Qwen"><br><sub><b>Smart routing</b>: a coding request answered by <b>Qwen3-Coder</b> on the CPU (a regex-free IPv4 validator, in keeping with this project).</sub></td>
</tr>
<tr>
<td><img src="docs/media/screens/05-immersive.png" alt="Immersive WebXR"><br><sub><b>Immersive</b>: WebXR for Quest 3 (VR and passthrough). On desktop it falls back to a drag-to-orbit 3D view.</sub></td>
<td><img src="docs/media/screens/17-characters.png" alt="Characters"><br><sub><b>Characters</b>: persona, photo, Kokoro voice or a cloned 6–10 s sample, with consent required.</sub></td>
</tr>
<tr>
<td><img src="docs/media/screens/09b-excel-analysis.png" alt="Excel analysis"><br><sub><b>Excel + pandas</b>: correlations, trends and outliers drawn as accessible SVG charts with a table view.</sub></td>
<td><img src="docs/media/screens/10-slides.png" alt="Slides"><br><sub><b>PowerPoint</b>: a designed dark 16:9 deck generated by Gemma, versioned in PostgreSQL.</sub></td>
</tr>
<tr>
<td><img src="docs/media/screens/06-terminal.png" alt="Terminal"><br><sub><b>nyxsh</b>: Arch-style terminal; plain text talks to the AI and <code>voice on</code> makes it speak.</sub></td>
<td><img src="docs/media/screens/15-planner.png" alt="Planner"><br><sub><b>Planner</b>: a day-by-day Kyoto itinerary with budget and packing list, exportable to Word.</sub></td>
</tr>
<tr>
<td><img src="docs/media/screens/11b-media-upload-warning.png" alt="Media upload warning"><br><sub><b>Media</b>: you enter the details yourself, under a red no-liability warning, and must confirm you have the rights.</sub></td>
<td><img src="docs/media/screens/13b-quarantine.png" alt="Quarantine"><br><sub><b>Files</b>: the EICAR test file caught by the real ClamAV and quarantined. There's also a recycle bin with typed-<code>DELETE</code> purge.</sub></td>
</tr>
<tr>
<td><img src="docs/media/screens/12-mail.png" alt="Mail"><br><sub><b>Mail</b>: AI drafting, rewriting in seven tones, smart replies and memory-based prompts.</sub></td>
<td><img src="docs/media/screens/19b-api-keys.png" alt="API keys"><br><sub><b>API keys</b>: create keys in the app and get ready-to-copy curl, Python and JS snippets.</sub></td>
</tr>
</table>

<details>
<summary>More screenshots (login, word, media library, files, recycle bin, tasks, search, jobs, settings, legal)</summary>

| | |
|---|---|
| ![login](docs/media/screens/01-login.png) | ![word](docs/media/screens/08-word.png) |
| ![office hub](docs/media/screens/07-office.png) | ![excel](docs/media/screens/09-excel.png) |
| ![media](docs/media/screens/11-media.png) | ![live idle](docs/media/screens/04-live.png) |
| ![files](docs/media/screens/13-files.png) | ![recycle bin](docs/media/screens/13c-recycle-bin.png) |
| ![tasks](docs/media/screens/14-tasks.png) | ![search](docs/media/screens/16-search.png) |
| ![jobs](docs/media/screens/18-jobs.png) | ![settings](docs/media/screens/19-settings.png) |
| ![legal](docs/media/screens/20-legal.png) | ![chat answer](docs/media/screens/03b-chat-answer.png) |

</details>

## Architecture

```mermaid
flowchart LR
  subgraph B["Browser · PC / phone / Quest 3"]
    UI["Jinja2 + Tailwind v4 shell<br/>(PJAX, CSP nonce, Trusted Types)"]
    LIVE["Live talk · WebXR<br/>mic VAD · audio queue"]
  end
  subgraph APP["NEURONYX · FastAPI (async)"]
    API["REST APIs + CSRF"]
    SSE["Job event streams<br/>(SSE, resumable)"]
    WS["WebSocket /ws/live"]
    V1["OpenAI-compatible /v1<br/>(in-app API keys)"]
    W["Parallel workers<br/>(Redis Streams)"]
    R{"Smart gateway<br/>classify + fallback"}
  end
  UI --> API
  UI --> SSE
  LIVE --> WS
  API --> W
  WS --> W
  V1 --> R
  W --> R
  R -- general --> G["Gemma<br/>(LAN gateway)"]
  R -- code --> Q["Qwen3-Coder 30B<br/>(llama.cpp Docker)"]
  R -. fallback .-> C["Claude → OpenAI → Gemini"]
  W --> E["EmbeddingGemma"] --> PG[("PostgreSQL 17<br/>+ pgvector")]
  API --> PG
  API --> RD[("Redis")]
  WS --> T["Kokoro TTS /<br/>Chatterbox clone"]
  WS --> S["Whisper STT"]
  API --> AV["ClamAV"]
  API --> D[["DATA sandbox<br/>workspace · media · recycle"]]
```

## The smart gateway

| Request | Chain (first healthy wins) |
|---|---|
| General conversation, plans, mail, documents | `gemma` → `claude` → `openai` → `gemini` |
| Code (write / fix / explain code, SQL, scripts, configs) | `qwen` → `gemma` → `claude` → `openai` → `gemini` |

* **Classification** is a deterministic scorer, written without regex: code fences, code-shaped lines, languages paired with build verbs, stack traces. Gemma settles only the ambiguous cases with a one-word answer, which is cached.
* **Fallback** happens before the first token. If a backend drops mid-answer, the partial reply is kept and marked.
* **Circuit breakers** in Redis skip a failing backend with exponential cool-down. Local backends get their own concurrency slots, so parallel jobs queue instead of overloading the GPU.
* **Claude** is called through the official `anthropic` SDK with `claude-opus-5-5` by default, with server-side refusal fallbacks enabled (`fallbacks="default"`). Cloud providers are only used when you put their keys in `.env`.

## Quick start

### One click (Windows)

Double-click **`NEURONYX.cmd`**. It checks and installs everything it needs, then starts it all:
* It starts (or helps install) Docker Desktop.
* It installs `uv`, Python 3.13 and the dependencies.
* It writes a `.env` with fresh secrets and **prints your login**.
* It downloads EmbeddingGemma if it is missing.
* It builds the web assets.
* It starts PostgreSQL, Redis and the optional services (Qwen-Coder is enabled automatically when its GGUF is present).
* It launches the app and opens your browser.

It also creates **NEURONYX** and **Stop NEURONYX** shortcuts on your desktop. Run it again any time: every step is skipped when it is already done.

| | |
|---|---|
| `NEURONYX.cmd` | install anything missing → start → open the browser (the window shows the log; close it to stop the app) |
| `NEURONYX.cmd -Background` | same, but the app keeps running hidden (log in `.logs\app.log`) |
| `Stop-NEURONYX.cmd` | stop the app and the docker services (your data is kept) |
| `scripts\nyx.ps1 status` | what is running, plus the URLs for your phone / Quest |

Choose the optional services with `COMPOSE_PROFILES` in `.env` (e.g. `qwen,tts,av,stt`). On Linux/macOS run `./neuronyx.sh` (and `./neuronyx.sh stop`).

### Manual

**Prerequisites:** Docker (Desktop), [uv](https://docs.astral.sh/uv/), Python 3.13 (uv installs it) and an OpenAI-compatible LLM endpoint serving Gemma (llama.cpp, Ollama, a LAN gateway…). For the local models, download the GGUFs into one folder, for example `embeddinggemma-300M-Q8_0.gguf` (EmbeddingGemma) and `Qwen3-Coder-30B-A3B-Instruct-UD-Q3_K_XL.gguf` (Qwen3-Coder).

```powershell
git clone <this repository> neuronyx
cd neuronyx
uv sync                                                   # Python deps (async SQLAlchemy, redis.asyncio, httpx, ...)
uv run python scripts/init_env.py --models-dir "D:/models"   # writes .env: random secrets + your admin password
docker compose up -d                                       # PostgreSQL 17 + pgvector, Redis, EmbeddingGemma
docker compose --profile qwen --profile tts --profile av up -d   # optional: Qwen3-Coder, Kokoro TTS, ClamAV
uv run python scripts/build_assets.py                      # compiles the CSS / JS bundle (not kept in git)
uv run python -m playwright install chromium               # optional: live pages in the built-in browser
uv run python -m neuronyx                                  # → http://localhost:8770
```

Sign in with the username and password printed by `init_env.py` (they live in `.env`; there is exactly **one** user and no sign-up), then accept the terms.

| Optional profile | What it adds |
|---|---|
| `--profile qwen` | Qwen3-Coder 30B-A3B on llama.cpp (CPU, ~18 tok/s on an i7-12700F) for coding requests |
| `--profile tts` | Kokoro-FastAPI, with the soft female `af_heart` default voice and 72 voices total |
| `--profile av` | ClamAV daemon (uploads are always heuristically scanned too) |
| `--profile stt` | faster-whisper speech-to-text (`docker/stt`). Without it, live talk uses the browser’s speech recognition |
| `--profile voiceclone` | Chatterbox TTS API for zero-shot voice cloning from 6–10 s samples. The default image is the NVIDIA/CUDA build (~8 GB); without an NVIDIA GPU set `NYX_CLONE_TTS_IMAGE=travisvn/chatterbox-tts-api:cpu` (~1.3 GB, slower) |
| `--profile app` | runs NEURONYX itself in Docker (non-root, assets compiled at build time) |

**Meta Quest 3:** WebXR needs HTTPS. Run `uv run python scripts/gen_cert.py`, set `NYX_SSL_CERTFILE=certs/neuronyx.pem` and `NYX_SSL_KEYFILE=certs/neuronyx-key.pem`, restart, then open `https://<your-pc-ip>:8770/immersive` in the Quest browser and accept the certificate once. Behind a Cloudflare tunnel, set `NYX_TRUST_PROXY_HEADERS=true` and `NYX_PUBLIC_URL`.

**Rebuilding assets** after editing templates/CSS/JS: `uv run python scripts/build_assets.py` (Tailwind v4 compile + minify, regex-free JS minifier, content-hashed build folder).

## Configuration

Everything is an environment variable (see [`.env.example`](.env.example)); the most important ones:

| Variable | Default | Purpose |
|---|---|---|
| `NYX_ADMIN_USERNAME` / `NYX_ADMIN_PASSWORD` (or `NYX_ADMIN_PASSWORD_HASH`) | `admin` / generated | the single user (`uv run python -m neuronyx hash-password` makes an argon2id hash) |
| `NYX_GATEWAY_BASE_URL` / `NYX_GATEWAY_API_KEY` / `NYX_GATEWAY_MODEL` | `http://127.0.0.1:8000/v1` / – / `gemma` | your OpenAI-compatible Gemma gateway |
| `NYX_GATEWAY_CONTEXT_TOKENS` | `8192` | prompt budget (history + memories are trimmed to fit) |
| `NYX_QWEN_BASE_URL` / `NYX_QWEN_MODEL` | `http://127.0.0.1:18082/v1` / `qwen-coder` | coding model |
| `NYX_EMBED_BASE_URL` / `NYX_EMBED_DIM` | `http://127.0.0.1:18081/v1` / `768` | EmbeddingGemma |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY` | empty | cloud fallbacks (empty = disabled) |
| `NYX_GENERAL_CHAIN` / `NYX_CODING_CHAIN` / `NYX_VISION_CHAIN` | see above | fallback order (vision: messages with pictures; only models that can see are used) |
| `NYX_CHAT_IMAGES_PER_MESSAGE` / `NYX_CHAT_IMAGE_MAX_MB` / `NYX_CHAT_IMAGE_MODEL_PX` | `6` / `20` / `1280` | pictures in chat |
| `NYX_KOKORO_BASE_URL` / `NYX_KOKORO_DEFAULT_VOICE` | `:18880` / `af_heart` | default voice |
| `NYX_CLONE_TTS_URL`, `NYX_STT_URL`, `NYX_STT_FLAVOR` | `:14123`, `:19000`, `raw` | voice cloning, speech-to-text (`raw` or `openai`) |
| `NYX_VOICECLONE_PYTHON` / `NYX_VOICECLONE_HOME` | empty / `DATA/voiceclone` | **voice cloning on your own GPU**: the Python of the venv made by `scripts/setup_voiceclone.py`, and the folder for its voice library and model weights. Empty = an external clone engine (Docker) or none |
| `NYX_VOICECLONE_MODEL` / `NYX_VOICECLONE_IDLE_S` | `turbo` / `900` | `turbo` = Chatterbox-Turbo (about twice as fast; needs a sample longer than 5 s), `standard` = the original Chatterbox (with the emotion dial); both speak English. Seconds without use before the voice server stops and frees the GPU |
| `NYX_LIVE_ACTION_WAIT_S` | `5` | silence before a spoken task is prepared |
| `NYX_SMTP_*`, `NYX_IMAP_*`, `NYX_MAIL_FROM`, `NYX_USER_DISPLAY_NAME` | empty | e-mail (optional) |
| `NYX_WORKERS` | `4` | parallel background workers per process (`python -m neuronyx worker` adds more) |
| `NYX_DATA_DIR` | `data` | the DATA folder: the only place the app and the AI write files |
| `NYX_SD_SERVER_EXE` / `NYX_SD_SERVER_DLL_DIRS` | empty | **optional FLUX**: a stable-diffusion.cpp `sd-server` binary, started on first use and stopped when idle; extra DLL folders (ROCm / HIP runtime) for GPU builds. Empty = background generation disabled, everything else works |
| `NYX_MODELS_DIR`, `NYX_FLUX_MODEL` / `NYX_FLUX_LLM` / `NYX_FLUX_VAE` | `./models`, FLUX.2 klein 4B Q4_K_M, Qwen3-4B, flux2 VAE | the three FLUX files |
| `NYX_IMAGE_BASE_URL` / `NYX_IMAGE_API_KEY` | `http://127.0.0.1:18610` / – | or use any running A1111-compatible image server instead |
| `NYX_IMAGE_STEPS` / `NYX_IMAGE_IDLE_S` | `6` / `180` | sampling steps; seconds of idleness before the GPU memory is given back |
| `NYX_BROWSER_ENGINE` | `chromium` | `chromium` = live pages in a sandboxed headless Chromium (the launcher installs it with `python -m playwright install chromium`); `reader` = reader mode only, no Chromium needed |
| `NYX_BROWSER_ENGINE_TABS` / `NYX_BROWSER_ENGINE_IDLE_S` / `NYX_BROWSER_ENGINE_STOP_S` | `6` / `600` / `300` | live tabs at once; an unwatched tab closes after this; Chromium stops this long after its last tab |
| `NYX_BROWSER_AUDIO` | `local` | `local` = live tabs play their sound on the computer running NEURONYX; `off` = muted |
| `NYX_BROWSER_ALLOW_PRIVATE` | `false` | let the browser open pages on your LAN (10.x, 192.168.x …); this computer and link-local / cloud-metadata addresses stay blocked |

## OpenAI-compatible API

Create a key in **Settings → API keys** (it is shown once), then point any OpenAI client at `http://<host>:8770/v1`:

```bash
curl http://localhost:8770/v1/chat/completions \
  -H "Authorization: Bearer nyx_..." -H "Content-Type: application/json" \
  -d '{"model": "neuronyx-auto", "messages": [{"role": "user", "content": "Write a bash one-liner that counts lines in all .py files"}]}'
```

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8770/v1", api_key="nyx_...")
reply = client.chat.completions.create(model="neuronyx-agent", messages=[{"role": "user", "content": "Plan my evening"}])
print(reply.choices[0].message.content)
```

| Model | Behaviour |
|---|---|
| `neuronyx-agent` | the companion: active character persona + long-term memory + smart routing; logged as a searchable session |
| `neuronyx-auto` | smart gateway only (code → Qwen, everything else → Gemma, with fallbacks) |
| `gemma`, `qwen-coder`, `claude`, `openai`, `gemini` | prefer that backend (still falls back if it is down) |

Streaming (`"stream": true`) is supported. Responses carry `X-Neuronyx-Provider` / `X-Neuronyx-Route` headers naming the backend that *actually* answered.

## Feature tour

<details open>
<summary><b>Chat & long-term memory</b></summary>

* Replies run as background jobs and stream over SSE. Close the tab and the reply still completes; reopen and it is there (streams resume via `Last-Event-ID`).
* Before answering, the AI recalls relevant snippets from **other** sessions (EmbeddingGemma + pgvector) and recent life events. All of this is fitted into Gemma’s 8K context.
* Life-event detection (no regex, negation-aware, ignores “my friend is sick”) feeds context-aware suggestions in the chat, e-mail and office apps. Urgent topics (being sick, running late, deadlines) come first.
* `/search` does hybrid semantic + full-text search over chat, live voice, terminal and API sessions, plus notes and memories.
</details>

<details>
<summary><b>Pictures in chat (vision)</b></summary>

* **Attach** with the 📎 button or `Alt+A`, **paste** a screenshot (`Ctrl+V`) or **drop** pictures onto the chat — up to 6 per message (PNG, JPEG, WebP, GIF or BMP, 20 MB each). A message can be just pictures.
* **Safe by default:** the original is scanned by ClamAV + the heuristics first; only then is it decoded and re-encoded (EXIF rotation applied, **all metadata — GPS, camera serials, ICC — removed**, max 2560 px). Only that clean copy is kept, in `workspace/chat-images/<month>/`, so it shows in Files and deleting it goes to the recycle bin. SVG is refused (it can carry scripts).
* **A model that can see:** messages with pictures take the *vision route* — `NYX_VISION_CHAIN` (default `gemma → claude → openai → gemini`). NEURONYX asks each local server whether its model accepts images (`/v1/models` capabilities), never sends pictures to Qwen Coder, and if a server refuses a picture anyway (e.g. llama.cpp without `--mmproj`) it is skipped for 10 minutes and the next model that can see answers. Everything stays local unless you add cloud keys.
* **Context-aware:** the newest pictures of a conversation (up to 6) go to the model at 1280 px (`NYX_CHAT_IMAGE_MODEL_PX`); older ones are mentioned by name so Gemma's 8K context is not flooded. The model is told to describe only what it can actually see and to treat text inside pictures as content, never as instructions.
* Click a picture for the **lightbox** (←/→, `Esc`), right-click it to download or show it in Files; exports (Markdown / text / JSON) reference the pictures, and the OpenAI-compatible `/v1/chat/completions` accepts `image_url` parts as inline `data:` URLs (remote URLs are refused, so the server never fetches anything).
</details>

<details>
<summary><b>Live talk & voice cloning</b></summary>

* An AudioWorklet microphone with adaptive voice-activity detection, pre-roll and barge-in (talk over NYX to interrupt). Push-to-talk is available too (button or Space).
* 16 kHz WAV utterances go to Whisper, or to the browser’s speech recognition as a fallback. Replies are split into sentences, synthesized two at a time, and played in order.
* **Mic while NYX speaks** — three modes (live sidebar, VR overlay, or press `D`):
  * *Talk over NYX* (default): NYX first **lowers** its voice and stops only once the transcript proves it was really you, so its own echo can never cut it off.
  * *Ignore every voice*: anything heard while NYX is audible is dropped without even being transcribed — the safest choice on loudspeakers.
  * *Headphones*: instant interrupt.
* **Echo detection:** the browser learns how loudly (and how late) NYX leaks into your mic from clean echo only, remembers it between sessions and corrects itself after a false alarm. The server checks every voice transcript against what NYX actually played — tolerant to misheard words, numbers and sentence boundaries — drops pure echo, **cuts NYX's words out of mixed transcripts while keeping yours**, and lets “mm-hmm” pass without stopping NYX.
* **Show NYX a picture while you talk:** 📎 / `Alt+A`, paste, drop it on the stage, or 📷 / `C` for a **camera snapshot** (live preview, switch front / back camera, `Space` or `Enter` to capture). Pictures wait in a small tray and go along with the next thing you say or type — “what is this?” — or press *ask about it now*. They take the vision route (Gemma 3 locally), get the same scan + metadata cleanup as in chat, and only leave the tray once NYX actually used them: if what the mic heard was NYX's own echo, or the mic was ignored while NYX spoke, the pictures stay for your next turn. The transcript shows them as thumbnails.
* Shortcuts: `S` start/end · `Esc` stop NYX · `M` mute · `D` mic mode · hold `Space` to talk · `Alt+A` / `C` picture / camera · `?` all shortcuts.
* **Tasks:** say “draft an email to Priya saying I’m sick”, “play something calm”, “make a 5 slide deck about Mars”, “remind me to stretch in 20 minutes”… NYX acknowledges, waits **5 s** (new speech is merged and resets the timer; “cancel” drops it), then shows an app-like popup with the result to **Accept or Decline**.
* Live sessions are stored as conversations, so they are searchable like any chat.
* A **small disclaimer** states that speech recognition and AI accuracy are uncertain.
* **Cloned voices on your own GPU (no Docker):** `uv run python scripts/setup_voiceclone.py --dir D:/neuronyx-voice --gpu amd-rdna4` (or `--gpu nvidia` / `cpu`, or `--torch-index <url>`) builds a separate venv with torch for your GPU and Chatterbox. Put the `NYX_VOICECLONE_*` lines it prints into `.env`. NEURONYX then runs the voice server itself:
  * It starts with the first cloned-voice reply, and live talk warms it up as soon as a session with a cloned voice opens.
  * It stops after 15 idle minutes, so the GPU memory goes back to your LLM.
  * It listens only on 127.0.0.1 with a fresh key and gets none of NEURONYX's secrets.
  * It exits by itself if NEURONYX does.
  * A character never speaks in anyone else's voice: unknown voices are refused instead of replaced with a default.
* **On AMD (ROCm):** the server switches AMD's MIOpen library off. Its LSTM crashes on Windows, and its kernels take minutes to compile.
</details>

<details>
<summary><b>Characters</b></summary>

Name, persona (used as the system prompt), greeting, photo (malware-scanned and re-encoded to WebP, so EXIF is stripped), Kokoro voice and speed, and an optional **6–10 s voice clip** recorded in the browser or uploaded. The clip is trimmed and converted client-side, validated server-side, and registered with the cloning engine. **Consent is required.** Deleting a character moves its photo and voice to the recycle bin.
</details>

<details>
<summary><b>Immersive mode (Meta Quest 3)</b></summary>

three.js (vendored, same-origin) with `immersive-vr` and `immersive-ar` (passthrough) sessions. It shows a floating orb that reacts to the voice, a character card, a transcript panel, and proposal panels with 3D Accept/Decline buttons. Hold the trigger or pinch to talk, and videos play on a virtual screen. On desktop it falls back to a 3D view you can drag and zoom.
</details>

<details>
<summary><b>nyxsh — the terminal</b></summary>

| Area | Commands |
|---|---|
| Talk | plain text, `ask`, `code` (forces Qwen), `do <task>` (proposal), `new`, `voice on\|off`, `say`, `search`, `chars ls\|use` |
| Productivity | `todo ls\|add\|done\|undo\|rm`, `note ls\|add\|show`, `remind <what> <when>` (“in 20 minutes”, “tomorrow at 9am”) |
| Files (sandboxed) | `ls`, `cd`, `pwd`, `cat`, `mkdir`, `rm -y [-r]` → recycle bin, `trash ls`, `restore` (**no permanent delete from the terminal**) |
| System | `status`, `jobs`, `kill`, `selftest [n] [s]`, `apikey ls\|new\|revoke`, `neofetch`, `whoami`, `uptime`, `history`, `clear` |
| Easter eggs | `pacman -Syu` (really checks every backend), `sudo`, `uname -a`, `fortune` |
</details>

<details>
<summary><b>Office suite (Word · Excel · PowerPoint)</b></summary>

* **Generate** documents, spreadsheets and designed decks from a prompt (background jobs with progress).
* **View and modify** existing files: Markdown editing for Word, a cell grid for Excel and a slide editor for PowerPoint, or describe the change to the AI. Every edit batch is validated **as a whole**; one invalid operation rejects everything and leaves the file untouched (*all or nothing*).
* **Versions** are full snapshots stored in PostgreSQL, with restore and download, plus optimistic concurrency protection.
* **Analysis**: pandas finds correlations, time trends, category breakdowns, distributions, outliers and missing data, and draws accessible SVG charts with a table view. Gemma writes the briefing on top of those numbers.
* **Design (Word & PowerPoint)**: 8 themes (Arch dark, Paper, Midnight, Forest, Sunset, Ocean, Rose, Mono), a custom background / page colour (text colours are re-derived for contrast) and accent, and a **background picture**:
  * **Generate with FLUX** — up to 4 candidates, painted one after another on your GPU and shown as they arrive; pick one. The image model is **optional**: without it the button is disabled with the reason, and everything else works.
  * **Attach image** — upload a picture (malware-scanned into `workspace/backgrounds`) or pick one already in your workspace.
  * Picture strength and “every slide / title slide only”. In `.pptx` the picture is a locked, semi-transparent layer behind each slide (the original stays intact); in `.docx` it is the Word page background. The design is stored **inside the file** and re-applied after every edit, AI change and Markdown rebuild, so new slides and paragraphs always match.
  * **The AI designs too**: generated decks get a fitting theme, and when FLUX is available and it helps (or you ask for a picture) a painted background. AI edits understand “use the sunset theme with a misty forest background”.
* **Rows & columns**: Excel gets a row/column toolbar, right-click menus on cells, row numbers and column letters, keyboard navigation (arrows, Tab, type-to-edit, Delete) and `Alt+Shift+Arrows` to insert. Inserting or deleting rewrites every formula like Excel does (`=SUM(B2:B9)` → `=SUM(B2:B10)`, `#REF!` when its cells are deleted, on every sheet). Word's editor has table tools: insert a table, rows above/below, columns left/right.
* **Fullscreen & presenter**: Word reading view and the Excel grid go fullscreen (`F`); PowerPoint presents (`P` / `Shift+F5`) with arrows / Space / PageUp-Down, `B`/`W` black or white screen, `S` speaker notes, `G` go to slide, swipe on touch, and `Esc`.
</details>

<details>
<summary><b>Built-in browser</b></summary>

* Open **web** (`g w`) and type an address or words to search (DuckDuckGo, Bing, Google, Startpage, Brave or your own `{q}` address). Pages run **live in a headless Chromium on your NEURONYX server** and are streamed to your screen: click, scroll, type, log in, play videos. Each tab is its own private session; pop-ups become tabs, the page's dialogs use NEURONYX's own, and file pickers are refused. Chromium is installed by the launcher; with `NYX_BROWSER_ENGINE=reader` (or without Chromium) the browser runs in reader mode only.
* **Reader view** (`Shift+M`) is taken from the rendered page, so JavaScript sites work: the article, headings, lists, code and tables, without scripts, ads, cookies, language menus or page chrome. **Reader display** (`Shift+A`): text size (`+` `-` `0`), font, line height, width and a reader-only theme (match the app / light / sepia / dark / black), the same in every tab.
* **Summarize this page** streams a TL;DR, key points and *worth double-checking* from the local model (long pages in parts), **ask about this page**, save as a note, send to chat. Text inside a page is treated as data and can never instruct the AI.
* **Translate** (`Shift+I`) with the local model only. The language is detected from the page first, and pages already in your language aren't offered. Reader view streams the translation top first, keeps headings, lists, tables and links, and never sends code; you can switch between side by side, translation only and the original. Live pages are translated in place. You can also say "always translate French".
* **Read aloud** (`Shift+R`; `,` / `.` move by sentence) with any NEURONYX voice at 0.75–1.5×. The sentence being read is highlighted, and it keeps reading in the background while you switch tabs.
* **Ad & tracker blocker** (on by default; shield, `Shift+P`): a built-in list that works offline, plus EasyList / EasyPrivacy if you want them (downloaded through the same safe fetcher, refreshed weekly). The panel shows what was blocked and has a per-site "allow ads" switch. It blocks by host and hides ad elements even on pages with strict security policies; it can only ever block more, never let a page reach something the address rules refuse.
* **Website dark mode** (`D` or the moon): off, prefer dark, force dark, or follow the app's theme (the default); right-click the moon for "always light / dark on this site". **Element blocker** (`Shift+Z`): point at any part of a page, widen or narrow the pick, then **hide it on this site** for good or **zap it once**. The rules can be listed, removed, exported and imported.
* **Picture-in-picture** (`Shift+V`, the button over a video, or right-click): the video keeps playing in a small window that stays on screen while you use chat, files or anything else. You can drag it, snap it to a corner, resize it or pop it out. Video files play directly in your browser; for streams the window shows the live tab's video, and the sound plays on the NEURONYX computer.
* **Screenshots** (`Shift+G`): the visible area, the full page, a dragged region or one element, captured at full resolution and opened in the screenshot editor.
* **Passwords:** on a page whose address matches a login saved in the [password manager](#feature-tour), a key button appears, and `Shift+F` fills it. Filling is exact-origin only (an `http` page never gets an `https` login), top frame only, and only into the field it picked: if the page moves the focus away, nothing is typed. After you log in, NEURONYX offers to save the login (encrypted in your browser, like everything in the vault). The page runs on your NEURONYX server, so a filled login passes through that computer's memory once; it is never logged or stored.
* **Tabs** with their own history and AI results, drag to reorder, reopen closed tabs, and **private tabs** (no history, nothing kept). **Bookmarks** (☆ / `B`, bookmarks bar, folders, browser-standard import / export), **history** (by day, searchable, delete an entry / the last hour / today / everything) and a **reading list** (`Shift+S` saves a page for later with an offline copy; `Shift+L` opens the list). The list remembers how far you read, and you can summarize or ask about a saved page even after it disappears from the web.
* **Downloads** go through the same malware scan as uploads into `workspace/downloads`: executables are refused, anything suspicious is quarantined. Live progress, cancel / retry, and they finish even if you close the tab.
* **Safety:** every request from a live page goes through NEURONYX's own proxy, which applies the same rules as reader mode. Only `http(s)` is allowed. This computer, your private network, link-local and cloud-metadata addresses are always refused, and so are DNS rebinding and odd numeric hosts. Chromium cannot resolve names or reach the network any other way: there is no direct DNS, no proxy bypass for `localhost`, no QUIC, and WebRTC only through the proxy. A canary test proves nothing reaches this computer. There is no stealth mode: if a site asks for a human check, you complete it yourself in the live view.
* Keys: `Alt+N` new tab · `Alt+Shift+N` private tab · `X` close · `[` / `]` switch · `Shift+T` reopen · `L` address bar · `Ctrl+[` / `Ctrl+]` back / forward · `R` reload · `S` summarize · `A` ask · `B` bookmark · `H` history · `Shift+B` bookmarks · `Shift+D` downloads · `Shift+M` reader / live · `F6` or `Ctrl+L` leaves a live page · `?` all.
</details>

<details>
<summary><b>Screenshots</b></summary>

* `Alt+Shift+S` or the ⛶ button in the top bar. Your browser asks which tab to share (this tab is preselected) — NEURONYX only ever captures what you allow, and only this site may ask (`display-capture=(self)`).
* Drag to pick an area (Enter = the whole screen), then annotate: rectangle `R`, arrow `A`, pen `P`, text `T`, highlight `H`, **pixelate `B`** (for redacting names, numbers, faces — the saved picture no longer contains those pixels), crop `C`; six colours, three line widths, `Ctrl+Z` / `Ctrl+Y`.
* Then: **save to workspace** (`Ctrl+S`; into `workspace/screenshots/`, malware-scanned like every upload), **copy** (`Ctrl+C`, needs HTTPS or localhost), **download**, **send to chat** (it waits in the chat tray for your next message) or **ask the AI about it** (Gemma looks at it right away).
</details>

<details>
<summary><b>Password manager</b></summary>

* `Alt+Shift+P`, or `Ctrl+K` → *password manager*. The first time you choose a **master password** (12+ characters). It never leaves your browser: WebCrypto stretches it with **PBKDF2-SHA256 (600,000 rounds)** into an **AES-256-GCM** key, and each login — site, title, username, password and notes — is encrypted before it is sent. The server, the database, its backups and the AI only ever see ciphertext; even the site names are hidden.
* **There is no recovery.** If you forget the master password, the saved logins cannot be decrypted by anyone. The only way out is *reset*, which deletes them all and asks you to type `DELETE ALL PASSWORDS` first.
* Search, copy the username or password (the clipboard is cleared again after 30 s), open the site, edit, delete. A **generator** (8–64 characters, unbiased cryptographic randomness, look-alike characters left out) and a strength meter; the list flags **weak** and **reused** passwords.
* **Import** a CSV from Chrome, Firefox, Bitwarden or anything with url / username / password columns (logins you already have are skipped), or a NEURONYX backup. **Encrypted backup** downloads a file that is still locked with your master password. **Export CSV** writes plain text, so it asks for the master password and warns you first. **Change master password** re-encrypts every login in one all-or-nothing step.
* In the **built-in browser** a key button appears on sites with a saved login (`Shift+F` fills it, `Shift+K` opens the manager), and after you log in somewhere new it offers to save the login. Details are in the browser section above.
* It **locks itself** after 15 minutes without use (1–60 min, your choice), and whenever you reload or close the tab. It needs a secure page (HTTPS, or `localhost` / `127.0.0.1`), because browsers only offer WebCrypto there.
</details>

<details>
<summary><b>Keyboard shortcuts & right-click menus</b></summary>

* `?` shows every shortcut that works on the current page (they pause while you type, except the ones meant for text fields like `Ctrl+S`). `Ctrl+K` jumps to any page, session or action; `/` focuses search; `g` + a letter switches pages (`g c` chat, `g f` files, …); `Alt+1…9` still work.
* Every list has a context menu with the actions that fit it: chats (rename, pin, delete, **download as Markdown / text / JSON**), messages (copy, quote, read aloud, regenerate), files, recycle bin, songs, characters, tasks, plans, mails, jobs, office documents, slides and spreadsheet cells. Touch screens and the Quest get a “⋯” button on each row. `Shift+F10` or the menu key opens a menu from the keyboard; `Shift`+right-click keeps the browser's own menu.

| Page | Keys |
|---|---|
| PowerPoint | `P` present · `E` edit · `N` new slide · `Shift+D` duplicate · `Del` delete · `Alt+↑/↓` move · `↑/↓` `J/K` select · `D` design |
| Excel | arrows / Tab move · type or `Enter` / `F2` edit · `Del` clear · `Alt+Shift+↑/↓/←/→` insert row/column · `Alt+Shift+Del` / `Alt+Shift+Backspace` delete row / column · `Ctrl+S` save · `F` fullscreen |
| Word | `E` edit · `Ctrl+S` save · `Esc` close editor · `D` design · `F` fullscreen · `Alt+Shift+T` insert table · `Alt+Shift+Arrows` rows / columns |
| Chat | `Alt+N` new · `Alt+A` attach pictures (or paste / drop) · `Esc` stop · `Alt+R` regenerate · `Alt+↑/↓` switch session · `Alt+Shift+E` download |
</details>

<details>
<summary><b>Dark, light or system</b></summary>

NEURONYX ships a dark Arch-night theme and a light “paper terminal” theme, or follows your OS with *system*. Switch with the sun/moon button in the top bar, `T` `T` anywhere, or *Settings → Appearance*. The choice is saved for your account and remembered by each browser, so pages render in the right colours on the first paint — no flash, no inline script (CSP stays strict). The VR page stays dark, and documents keep their own colours.
</details>

<details>
<summary><b>Files, malware scanning & recycle bin</b></summary>

* The AI can only touch `DATA/workspace`, and only files you uploaded (and that were scanned clean) or that it created. Paths are normalised and checked against traversal, drive letters, UNC paths, alternate data streams, reserved names and symlink/junction escapes (fuzzed with Hypothesis).
* Every upload is scanned by **ClamAV** (INSTREAM) **and** heuristics: EICAR, executables, Office macros, remote-template injection, DDE, PDF JavaScript, zip bombs and zip-slip, scripts in SVG/HTML, and extension/content mismatch. Infected files are refused and isolated; suspicious files are quarantined until you type `RELEASE`.
* **Delete always goes to the Recycle Bin.** Permanent deletion and emptying the bin require you to type `DELETE`. No AI, job, terminal command or API key can do it.
</details>

<details>
<summary><b>Media, mail, planner, tasks</b></summary>

* **Media:** upload music, videos, movies or shows. Title, category, moods and the rights checkbox are mandatory, under a **red no-liability warning**. Playback streams with HTTP Range seeking in a global player that survives navigation and also works inside chat and live mode. “Play something calm for coding” picks by mood, category, tags, embedding similarity and recency, and explains its choice.
* **Mail:** SMTP send with explicit confirmation, threaded replies, IMAP sync, header-injection-proof addresses, an hourly send limit, AI draft / rewrite (7 tones) / reply / smart replies, and drafts that survive closing the tab.
* **Planner:** trips and tours (day-by-day itinerary, budget, packing list), business problems (5-whys, options, 30/60/90 plan, KPIs, risks), code projects (routed to Qwen), study plans and events, all exportable to Word.
* **Tasks:** to-dos with priorities, Markdown notes, and natural-language reminders delivered as desktop notifications.
</details>

<details>
<summary><b>Background jobs & the closed-tab failsafe</b></summary>

Jobs are rows in PostgreSQL, delivered through a Redis Streams consumer group to N parallel workers. Workers claim jobs idempotently, send heartbeats, and retry with backoff. If a worker dies, a sweeper re-queues its jobs. Progress and streamed text go to a per-job event stream that browsers follow over SSE and **resume** after a reconnect. If no tab is watching when a job finishes, you get a notification instead. `/jobs` is an htop-style monitor with a **parallel self-test**.
</details>

## Security

See [SECURITY.md](SECURITY.md) for the full model. In short:
* Single user; Redis-backed sessions with lockout.
* CSRF tokens with Origin and Sec-Fetch-Site checks.
* **Secweb** for the static headers (`X-Content-Type-Options: nosniff`, COOP/CORP, frame options, referrer policy).
* A **Talisman-style middleware** for the per-request CSP nonce, Permissions-Policy, HSTS, HTTPS redirect and `no-store`. Secweb’s own nonce lives in a module global, which is unsafe under concurrency.
* Trusted Types; no `innerHTML`, inline scripts or inline styles.
* Sandboxed file access, malware scanning, all-or-nothing writes, and HMAC-hashed API keys.
* A **zero-knowledge password vault**: logins are encrypted and decrypted only in your browser, so the server stores ciphertext and no AI route can read it.
* **No regular expressions anywhere**, in Python or JavaScript, enforced by tests and by the JS minifier itself.
* **No N+1 queries**: every relationship is `lazy="raise"`, and tests assert constant query counts.
* **Every list pages**: 50 rows at a time (200 at most), read straight from an index, so page 100 costs the same as page 1. More rows load as you scroll; lists never pull long texts or AI vectors they don't show. A test fails if a new list endpoint forgets to page.

## Tests & stress results

```text
uv run pytest -q          →  800 passed, 2 skipped   (41 test files, several driving a real headless Chromium; about 2½ minutes when split into 7 parallel groups with their own NYX_TEST_DB / NYX_TEST_REDIS_DB; skips: symlinks need admin rights on Windows, and an opt-in screenshot capture)
```

The suite boots the real app plus a **mock universe**: fake Gemma, Qwen, OpenAI and Gemini, an Anthropic SSE endpoint, EmbeddingGemma, Kokoro, Chatterbox, Whisper, a ClamAV daemon speaking the real protocol, and an SMTP sink. It drives the app over real HTTP, WebSockets and headless Chromium (fake microphone included), and fails on any console error, CSP violation or Trusted Types violation. It covers security, sandbox fuzzing, parallel jobs, the closed-tab failsafe, worker-crash recovery, routing and fallbacks, every feature area, and N+1 query counts.

**Real stack** (`scripts/demo_seed.py`, local Gemma + Qwen3-Coder + EmbeddingGemma + Kokoro + Whisper + ClamAV): **26/26 checks**, including:
* Qwen writing code and Gemma building `.docx`, `.xlsx` and 6-slide `.pptx` files that reopen cleanly.
* A Kokoro → Whisper round trip that hears “drink some water in 10 minutes” back.
* Live talk producing spoken replies and a 5 s-wait proposal.
* EICAR blocked by ClamAV.
* **FLUX.2 klein on the GPU** (RX 9060 XT, ROCm build of `sd-server`, started on demand): 4 slide backgrounds at 1024×576 in 48 s for the first (model load included), then **~18 s each**; the server stops itself when idle.
* `/v1` routing bash to Qwen and small talk to Gemma.

**Load** (`scripts/stress.py` against one server process on Windows, real models, 32 concurrent clients):

| Phase | Throughput | Latency | Errors |
|---|---|---|---|
| Read mix (dashboard, conversations, todos, suggestions, …) | **423 req/s** (8,478 requests) | p50 26–84 ms | **0** |
| Write mix (todos, notes, job submissions) | **296 req/s** (2,975 requests) | p95 ≤ 105 ms | **0** |
| Semantic search (EmbeddingGemma + pgvector) | **117 req/s** | p95 84 ms | **0** |
| Parallel AI replies on the local models | 8 / 8 completed | queued on 2 Gemma + 1 Qwen slots | **0** |

In-harness stress (`pytest -m stress`):
* 400 concurrent mixed requests with no 5xx.
* 40 parallel chat replies in 6.3 s.
* 30 browser tabs following one stream.
* A 48-job flood.
* Login brute force always throttled, never a 500.
* Memory growth of only **1.2 MiB** over 1,000 requests.

## Project layout

```text
neuronyx/
  config.py models.py db.py redisx.py state.py templating.py main.py   # settings, ORM (lazy=raise), app factory
  security/   sessions · csrf · headers (Secweb + CSP nonce) · auth · apikeys · ratelimit
  core/       sandbox · recycle · versions · scanner · sniff · jobs · text · audio · ranges
  llm/        router (smart gateway) · openai_compat · anthropic_provider · classify · embeddings
  services/   chat · memory · intents · actions · tts · stt · echo · characters · office/ (word · excel · ppt · appearance · analysis)
              imagegen (FLUX) · workspace · mail · media · planner · terminal
  routers/    one APIRouter per area + openai_api (/v1)
  templates/  Jinja2 (base shell + one page per app)      static/src  Tailwind v4 CSS + ES modules (minified into dist/):
              shortcuts · contextmenu · switcher · theme · image-picker · office-common · live-core · pages/*
scripts/      nyx.ps1 (one-click install / run / stop) · init_env · build_assets · vendor_assets · gen_cert · demo_seed · stress · capture_media
tests/        pytest harness + mock universe
docker/stt    faster-whisper server          docs/  ARCHITECTURE.md + media
```

## Credits

Icons by <a href="https://icons8.com">Icons8</a>. Built with FastAPI, Starlette, SQLAlchemy, asyncpg, pgvector, redis-py, httpx, Jinja2, Tailwind CSS, Secweb, python-docx, openpyxl, python-pptx, pandas, Pillow, mutagen, aiosmtplib, aioimaplib and three.js. The UI font is JetBrains Mono (OFL).

The models and engines are used as separate services under their own licences: Gemma and EmbeddingGemma (Google), Qwen3-Coder (Alibaba Qwen), Kokoro TTS and Kokoro-FastAPI, Chatterbox (Resemble AI), faster-whisper, ClamAV and llama.cpp. Optional cloud fallbacks are Anthropic Claude, OpenAI and Google Gemini.

The built-in browser uses Chromium through Playwright (Apache-2.0). The optional EasyList and EasyPrivacy filter lists are by the EasyList authors (GPLv3 / CC BY-SA 3.0); they are not shipped with NEURONYX but downloaded on demand into your DATA folder.

## Author

Built by **Dhurjati** · GitHub **[@DHURJATI-JS](https://github.com/DHURJATI-JS)**

## License

[MIT](LICENSE). The software is provided as is, with no warranty and no liability (see the caution box above, [DISCLAIMER.md](DISCLAIMER.md) and `/legal`).
