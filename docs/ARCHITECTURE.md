# NEURONYX — architecture & contributor contracts

> Single-user, self-hosted AI companion. FastAPI + Jinja2 + Tailwind v4, async SQLAlchemy 2 (asyncpg) on
> PostgreSQL 17 + pgvector, Redis (redis.asyncio), httpx, background workers on Redis Streams.

## Hard rules (enforced by tests)

1. **No regular expressions** anywhere in our Python *or* JavaScript. Python: no `import re`/`regex`
   (`tests/test_policy.py`). JS: no regex literals and no `RegExp` (`neuronyx/buildtools/jsmin.py` refuses to
   build them). Use `str.split/partition/find/startswith`, `shlex`, char scanning, `email.utils`, etc.
2. **No N+1 queries.** All relationships are `lazy="raise"`. List endpoints must use one query (JOIN /
   `selectinload` / grouped subqueries). In dev/test every response carries `X-Nyx-Queries`; tests assert it is
   constant as rows grow.
3. **Async everywhere.** Blocking libs (python-docx, openpyxl, python-pptx, pandas, Pillow, mutagen) run in
   `asyncio.to_thread`. HTTP uses the shared `state().http` (`httpx.AsyncClient`).
4. **Security.** Every JSON route depends on `security.auth.api_user` (session + CSRF for unsafe methods); every
   page on `page_user`. `/v1/*` uses `api_key_user`. Never use `innerHTML` (Trusted Types is enforced; build DOM with
   `core.h()`), never inline `<script>`/`style=""`/`on*=` in templates (CSP: nonce only). Page data goes in
   `{{ ui.page_data({...}) }}` (`<script type="application/json" id="page-data">`).
5. **The AI touches files only through `core/paths.workspace()`** (a `Sandbox` rooted at `DATA/workspace`).
   Deleting = `core.recycle` (moves to `DATA/.recycle`); permanent deletion only by an explicit user action.
6. **Uploads are scanned** with `core.scanner.scan_bytes/scan_path` before they are kept. `infected` → reject +
   quarantine; `suspicious` → quarantine (user can release); executables are rejected.
7. **Office edits are all-or-nothing** via `core.versions.save_document(rel, data, author=..., validate=fn)`,
   which also stores every version in `file_versions` (PostgreSQL BYTEA).
8. Long/expensive work runs as a **job** (`core.jobs.enqueue`). Jobs survive closed tabs, run in parallel, retry,
   and are recovered if a worker dies. Stream progress with `ctx.progress()` / `ctx.delta()` / `ctx.emit()`.
9. **Every list pages** with `core/paging.py`: `limit` (default 50, at most 200) and an opaque `cursor`; the answer
   carries `next_cursor` (null = that was all). It is keyset paging ("the rows after this one", answered from an
   index), never `OFFSET` and never a `COUNT(*)` to find the end. The sort order ends with the id, has an index in
   `models.py` (added to existing installs at startup by `db._add_missing_indexes`), and has no NULLs
   (`func.coalesce(col, FAR_FUTURE)`). Filters and searches run in SQL; a list never loads long text, big JSONB or
   vectors it does not show (`embedding` / `tsv` are deferred: use them in SQL only). In the browser use `pager.js`
   (`pager()` for lists, `allPages()` only where every row is truly needed, e.g. decrypting the vault).
   `tests/test_paging_endpoints.py` fails when a new GET route neither pages nor says why not.

## Layout

```
neuronyx/
  config.py            Settings (env NYX_*), get_settings()
  models.py            all tables (do not add columns without telling the integrator)
  db.py redisx.py state.py templating.py main.py __main__.py
  security/            sessions (Redis), csrf, headers (Secweb + Talisman-style CSP nonce), auth deps, apikeys, ratelimit
  core/                sandbox, paths, recycle, versions, scanner, sniff, jobs, text, audio, ranges
  llm/                 router (smart routing + fallbacks + circuit breaker), providers, embeddings, classify
  services/            domain logic; importing a module registers its job handlers + action kinds
  routers/             one APIRouter per area (pages + /api/*)
  templates/           base.html (shell), _macros.html (window, empty, liability, page_data)
  static/src/js/       ES modules: core.js md.js app.js player.js actions-ui.js speech.js ambient.js pages/*.js
  static/src/css/app.css   Tailwind v4 input (design tokens + nyx-* components)
tests/                 pytest harness (real app + mock universe), mock_tasks/<area>.py canned LLM answers
```

## Patterns

**Router**
```python
router = APIRouter()

@router.get("/things")                      # page
async def page(request: Request, session=Depends(page_user)):
    return render(request, "things.html", page="things", title="things")

@router.post("/api/things")                 # JSON (CSRF enforced by api_user on unsafe methods)
async def create(body: ThingIn, session=Depends(api_user)):
    async with session_scope() as db: ...
```
**Page JS** — `static/src/js/pages/<page>.js` exports `init(main, pageData)` and may return a cleanup function.
`app.js` loads it by the `page=` name passed to `render()` (allow-list in `app.js` `PAGES`).
Use `core.api()` (adds CSRF), `core.h()`, `core.toast()`, `core.confirmDialog({typed: "DELETE"})`, `core.JobStream`.

**LLM calls**: `state().router.complete(messages, route="general"|"code", max_tokens=...)`,
`complete_json(...)` (tolerates prose/fences, one repair retry), `stream(...)` (events: provider, delta,
fallback, interrupted, done). Put `TASK_ID: <name>` at the end of structured-task system prompts so the
mock universe (tests) can answer it from `tests/mock_tasks/<area>.py`.

**Jobs**
```python
@handler("office.generate")
async def generate(ctx: JobContext) -> dict:
    await ctx.progress(10, "outlining"); ...; return {"file_id": 3, "link": "/office/word/3"}
job_id = await enqueue("office.generate", {...}, title="Generate report.docx")
```
Browser: `new JobStream(jobId, {progress, delta, result, error, end})`; failsafe: results stay in DB,
`result.link` is shown in the "finished while you were away" notification.

**Actions** (AI proposals with Accept/Decline) — `services/actions.register(ActionSpec(kind, label, icon, app,
prepare, commit, discard, editable))`. `prepare(draft)` returns the preview dict, `commit(draft)` performs it
and returns `{"link": ...}`; `draft.preview` holds user edits for keys listed in `editable`.

| kind | app | preview contract | editable |
|---|---|---|---|
| `email.draft` | mail | `{to: [emails], to_name, cc: [], subject, body, reply_to_id?, note?}` | to, subject, body |
| `media.play` | player | `{item: MediaItem\|null, reason, alternatives: [{id,title,artist}], message?}` | — |
| `doc.create` | word | `{title, filename, markdown, tmp: "<tmp rel path>"}` | filename |
| `sheet.create` | excel | `{title, filename, sheets: [{name, columns, rows}], tmp}` | filename |
| `slides.create` | slides | `{title, filename, slides: [{title, bullets, notes}], tmp}` | filename |
| `plan.trip` / `plan.business` | planner | `{title, markdown, plan_id?}` | — |
| `todo.add` / `reminder.add` / `note.add` | tasks/notes | see `services/actions.py` | title… |

Intent params come from `services/intents.py` (`email.draft`: to, to_name, topic, reply, instructions;
`media.play`: kind audio|video, moods, genres, query; `doc/sheet/slides.create`: topic, request, (slides count);
`plan.trip`: destination, days, request; `plan.business`: problem).

**MediaItem JSON** `{id, kind: "audio"|"video", title, artist, category, moods, tags, description, mime, size,
duration_s, stream_url: "/api/media/{id}/stream", play_count, created_at}` — `player.js` plays it;
`POST /api/media/{id}/played` bumps the counter.

**Character JSON** `{id, name, persona, greeting, photo_url, voice_engine: "kokoro"|"clone", kokoro_voice,
has_voice, voice_seconds, clone_ready, speech_rate, accent, is_builtin}`; `GET /api/characters` →
`{characters, active_id}`; `POST /api/characters/{id}/activate`.

**TTS** `POST /api/tts {text, character_id?}` → audio bytes (`audio/mpeg` or `audio/wav`), header
`X-Nyx-Voice-Engine: clone|kokoro`; 503 when no engine is up (the browser then uses speechSynthesis).

**Live WebSocket** `/ws/live` (session cookie + `Origin` check + CSRF token in the first message):
client → `{"t":"hello","csrf","character_id","conversation_id?","tz"}`, binary WAV (one utterance, 16 kHz mono),
`{"t":"text","text"}`, `{"t":"interrupt"}`, `{"t":"cancel_action"}`, `{"t":"ping"}`;
server → `ready, transcript, assistant_start, delta, sentence, audio (+ next binary frame), assistant_end,
action_pending {seconds}, action_cancelled, action, error, status`. A detected task waits
`NYX_LIVE_ACTION_WAIT_S` (5 s) of silence before it is prepared; new speech resets the timer and is merged.
Echo control: the client sends its mic mode (`smart` | `ignore` | `headphones`) in `hello` / `duplex` / per
utterance; utterances carry an id the verdict echoes back. In `smart` mode a suspected barge-in only *ducks*
playback; the server's `EchoGuard` (services/echo.py) compares the transcript with what NYX actually played
(`playing` refreshes it), drops pure echo, strips echo out of mixed transcripts, and interrupts the reply only
for real speech. `ignore` drops anything heard while NYX was audible without transcribing it.

**Document design** — `services/office/appearance.py`: `Appearance(theme, background, accent, image, fade,
scope, prompt)` is stored in the file (`core_properties.category = "nyx:{json}"`, < 255 chars) and re-applied
by every edit path (`apply_ops`, `save_markdown`, AI edits) via `appearance.reapply`. `restyle()` is the one
entry point (dialog, AI design ops, generation). Slides: named `nyx-*` shapes are recoloured; the picture is a
locked `nyx-bg-image` picture behind everything with `a:alphaModFix`. Word: style + role-colour mapping, page
`w:background` (+ VML picture, pre-blended) and the original kept in a private relationship for re-blends.
Design ops (`set_theme`, `set_background`, `set_accent`, `generate_background`, `remove_background_image`)
ride in the same all-or-nothing batch; `generate_background` only runs inside jobs and paints *before* anything
is applied. `GET /api/office/themes`, `POST /api/office/files/{id}/appearance`, `GET …/background`.

**FLUX** — `services/imagegen.py`: optional. Managed mode starts stable-diffusion.cpp `sd-server` on first use
(`NYX_SD_SERVER_EXE`, DLL dirs, models from `NYX_MODELS_DIR`), one picture at a time on the GPU, idle stop,
stale-PID cleanup that verifies the process name. External mode: any A1111 `POST /sdapi/v1/txt2img` server.
`image.generate` job emits one `image` event per finished candidate (`token = "<job>:<index>"`, files in
`DATA/.tmp/images/<job>/`). `POST /api/images/generate` answers 503 with the reason when no model is available.

**Excel structure** — `insert_rows` / `insert_column` / `delete_rows` / `delete_column` move cells natively in
.xlsx (openpyxl) and rewrite formula references on every sheet with openpyxl's tokenizer (`shift_formula`).

**Pictures in chat** — `services/chat_images.py`: `POST /api/chat/images` (multipart, ≤ 6) scans the original
(`scan_path`), re-encodes a clean copy with Pillow (EXIF rotation baked in, metadata dropped, ≤ 2560 px) and stores
it via `store_upload` in `workspace/chat-images/<yyyy-mm>/`; `GET /api/chat/images/{id}?w=160|360|720` serves it
(thumbnails cached in Redis by sha256). `POST /api/chat/send {text, images: [file_id]}` validates ids in one query
and keeps them in `Message.meta["images"]`; the reply job sends the newest pictures (budget
`NYX_CHAT_IMAGES_PER_MESSAGE`) as `ImagePart`s (`ChatMessage.images`; OpenAI `image_url` parts / Anthropic image
blocks) and names the older ones. The router's `vision` route uses `NYX_VISION_CHAIN`, skips providers whose
`/v1/models` says they cannot take images (`Router.can_see`, cached), and demotes one that refuses a picture.
`GET /api/chat/vision` reports which models can see. Live talk: `images: [file_id]` rides on `text` and
`utterance_meta` messages; a turn with pictures always becomes a vision reply (no task detection), the server
answers `images_used {ids}` so the browser clears exactly those from its tray (echo / ignored utterances keep them).
Front end: `picture-tray.js` (tray, uploads, paste, drop, camera snapshot) is shared by chat and live talk.
Permissions-Policy allows `camera=(self)` for the snapshot; every other origin stays blocked.

**Built-in browser** — `services/browser.py` (address rules: http(s) only, odd numeric hosts refused, every resolved
address must be public; the request is pinned to the checked IP with Host + TLS SNI carrying the name, the socket
peer is re-checked, redirects are followed by hand and re-validated; summarize / ask jobs with map-reduce for long
pages, page text wrapped in `<page>` tags as untrusted data; a search engine's bot check is reported, never bypassed),
`services/webreader.py` (lxml reader → Markdown + plain text; drops scripts, page chrome and language menus; DuckDuckGo
results parser), `services/browser_library.py` (history upsert + cap, bookmarks, Netscape bookmark export / import,
suggestions), `services/browser_downloads.py` (`browser.download` job → `store_upload` into `workspace/downloads`),
`routers/browser.py` (`/browser`, `/api/browser/*`). Tables: `browser_visits`, `browser_bookmarks`,
`browser_downloads`. Front end: `pages/browser.js` (tabs with per-tab history and AI results, private tabs,
`about:history|bookmarks|downloads` pages). Lists page (see rule 9); the bookmarks bar, the folder names
(`/bookmarks/folders`), the star (`POST /bookmarks/lookup`, a POST so private addresses stay out of access logs) and
running downloads (`?active=true`) have small queries of their own. Exports read in batches from one snapshot.

**Browser engine (live pages)** — `services/browser_engine.py`: one `ENGINE` runs Playwright + headless Chromium on
its **own thread and event loop** (`ENGINE.call(fn, ...)` marshals a coroutine there; the engine never touches the
database, which stays on the app loop via `_app`). One incognito context per tab (service workers blocked), at most
`NYX_BROWSER_ENGINE_TABS`, an idle reaper, and Chromium stops when unused. **Network:** every context gets its own port
on `services/browser_proxy.py`, a forward proxy bound to 127.0.0.1 that resolves names itself, decides with
`browser.check_host()` (the same rules as reader mode), connects only to the checked address and re-checks the peer.
Chromium resolves nothing itself (`--host-resolver-rules=MAP * ~NOTFOUND`), loopback is proxied too
(`proxy_settings()` passes `<-loopback>` explicitly instead of trusting Playwright's default, which an env var can
switch off), and QUIC, DNS prefetch, background networking and non-proxied WebRTC UDP are off. Non-http(s) schemes are
refused by scheme-level request interception (not `route()`, which disables the HTTP cache). The exact `ip:port` test
allowlist only works with `NYX_ENV=test`. **Live view:** `/ws/browser` (`routers/browser_engine.py`): session cookie +
Origin, then a CSRF `hello` frame; binary screencast frames (`len(tab) | tab | jpeg`), input, dialogs, pop-ups → tabs,
downloads → the scanner. **Helper world:** `services/browser_world.js` runs in an isolated world in every frame (page
scripts cannot see or replace `window.__nyx`); the engine only calls names in `HELPERS`, and the HTTP route only
the smaller `PUBLIC_HELPERS` (picker, video list, element boxes; selectors checked by `selector_ok`). Logins are filled
only through `typeInto(origin, kind, value)`, which checks the origin, focuses the field, confirms the focus and
inserts the text in one task, so nothing the page does in between can redirect a password. Also `browser_blocker.py`
(host rules from a built-in list + EasyList / EasyPrivacy, element hiding as a user style sheet; consulted before the
address rules and only ever refuses more), `browser_translate.py` (local model, placeholders for links / code, page
text as untrusted data), `browser_reading.py` (reading list with offline copies). Tables: `browser_reading_list`,
`browser_sites` (per-site prefs), `browser_components` (element rules). Front end: `pages/browser-live.js` (canvas +
input), `browser-tools.js` (shield, dark mode, picker, translate, settings), `browser-speech.js` (read aloud), and
`pip.js`, mounted in the shell (`#nyx-pip-root`) so picture-in-picture survives page changes.

**Cloned voices** — `services/tts.py` speaks a character's cloned voice through a Chatterbox-style engine at
`NYX_CLONE_TTS_URL`, else Kokoro. Whether the engine keeps a voice library is probed (`GET /voices`, cached 10 min):
the published `travisvn/chatterbox-tts-api` images (v1.0.x) have none and answer an unknown voice with their own
default voice, so without a library the reference WAV goes with every request (`/v1/audio/speech/upload`).
With `NYX_VOICECLONE_PYTHON` set, NEURONYX runs its **own** server: `services/voiceclone.py` starts
`scripts/voiceclone_server.py` with that venv's Python (torch for the local GPU + chatterbox-tts; set up by
`scripts/setup_voiceclone.py`) on the first clone request or when live talk opens with a cloned voice, and stops it
after `NYX_VOICECLONE_IDLE_S` (the same life cycle as FLUX's sd-server). The child listens on 127.0.0.1 only, every
route but `/health` needs a per-start random key, its environment is stripped of `NYX_*` and anything secret-looking,
and it exits when NEURONYX's PID disappears (`--parent-pid`); a leftover one is only killed after psutil shows
`voiceclone_server.py` in its command line. While it is stopped, voices are written to / removed from its library
folder directly, so character edits never wake the GPU. The server refuses unknown voices (404), validates names
(a-z 0-9 - _, no Windows device names) and WAVs (2-60 s, measured from the data, not the header), serializes model
calls, chunks long text at sentence ends, and keeps Chatterbox's Perth watermark. On AMD (ROCm) it turns MIOpen off:
its LSTM fails on Windows and its convolution kernels compile for minutes. `tests/test_voiceclone.py` runs it with
`--fake` (tones whose pitch identifies the voice).

**Password vault (zero-knowledge)** — all crypto runs in the browser (`static/src/js/vault.js`, WebCrypto):
PBKDF2-SHA256 (600,000 iterations, random 16-byte salt) → a non-extractable AES-256-GCM key; every entry is one
JSON record (origin, title, username, password, notes) sealed with a fresh 12-byte IV. The server
(`services/vault.py`, `routers/vault.py`, tables `vault_meta` + `vault_entries`) stores only `{iv, ct}` plus the KDF
parameters and an encrypted check value, validates shape and size, caps the entry count, and makes `rekey`
all-or-nothing (the submitted id set must match exactly; it answers `{configured, meta, rekeyed}`, not the entries).
`GET /api/vault` returns the settings and the first page, `GET /api/vault/entries` the rest (200 per page); the browser
loads every page or stays locked, and a cursor from before a re-key is refused. Every write carries `X-Vault-Key` (the
public salt of the key it was encrypted with): after a master-password change elsewhere the server answers 412 instead
of storing ciphertext under a key that no longer exists. It can never decrypt anything, there is no recovery, and
`reset` needs the phrase `DELETE ALL PASSWORDS`. A policy test keeps the vault models out of every module except
`models.py` and `services/vault.py`, so no AI route or job can query them. Other front-end code uses
`vault.matches(origin)` / `reveal(id)` / `offerSave(...)` (each prompts to unlock if needed); the key is dropped on
auto-lock and on `pagehide`. Master-password prompts use `promptDialog({secret})` (masked, no form history,
no spellcheck).

**Screenshots** — `static/src/js/screenshot.js`: `captureApp()` (getDisplayMedia, current tab preferred; needs
`display-capture=(self)`), `selectRegion`, and an editor that keeps vector ops (rect, arrow, pen, text, highlight,
pixelate, crop) with undo / redo and flattens them only on export, so redaction really destroys the pixels.
Save goes through `/api/files/upload` (scanned) into `workspace/screenshots/`; send-to-chat uploads through
`/api/chat/images` (scanned + re-encoded) and hands the picture ids to the chat tray via `sessionStorage`.

**Front-end shared modules** — `shortcuts.register(title, bindings)` (returns unbind; `?` sheet lists every
active group), `contextmenu.contextMenu(root, selector, build)` / `openMenu` / `moreButton`,
`image-picker.pickBackground({kind})`, `office-common.openDesign / applyAppearance / fullscreenToggle`.

## Tests
Run `uv run pytest -q`. The harness starts the mock universe and the real app on free ports against a fresh
database (`NYX_TEST_DB`, default `neuronyx_test`) and Redis DB (`NYX_TEST_REDIS_DB`, default 15). Fixtures:
`client` (signed in, CSRF header set), `anon`, `mock` (`set(provider, mode)`, `stt(text)`, `requests()`,
`mails()`), `db` (asyncpg connection), `redis`. Helpers: `follow_job`, `wait_job_status`, `wait_until`, `queries`.
