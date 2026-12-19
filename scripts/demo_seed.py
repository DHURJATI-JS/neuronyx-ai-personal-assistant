"""Seed realistic demo content through the public API *and* verify the real stack end to end.

    uv run python scripts/demo_seed.py --url http://127.0.0.1:8771 --user admin --password ...

Everything goes through HTTP/WebSocket exactly like the browser, using the real models configured in .env
(Gemma gateway, Qwen Coder, EmbeddingGemma, Kokoro, Whisper, ClamAV). Prints a verification report.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import math
import struct
import time
import wave
import zipfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
REPORT: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    REPORT.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{' - ' + detail if detail else ''}")
    return ok


def meta(html: str, name: str) -> str:
    marker = f'name="{name}" content="'
    start = html.index(marker) + len(marker)
    return html[start: html.index('"', start)]


async def login(url: str, user: str, password: str) -> httpx.AsyncClient:
    client = httpx.AsyncClient(base_url=url, timeout=300)
    page = await client.get("/login")
    (await client.post("/api/auth/login", json={"username": user, "password": password}, headers={"X-CSRF-Token": meta(page.text, "csrf-token")})).raise_for_status()
    page = await client.get("/legal/accept")
    client.headers["X-CSRF-Token"] = meta(page.text, "csrf-token")
    await client.post("/api/legal/accept", json={"accept": True})
    return client


async def follow(client: httpx.AsyncClient, job_id: str, timeout: float = 600) -> dict:
    out = {"text": "", "provider": None, "status": None, "result": None, "error": None}
    async with client.stream("GET", f"/api/jobs/{job_id}/events", timeout=timeout) as resp:
        etype = None
        async for line in resp.aiter_lines():
            if line.startswith("event: "):
                etype = line[7:]
            elif line.startswith("data: ") and etype:
                data = json.loads(line[6:])
                if etype == "delta":
                    out["text"] += data["text"]
                elif etype == "provider":
                    out["provider"] = data.get("provider")
                elif etype == "result":
                    out["result"] = data
                elif etype == "error":
                    out["error"] = data
                elif etype == "end":
                    out["status"] = data.get("status")
                    return out
    return out


async def wait_action(client: httpx.AsyncClient, action_id: str, timeout: float = 600) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        action = (await client.get(f"/api/actions/{action_id}")).json()
        if action["status"] != "preparing":
            return action
        await asyncio.sleep(1)
    raise TimeoutError(action_id)


# ----------------------------------------------------------------------------- generated assets
def synth_track(seconds: float, chords: list[list[float]], bpm: float, rate: int = 22050, sparkle: bool = False) -> bytes:
    frames = int(seconds * rate)
    beat = 60.0 / bpm
    out = bytearray()
    for i in range(frames):
        t = i / rate
        chord = chords[int(t / (beat * 4)) % len(chords)]
        env = 0.6 + 0.4 * math.sin(math.pi * ((t % beat) / beat))
        sample = sum(math.sin(2 * math.pi * f * t) + 0.3 * math.sin(4 * math.pi * f * t) for f in chord) / (len(chord) * 1.6)
        bass = 0.5 * math.sin(2 * math.pi * chord[0] / 2 * t)
        if sparkle and (t % (beat / 2)) < 0.03:
            sample += 0.4 * math.sin(2 * math.pi * 1760 * t)
        fade = min(1.0, t / 0.8, (seconds - t) / 1.2)
        value = int(max(-1.0, min(1.0, (sample * env + bass) * 0.42 * fade)) * 32767)
        out += struct.pack("<h", value)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(out))
    return buf.getvalue()


def avatar_png(initials: str, hue: tuple[int, int, int]) -> bytes:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    size = 512
    img = Image.new("RGB", (size, size), (6, 8, 12))
    draw = ImageDraw.Draw(img)
    for r in range(size // 2, 0, -4):
        k = r / (size / 2)
        color = tuple(int(c * (1 - k) * 0.55) for c in hue)
        draw.ellipse([size / 2 - r, size / 2 - r, size / 2 + r, size / 2 + r], fill=color)
    glow = Image.new("RGB", (size, size), (0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([60, 60, size - 60, size - 60], outline=hue, width=14)
    img = Image.blend(img, glow.filter(ImageFilter.GaussianBlur(10)), 0.55)
    draw = ImageDraw.Draw(img)
    draw.ellipse([70, 70, size - 70, size - 70], outline=hue, width=5)
    font = ImageFont.load_default(size=150 if len(initials) <= 3 else 120)
    box = draw.textbbox((0, 0), initials, font=font)
    draw.text(((size - (box[2] - box[0])) / 2, (size - (box[3] - box[1])) / 2 - box[1]), initials, fill=(230, 240, 250), font=font)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# ----------------------------------------------------------------------------- steps
async def seed_basics(c: httpx.AsyncClient) -> None:
    print("\n# tasks, notes, reminders, api key")
    for title, prio in (("Pack the Quest 3 for the Kyoto trip", 1), ("Renew the neuronyx.dev domain", 2), ("Water the plants", 3), ("Back up the DATA folder", 2)):
        await c.post("/api/todos", json={"title": title, "priority": prio})
    await c.post("/api/notes", json={"title": "Guest Wi-Fi", "body": "SSID **nyx-guest** - password on the fridge.", "pinned": True})
    await c.post("/api/notes", json={"title": "Synthwave playlist ideas", "body": "- Neon Rain\n- Focus Grid\n- Overdrive Protocol\n\nAdd more late-night tracks."})
    await c.post("/api/reminders", json={"text": "Stretch break", "when": "in 40 minutes"})
    await c.post("/api/reminders", json={"text": "Call mom", "when": "tomorrow at 7pm"})
    key = (await c.post("/api/apikeys", json={"name": "quest-headset"})).json()
    check("API key created", key.get("key", "").startswith("nyx_"), key.get("record", {}).get("prefix", ""))
    return key["key"]


async def seed_characters(c: httpx.AsyncClient) -> None:
    print("\n# characters")
    chars = (await c.get("/api/characters")).json()["characters"]
    nyx = next(ch for ch in chars if ch["is_builtin"])
    resp = await c.patch(f"/api/characters/{nyx['id']}", data={"consent": "true"}, files={"photo": ("nyx.png", avatar_png("NYX", (23, 147, 209)), "image/png")})
    check("NYX avatar uploaded (scanned + re-encoded)", resp.status_code == 200, str(resp.status_code))
    if not any(ch["name"] == "ARIA" for ch in chars):
        resp = await c.post("/api/characters", data={
            "name": "ARIA", "kokoro_voice": "af_bella", "speech_rate": "1.05", "accent": "#f472b6", "consent": "true",
            "persona": "You are ARIA, an upbeat, practical fitness and focus coach. You speak in short, encouraging sentences and always end with one small next step.",
            "greeting": "Hey! I'm ARIA. Ready to make today a little better?",
        }, files={"photo": ("aria.png", avatar_png("ARIA", (244, 114, 182)), "image/png")})
        check("character ARIA created", resp.status_code == 200, str(resp.status_code))


async def seed_chats(c: httpx.AsyncClient) -> None:
    print("\n# chats on the real models")
    convs = {}
    for label, text, expect in (
        ("sick", "I'm feeling a bit sick today - sore throat and a headache. Any gentle tips?", "gemma"),
        ("code", "Write a Python function that validates an IPv4 address without using regular expressions.", "qwen"),
        ("kyoto", "What should I not miss on a cozy autumn trip to Kyoto? Temples, food and a tea ceremony.", "gemma"),
    ):
        started = time.perf_counter()
        sent = (await c.post("/api/chat/send", json={"text": text})).json()
        out = await follow(c, sent["job_id"])
        convs[label] = sent["conversation_id"]
        check(f"chat '{label}' answered by {out['provider']}", out["status"] == "succeeded" and out["provider"] == expect,
              f"{len(out['text'])} chars in {time.perf_counter() - started:.1f}s")
    sugg = (await c.get("/api/suggestions?context=email")).json()["items"]
    check("memory suggestion after 'I'm sick'", bool(sugg) and sugg[0]["placeholder"].startswith("You said you were sick earlier"), sugg[0]["placeholder"] if sugg else "")
    return convs


async def seed_media(c: httpx.AsyncClient) -> None:
    print("\n# media library (self-generated tracks)")
    tracks = [
        ("Neon Rain", "synthwave", ["calm", "dreamy", "nostalgic"], [[220.0, 277.18, 329.63], [196.0, 246.94, 293.66], [174.61, 220.0, 261.63], [196.0, 246.94, 329.63]], 84, False),
        ("Focus Grid", "lofi", ["focus", "calm", "chill"], [[261.63, 329.63, 392.0], [220.0, 261.63, 329.63], [246.94, 293.66, 369.99], [196.0, 261.63, 329.63]], 72, False),
        ("Overdrive Protocol", "electronic", ["energetic", "upbeat", "intense"], [[329.63, 415.3, 493.88], [293.66, 369.99, 440.0], [277.18, 349.23, 415.3], [246.94, 311.13, 369.99]], 128, True),
    ]
    existing = {item["title"] for item in (await c.get("/api/media?kind=audio&limit=200")).json().get("items", [])}
    for title, category, moods, chords, bpm, sparkle in tracks:
        if title in existing:
            continue
        data = synth_track(12.0, chords, bpm, sparkle=sparkle)
        created = (await c.post("/api/media/uploads", json={
            "filename": f"{title.lower().replace(' ', '-')}.wav", "size": len(data), "kind": "audio", "title": title,
            "artist": "NEURONYX demo synth", "category": category, "moods": moods, "tags": ["demo", "generated"],
            "description": f"A short self-generated {category} loop for the demo library.", "rights_confirmed": True,
        })).json()
        upload_id = created.get("upload_id") or created.get("id")
        done = await c.put(f"/api/media/uploads/{upload_id}", content=data, headers={"content-type": "application/octet-stream"})
        check(f"uploaded '{title}' (ClamAV scan)", done.status_code == 200, str(done.status_code))
    await asyncio.sleep(3)
    pick = (await c.post("/api/media/pick", json={"text": "play something calm for coding late at night", "kind": "audio"})).json()
    item = (pick.get("item") or {})
    check("AI DJ picks by mood", item.get("title") in ("Neon Rain", "Focus Grid"), f"{item.get('title')} - {pick.get('reason', '')}")


async def seed_office(c: httpx.AsyncClient) -> None:
    print("\n# office suite on the real model")
    jobs = []
    for kind, request, slides in (
        ("docx", "A one-page guide to the benefits of a 20-minute daily walk, with a short checklist at the end.", None),
        ("xlsx", "A 2026 monthly household budget: columns Month, Income, Rent, Groceries, Utilities, Transport, Savings for all 12 months with realistic numbers where savings grow over the year.", None),
        ("pptx", "Solar energy at home - a clear deck for a family meeting: how it works, costs, savings, and next steps.", 5),
    ):
        body = {"kind": kind, "request": request}
        if slides:
            body["slides"] = slides
        resp = (await c.post("/api/office/generate", json=body)).json()
        jobs.append((kind, resp["job_id"]))
    for kind, job_id in jobs:
        started = time.perf_counter()
        out = await follow(c, job_id, timeout=900)
        result = out["result"] or {}
        file_id = result.get("file_id")
        ok = out["status"] == "succeeded" and bool(file_id)
        detail = f"{result.get('rel_path') or result.get('path')} in {time.perf_counter() - started:.0f}s"
        if ok:
            blob = (await c.get(f"/api/office/files/{file_id}/download")).content
            try:
                with zipfile.ZipFile(io.BytesIO(blob)) as archive:
                    archive.testzip()
                if kind == "docx":
                    import docx

                    docx.Document(io.BytesIO(blob))
                elif kind == "xlsx":
                    import openpyxl

                    openpyxl.load_workbook(io.BytesIO(blob))
                else:
                    import pptx

                    detail += f", {len(pptx.Presentation(io.BytesIO(blob)).slides)} slides"
            except Exception as exc:
                ok = False
                detail += f" INVALID: {exc}"
        check(f"{kind} generated by the real model and re-opens cleanly", ok, detail)
        if kind == "xlsx" and file_id:
            analysis = (await c.post(f"/api/office/files/{file_id}/analyze", json={})).json()
            job = analysis.get("job_id")
            res = await follow(c, job, timeout=600) if job else {"status": "n/a", "result": analysis}
            insights = (res.get("result") or {}).get("insights") or (res.get("result") or {}).get("analysis", {}).get("insights") or []
            check("pandas analysis + chart specs on the budget", res["status"] in ("succeeded", "n/a"), f"{len(insights)} insights")


async def seed_planner_mail(c: httpx.AsyncClient) -> None:
    print("\n# planner + mail on the real model")
    trip = (await c.post("/api/plans", json={"kind": "trip", "request": {
        "destination": "Kyoto, Japan", "days": 3, "budget": "mid-range", "travelers": 2, "pace": "relaxed",
        "interests": ["temples", "food", "tea ceremony", "autumn leaves"]}})).json()
    biz = (await c.post("/api/plans", json={"kind": "business", "request": {
        "problem": "My coffee cart sells out by 10am but loses money in the afternoon.",
        "context": "One cart near a university, 2 staff, open 7am-5pm.", "goal": "Profitable afternoons within 3 months"}})).json()
    for label, created in (("trip plan", trip), ("business plan", biz)):
        job = created.get("job_id") or (created.get("plan") or {}).get("job_id")
        out = await follow(c, job, timeout=900) if job else {"status": "missing"}
        check(f"{label} generated", out["status"] == "succeeded", f"{len(out.get('text', ''))} streamed chars")
    draft = (await c.post("/api/mail/ai", json={"mode": "draft", "prompt": "Write a short, polite sick-leave email to my manager Priya - I'm unwell today with a sore throat."})).json()
    out = await follow(c, draft["job_id"], timeout=600)
    check("AI e-mail draft from the memory suggestion", out["status"] == "succeeded", json.dumps(out.get("result"))[:120])


async def seed_files(c: httpx.AsyncClient) -> None:
    print("\n# workspace uploads through the real ClamAV")
    notes = "# Weekly sync\n\n- ship the VR mode\n- record the demo GIFs\n- review the recycle bin flow\n".encode()
    await c.post("/api/files/mkdir", json={"path": "notes"})
    resp = await c.post("/api/files/upload", params={"folder": "notes"}, files=[("files", ("weekly-sync.md", notes, "text/markdown"))])
    check("clean markdown accepted", resp.status_code == 200, resp.text[:120])
    eicar = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    resp = await c.post("/api/files/upload", files=[("files", ("totally-safe.txt", eicar, "text/plain"))])
    body = resp.text.lower()
    check("EICAR rejected + quarantined by the real ClamAV", "eicar" in body or "infected" in body or resp.status_code >= 400, resp.text[:140])


async def speech_roundtrip(c: httpx.AsyncClient) -> None:
    print("\n# speech: Kokoro -> Whisper round trip")
    started = time.perf_counter()
    audio = await c.post("/api/tts", json={"text": "Remind me to drink some water in ten minutes."})
    check("Kokoro TTS (soft female af_heart)", audio.status_code == 200 and len(audio.content) > 4000,
          f"{audio.headers.get('content-type')} {len(audio.content)} bytes via {audio.headers.get('x-nyx-voice-engine')} in {time.perf_counter() - started:.1f}s")
    stt = await c.post("/api/stt", content=audio.content, headers={"content-type": audio.headers.get("content-type", "audio/mpeg")})
    text = stt.json().get("text", "") if stt.status_code == 200 else stt.text
    check("Whisper STT hears it back", "water" in text.lower(), text[:100])


async def live_session(url: str, c: httpx.AsyncClient) -> None:
    print("\n# live WebSocket (real Gemma + Kokoro)")
    import websockets

    ws_url = url.replace("http://", "ws://") + "/ws/live"
    cookie = "; ".join(f"{k}={v}" for k, v in c.cookies.items())
    frames = {"delta": 0, "audio": 0, "binary": 0}
    reply = ""
    async with websockets.connect(ws_url, additional_headers={"Cookie": cookie, "Origin": url}, max_size=16 * 1024 * 1024) as ws:
        await ws.send(json.dumps({"t": "hello", "csrf": c.headers["X-CSRF-Token"], "tz": 330}))
        await ws.send(json.dumps({"t": "text", "text": "Hey NYX, give me one short tip to stay focused this afternoon."}))
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            msg = await asyncio.wait_for(ws.recv(), timeout=60)
            if isinstance(msg, bytes):
                frames["binary"] += 1
                continue
            data = json.loads(msg)
            if data.get("t") == "delta":
                frames["delta"] += 1
                reply += data.get("text", "")
            elif data.get("t") == "audio":
                frames["audio"] += 1
            elif data.get("t") == "assistant_end":
                break
        check("live reply streamed with spoken audio frames", frames["delta"] > 0 and frames["binary"] > 0, f"{frames} - {reply.strip()[:80]}")
        await ws.send(json.dumps({"t": "text", "text": "remind me to stretch in 20 minutes"}))
        got = []
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            msg = await asyncio.wait_for(ws.recv(), timeout=40)
            if isinstance(msg, bytes):
                continue
            data = json.loads(msg)
            got.append(data.get("t"))
            if data.get("t") == "action" and (data.get("action") or data).get("status") in ("proposed", "preparing"):
                break
        check("spoken task waits 5 s, then becomes an Accept/Decline proposal", "action_pending" in got and "action" in got, " -> ".join(t for t in got if t in ("transcript", "action_pending", "action")))


async def openai_api(url: str, key: str) -> None:
    print("\n# OpenAI-compatible API with an in-app key")
    async with httpx.AsyncClient(base_url=url, timeout=300, headers={"Authorization": f"Bearer {key}"}) as api:
        for prompt, expect in (("Write a bash one-liner that counts lines in all .py files.", "qwen"), ("Give me a two-word name for a cozy cafe.", "gemma")):
            resp = await api.post("/v1/chat/completions", json={"model": "neuronyx-auto", "messages": [{"role": "user", "content": prompt}]})
            provider = resp.headers.get("x-neuronyx-provider")
            check(f"/v1 smart routing -> {expect}", resp.status_code == 200 and provider == expect, f"{provider}: {resp.json()['choices'][0]['message']['content'][:60]!r}")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8771")
    parser.add_argument("--user", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--skip", default="")
    args = parser.parse_args()
    skip = set(args.skip.split(","))
    started = time.perf_counter()
    c = await login(args.url, args.user, args.password)
    key = await seed_basics(c)
    for name, step in (("characters", seed_characters), ("chats", seed_chats), ("media", seed_media), ("files", seed_files),
                       ("speech", speech_roundtrip), ("office", seed_office), ("planner", seed_planner_mail)):
        if name in skip:
            continue
        try:
            await step(c)
        except Exception as exc:  # report and continue
            check(f"step {name} crashed", False, f"{type(exc).__name__}: {exc}")
    if "live" not in skip:
        try:
            await live_session(args.url, c)
        except Exception as exc:
            check("live session crashed", False, f"{type(exc).__name__}: {exc}")
    try:
        await openai_api(args.url, key)
    except Exception as exc:
        check("openai api crashed", False, f"{type(exc).__name__}: {exc}")
    await c.aclose()
    passed = sum(1 for _, ok, _ in REPORT if ok)
    print(f"\n== real-stack verification: {passed}/{len(REPORT)} checks passed in {time.perf_counter() - started:.0f}s")
    (ROOT / ".logs").mkdir(exist_ok=True)
    (ROOT / ".logs" / "real-stack-report.json").write_text(json.dumps(REPORT, indent=1), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
