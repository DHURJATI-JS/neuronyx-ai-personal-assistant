# Security model

NEURONYX is a **single-user, self-hosted** app. Its defences, all covered by the test-suite:

| Layer | What it does |
|---|---|
| Authentication | One account from `.env` (plain or argon2id hash). Server-side Redis sessions (only an opaque id in an `HttpOnly`, `SameSite=Lax`, `Secure`-under-TLS cookie; Redis stores its SHA-256). Login rate limit + 15-minute lockout after 5 failures. |
| CSRF | Every state-changing request must carry the per-session `X-CSRF-Token` (constant-time compare) **and** pass `Origin` / `Sec-Fetch-Site` checks. Login uses a double-submit token. WebSockets check `Origin` + token. |
| Headers (Secweb + Talisman-style middleware) | `X-Content-Type-Options: nosniff` on every response, `X-Frame-Options: DENY`, COOP/CORP `same-origin`, strict `Referrer-Policy`, `Permissions-Policy` (microphone, camera, screen capture and XR for this site only; location, USB, payment … off), HSTS under TLS, `Cache-Control: no-store` for pages/APIs. |
| CSP | Fresh nonce per request (Secweb's global nonce is not concurrency-safe, so it is generated per request), no `unsafe-inline`/`unsafe-eval`, `script-src-attr 'none'`, `object-src 'none'`, `frame-ancestors 'none'`, Trusted Types enforced (`require-trusted-types-for 'script'`). |
| Output safety | Jinja2 autoescape; the browser never assigns untrusted strings to `innerHTML` (Markdown is rendered to DOM nodes by a hand-written parser that only allows http(s)/mailto/relative links). |
| AI file boundary | The AI can only read/write inside `DATA/workspace` through one `Sandbox` that rejects absolute paths, drive letters, UNC, `..`, alternate data streams, reserved device names, control chars and symlink/junction escapes (fuzzed with Hypothesis). |
| Deletion | Everything goes to the Recycle Bin; permanent deletion requires a typed confirmation by the user and is never exposed to the AI, the terminal or the API. |
| Uploads | Size limits per route, content sniffing by magic bytes, ClamAV (INSTREAM) + heuristics (EICAR, executables, macros, external template injection, DDE, PDF JavaScript, zip bombs / zip-slip, script in SVG/HTML, extension mismatch). Images are re-encoded. |
| Documents | All-or-nothing edits (validate → DB transaction → atomic file replace → commit, rollback restores bytes); every version stored in PostgreSQL. |
| Built-in browser | Pages run in a headless Chromium on the server, each tab in its own private session, and reach the network only through NEURONYX's own proxy. It resolves names itself, connects only to the address it checked, and refuses this computer, private networks, link-local and cloud-metadata addresses (also after redirects and DNS rebinding). Page text is treated as untrusted data by the AI. Downloads are scanned like uploads. |
| Password vault | Encrypted in the browser (AES-256-GCM, key from the master password with PBKDF2-SHA256, 600,000 rounds). The server stores ciphertext only, cannot recover a forgotten master password, and refuses writes made with an outdated key. Filling a login into a live page passes that one login through the server's memory, because the page runs there; it is never logged or stored. |
| Local helper servers | FLUX and voice cloning, when NEURONYX runs them itself, listen on 127.0.0.1 only and need a random key made at every start. The voice server also gets none of the app's secrets and exits when the app does. |
| Overload | Every list is read in pages of at most 200 rows. Logins, chat messages and pictures, AI writing (mail, office, plans), image generation, speech, the terminal, the web browser, vault changes and API keys are rate-limited. Uploads are limited by size, not by rate. |
| API keys | `nyx_…` keys shown once, stored as HMAC-SHA256, revocable, rate-limited per key. |
| SQL | SQLAlchemy parameters only; no string-built SQL. No regular expressions anywhere (no ReDoS surface). |

Report vulnerabilities privately to the author via GitHub: https://github.com/DHURJATI-JS
