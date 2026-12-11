# Security model

NEURONYX is a **single-user, self-hosted** app. Its defences, all covered by the test-suite:

| Layer | What it does |
|---|---|
| Authentication | One account from `.env` (plain or argon2id hash). Server-side Redis sessions (only an opaque id in an `HttpOnly`, `SameSite=Lax`, `Secure`-under-TLS cookie; Redis stores its SHA-256). Login rate limit + 15-minute lockout after 5 failures. |
| CSRF | Every state-changing request must carry the per-session `X-CSRF-Token` (constant-time compare) **and** pass `Origin` / `Sec-Fetch-Site` checks. Login uses a double-submit token. WebSockets check `Origin` + token. |
| Headers (Secweb + Talisman-style middleware) | `X-Content-Type-Options: nosniff` on every response, `X-Frame-Options: DENY`, COOP/CORP `same-origin`, strict `Referrer-Policy`, `Permissions-Policy` (mic/XR self only), HSTS under TLS, `Cache-Control: no-store` for pages/APIs. |
| CSP | Fresh nonce per request (Secweb's global nonce is not concurrency-safe, so it is generated per request), no `unsafe-inline`/`unsafe-eval`, `script-src-attr 'none'`, `object-src 'none'`, `frame-ancestors 'none'`, Trusted Types enforced (`require-trusted-types-for 'script'`). |
| Output safety | Jinja2 autoescape; the browser never assigns untrusted strings to `innerHTML` (Markdown is rendered to DOM nodes by a hand-written parser that only allows http(s)/mailto/relative links). |
| AI file boundary | The AI can only read/write inside `DATA/workspace` through one `Sandbox` that rejects absolute paths, drive letters, UNC, `..`, alternate data streams, reserved device names, control chars and symlink/junction escapes (fuzzed with Hypothesis). |
| Deletion | Everything goes to the Recycle Bin; permanent deletion requires a typed confirmation by the user and is never exposed to the AI, the terminal or the API. |
| Uploads | Size limits per route, content sniffing by magic bytes, ClamAV (INSTREAM) + heuristics (EICAR, executables, macros, external template injection, DDE, PDF JavaScript, zip bombs / zip-slip, script in SVG/HTML, extension mismatch). Images are re-encoded. |
| Documents | All-or-nothing edits (validate → DB transaction → atomic file replace → commit, rollback restores bytes); every version stored in PostgreSQL. |
| API keys | `nyx_…` keys shown once, stored as HMAC-SHA256, revocable, rate-limited per key. |
| SQL | SQLAlchemy parameters only; no string-built SQL. No regular expressions anywhere (no ReDoS surface). |

Report vulnerabilities privately to the author via GitHub: https://github.com/DHURJATI-JS
