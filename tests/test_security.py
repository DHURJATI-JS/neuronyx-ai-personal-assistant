"""Security: headers/CSP nonce, CSRF, auth, sessions, lockout, terms gate, body limits."""

from __future__ import annotations

import httpx
import pytest

from tests.helpers import PASSWORD, USERNAME, login, meta

pytestmark = pytest.mark.asyncio


async def test_security_headers_on_html(anon):
    resp = await anon.get("/login")
    h = resp.headers
    assert h["x-content-type-options"] == "nosniff"
    assert h["x-frame-options"] == "DENY"
    assert h["cross-origin-opener-policy"] == "same-origin"
    assert h["cross-origin-resource-policy"] == "same-origin"
    assert h["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "microphone=(self)" in h["permissions-policy"]
    assert "xr-spatial-tracking=(self)" in h["permissions-policy"]
    assert h["cache-control"] == "no-store"
    csp = h["content-security-policy"]
    for directive in ("default-src 'self'", "object-src 'none'", "frame-ancestors 'none'", "base-uri 'self'",
                      "script-src-attr 'none'", "require-trusted-types-for 'script'"):
        assert directive in csp
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp


async def test_csp_nonce_is_unique_and_used_by_scripts(anon):
    nonces = set()
    for _ in range(5):
        resp = await anon.get("/login")
        csp = resp.headers["content-security-policy"]
        start = csp.index("'nonce-") + 7
        nonce = csp[start: csp.index("'", start)]
        assert len(nonce) >= 20
        assert f'nonce="{nonce}"' in resp.text, "module script must carry the per-request nonce"
        nonces.add(nonce)
    assert len(nonces) == 5


async def test_nosniff_on_static_and_api(anon, client):
    static = await anon.get("/static/img/logo.svg")
    assert static.status_code == 200
    assert static.headers["x-content-type-options"] == "nosniff"
    assert static.headers["content-type"].startswith("image/svg+xml")
    api = await client.get("/api/todos")
    assert api.headers["x-content-type-options"] == "nosniff"
    assert api.headers["cache-control"] == "no-store"


async def test_js_served_as_javascript(anon):
    import json
    from pathlib import Path

    manifest = json.loads((Path(__file__).resolve().parent.parent / "neuronyx/static/dist/manifest.json").read_text())
    resp = await anon.get(f"/static/dist/{manifest['build']}/js/app.js")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/javascript")
    assert "immutable" in resp.headers["cache-control"]


async def test_api_requires_session(anon):
    assert (await anon.get("/api/todos")).status_code == 401
    assert (await anon.post("/api/todos", json={"title": "x"})).status_code in (401, 403)


async def test_pages_redirect_to_login_with_next(anon):
    resp = await anon.get("/chat?x=1")
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/login?next=/chat")


@pytest.mark.parametrize("header", [{}, {"X-CSRF-Token": "forged"}])
async def test_csrf_missing_or_wrong_token(app_url, client, header):
    async with httpx.AsyncClient(base_url=app_url, cookies=client.cookies) as raw:
        resp = await raw.post("/api/todos", json={"title": "csrf"}, headers=header)
        assert resp.status_code == 403
        assert "CSRF" in resp.json()["detail"]


async def test_csrf_cross_site_headers_rejected(client):
    for extra in ({"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"}, {"Origin": "null"}, {"Sec-Fetch-Site": "same-site"}):
        resp = await client.post("/api/todos", json={"title": "x"}, headers=extra)
        assert resp.status_code == 403, extra


async def test_csrf_same_origin_accepted(client, app_url):
    resp = await client.post("/api/todos", json={"title": "same origin ok"}, headers={"Origin": app_url, "Sec-Fetch-Site": "same-origin"})
    assert resp.status_code == 200


async def test_login_requires_pre_token(anon):
    resp = await anon.post("/api/auth/login", json={"username": USERNAME, "password": PASSWORD})
    assert resp.status_code == 403


async def test_open_redirect_blocked(anon):
    page = await anon.get("/login")
    token = meta(page.text, "csrf-token")
    resp = await anon.post("/api/auth/login", json={"username": USERNAME, "password": PASSWORD, "next": "//evil.example/x"},
                           headers={"X-CSRF-Token": token})
    assert resp.status_code == 200
    assert resp.json()["next"] == "/"
    cookie = resp.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie


async def test_lockout_after_failures(anon, redis):
    try:
        for attempt in range(5):
            page = await anon.get("/login")
            resp = await anon.post("/api/auth/login", json={"username": USERNAME, "password": "wrong"}, headers={"X-CSRF-Token": meta(page.text, "csrf-token")})
            assert resp.status_code == 401, attempt
        page = await anon.get("/login")
        resp = await anon.post("/api/auth/login", json={"username": USERNAME, "password": PASSWORD}, headers={"X-CSRF-Token": meta(page.text, "csrf-token")})
        assert resp.status_code == 429, "even the right password is refused during lockout"
    finally:
        async for name in redis.scan_iter(match="nyx:login*"):
            await redis.delete(name)


async def test_logout_invalidates_session(app_url):
    session = await login(app_url)
    assert (await session.get("/api/todos")).status_code == 200
    assert (await session.post("/api/auth/logout")).status_code == 200
    assert (await session.get("/api/todos")).status_code == 401
    await session.aclose()


async def test_terms_gate(client, redis):
    await redis.delete("nyx:legal:accepted")
    try:
        resp = await client.get("/")
        assert resp.status_code == 303 and resp.headers["location"] == "/legal/accept"
        assert (await client.get("/legal")).status_code == 200
    finally:
        await redis.set("nyx:legal:accepted", b"1")
    assert (await client.get("/")).status_code == 200


async def test_body_size_limit(client):
    resp = await client.post("/api/todos", content=b"x" * (25 * 1024 * 1024), headers={"content-type": "application/json"})
    assert resp.status_code == 413


async def test_unknown_page_is_404_html(client):
    resp = await client.get("/definitely-not-here", headers={"accept": "text/html"})
    assert resp.status_code == 404
    assert "error 404" in resp.text


async def test_websocket_like_paths_not_cacheable(client):
    resp = await client.get("/api/system/neofetch")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
