"""nyxsh terminal: every command, AI routing, actions, sandbox, recycle bin, completion, N+1."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from tests.helpers import follow_job, queries, wait_job_status, wait_until

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
async def _fresh_rate_limit(redis):
    async for name in redis.scan_iter(match="nyx:rl:terminal:*"):
        await redis.delete(name)
    yield


async def run(client, line, **extra):
    resp = await client.post("/api/terminal/exec", json={"line": line, **extra})
    assert resp.status_code == 200, resp.text
    return resp.json()


def texts(out) -> str:
    return "\n".join(block.get("text", "") for block in out["blocks"] if block["type"] in ("text", "error", "secret"))


def errors(out) -> list[str]:
    return [block["text"] for block in out["blocks"] if block["type"] == "error"]


def cells(out) -> str:
    return "\n".join(" | ".join(row) for block in out["blocks"] if block["type"] == "table" for row in block["rows"])


def workspace(data_dir):
    return data_dir / "workspace"


# ------------------------------------------------------------------ basics
async def test_page_renders(client):
    resp = await client.get("/terminal")
    assert resp.status_code == 200
    assert 'id="term-output"' in resp.text and 'id="term-input"' in resp.text
    assert "nyxsh" in resp.text
    assert 'data-page="terminal"' in resp.text


async def test_requires_session_and_csrf(anon, client, app_url):
    assert (await anon.post("/api/terminal/exec", json={"line": "whoami"})).status_code == 401
    async with httpx.AsyncClient(base_url=app_url, cookies=client.cookies) as raw:
        assert (await raw.post("/api/terminal/exec", json={"line": "whoami"})).status_code == 403
        assert (await raw.get("/api/terminal/complete?line=to")).status_code == 200  # GET needs no token


async def test_empty_line_is_noop(client):
    out = await run(client, "   ")
    assert out["blocks"] == [] and out["job"] is None


async def test_help_lists_every_group(client):
    out = await run(client, "help")
    body = texts(out)
    for heading in (":: talk to NYX", ":: productivity", ":: files", ":: system"):
        assert heading in body
    table = cells(out)
    for usage in ("ask <question>", "todo", "selftest", "apikey", "rm -y", "voice [on|off]"):
        assert usage in table


async def test_help_for_one_command(client):
    out = await run(client, "help rm")
    body = texts(out)
    assert "usage: rm -y" in body and "Recycle Bin" in body
    assert "aliases: del" in body
    out = await run(client, "man todo add")
    assert "usage: todo" in texts(out)


async def test_help_sentence_goes_to_ai(client):
    out = await run(client, "help me write a haiku about rain")
    assert out["job"] and out["job"]["kind"] == "chat"
    assert "reads like a question" in texts(out)
    assert (await follow_job(client, out["job"]["id"])).status == "succeeded"


async def test_client_side_instructions(client):
    assert (await run(client, "clear"))["client"] == {"clear": True}
    assert (await run(client, "cls"))["client"] == {"clear": True}
    assert (await run(client, "history"))["client"] == {"history": True}
    assert (await run(client, "exit"))["client"] == {"navigate": "/"}
    assert (await run(client, "new"))["client"] == {"new_conversation": True}
    assert (await run(client, "voice on"))["client"] == {"voice": True}
    assert (await run(client, "voice off"))["client"] == {"voice": False}
    assert (await run(client, "voice"))["client"] == {"voice": "toggle"}
    out = await run(client, "say hello from the terminal")
    assert out["client"] == {"say": "hello from the terminal"}


async def test_info_commands(client):
    out = await run(client, "neofetch")
    kv = next(block for block in out["blocks"] if block["type"] == "kv")
    keys = [item[0] for item in kv["items"]]
    assert {"OS", "Kernel", "Shell", "LLM", "Coder", "Embeddings"} <= set(keys)
    assert kv["logo"] and kv["title"] == "tester@neuronyx"
    assert "tester" in texts(await run(client, "whoami"))
    assert str(datetime.now().year) in texts(await run(client, "date"))
    assert " up " in texts(await run(client, "uptime"))
    assert texts(await run(client, "echo   hi there 'quoted'")) == "hi there 'quoted'"
    assert "x86_64 GNU/Linux" in texts(await run(client, "uname -a"))
    assert texts(await run(client, "fortune"))


async def test_status_pacman_and_sudo(client):
    out = await run(client, "status")
    table = cells(out)
    assert "gemma | active (running)" in table
    assert "routing  general: gemma" in texts(out)
    out = await run(client, "pacman -Syu")
    body = texts(out)
    assert ":: Synchronizing package databases..." in body and "gemma" in body and "[online]" in body
    assert ":: Starting full system upgrade..." in body
    assert errors(await run(client, "pacman -S cowsay")) == ["error: you cannot perform this operation unless you are root."]
    assert errors(await run(client, "sudo rm -rf /")) == ["nyx is not in the sudoers file. This incident will be reported."]


# --------------------------------------------------------------------- AI
async def test_ask_streams_from_gemma_in_terminal_session(client):
    out = await run(client, "ask what is a good name for a goldfish")
    job = out["job"]
    assert job["kind"] == "chat" and job["message_id"]
    result = await follow_job(client, job["id"])
    assert result.status == "succeeded" and result.provider == "gemma"
    convs = (await client.get("/api/conversations?mode=terminal")).json()["conversations"]
    assert any(c["id"] == out["conversation_id"] for c in convs)


async def test_code_routes_to_qwen(client):
    out = await run(client, "code a python function that reverses a string")
    assert out["job"]["route"] == "code"
    result = await follow_job(client, out["job"]["id"])
    assert result.provider == "qwen"


async def test_plain_text_with_apostrophes_goes_to_ai(client):
    out = await run(client, "what's the capital of France? it's for a quiz")
    assert not errors(out) and out["job"]
    assert (await follow_job(client, out["job"]["id"])).status == "succeeded"
    out = await run(client, "date night ideas for saturday")
    assert out["job"], "a no-argument command followed by words is a question"
    out = await run(client, "clear my head please")
    assert out["job"] and not out["client"]


async def test_conversation_is_reused_and_recovers(client):
    first = await run(client, "ask remember the number 42")
    second = await run(client, "ask what number?", conversation_id=first["conversation_id"])
    assert second["conversation_id"] == first["conversation_id"]
    stale = await run(client, "ask hello again", conversation_id=987654321)
    assert stale["conversation_id"] and stale["conversation_id"] != 987654321
    for out in (first, second, stale):
        await follow_job(client, out["job"]["id"])


async def test_do_proposes_an_action(client):
    out = await run(client, "do remind me to stretch in 20 minutes")
    assert out["intents"] == ["reminder.add"]
    action = out["actions"][0]
    assert action["kind"] == "reminder.add" and action["source"] == "terminal"
    assert "proposal" in texts(out)

    async def proposed():
        return (await client.get(f"/api/actions/{action['id']}")).json()["status"] == "proposed"

    await wait_until(proposed)
    assert (await client.post(f"/api/actions/{action['id']}/decline")).status_code == 200


async def test_do_without_a_task_is_a_question(client):
    out = await run(client, "do you like synthwave?")
    assert out["job"] and not out["actions"]


async def test_natural_language_task_words(client):
    assert (await run(client, "doc a one page brief on solar power"))["intents"] == ["doc.create"]
    assert (await run(client, "sheet monthly household budget"))["intents"] == ["sheet.create"]
    assert (await run(client, "slides 5 the history of linux"))["intents"] == ["slides.create"]
    assert (await run(client, "play some calm lofi music"))["intents"] == ["media.play"]
    assert (await run(client, "plan trip to Kyoto for 4 days"))["intents"] == ["plan.trip"]
    out = await run(client, "write a haiku about kernels")
    assert out["intents"] == [] and out["job"], "no task found -> it is just a chat request"
    out = await run(client, "doc")
    assert errors(out) and "what should the document be about" in errors(out)[0]


# ----------------------------------------------------------- productivity
def _id_after(text: str, marker: str = "#") -> int:
    tail = text.split(marker, 1)[1]
    digits = ""
    for ch in tail:
        if not ch.isdigit():
            break
        digits += ch
    return int(digits)


async def test_todo_lifecycle(client):
    out = await run(client, 'todo add -p 1 "buy oat milk"')
    todo_id = _id_after(texts(out))
    assert "[!!!] buy oat milk" in texts(out)
    assert "buy oat milk" in cells(await run(client, "todo ls"))
    assert "completed" in texts(await run(client, f"todo done {todo_id}"))
    assert "buy oat milk" not in cells(await run(client, "todo"))
    assert "\u2713 buy oat milk" in cells(await run(client, "todo ls -a"))
    assert "re-opened" in texts(await run(client, f"todo undo {todo_id}"))
    assert "removed" in texts(await run(client, f"todo rm {todo_id}"))
    assert "buy oat milk" not in cells(await run(client, "todo ls --all"))


async def test_todo_shortcuts_and_errors(client):
    out = await run(client, "todo pick up the dry cleaning")
    assert "pick up the dry cleaning" in texts(out)
    assert "expected a numeric id" in errors(await run(client, "todo done abc"))[0]
    assert "no to-do #999999" in errors(await run(client, "todo done 999999"))[0]
    assert "what's the task" in errors(await run(client, "todo add"))[0]
    assert "priority must be" in errors(await run(client, "todo add -p 9 nope"))[0]


async def test_notes(client):
    out = await run(client, "note add Wifi :: the password is hunter2")
    note_id = _id_after(texts(out))
    assert "saved note" in texts(out) and "Wifi" in texts(out)
    assert "Wifi" in cells(await run(client, "note ls"))
    shown = await run(client, f"note show {note_id}")
    markdown = next(block for block in shown["blocks"] if block["type"] == "markdown")
    assert "### Wifi" in markdown["text"] and "hunter2" in markdown["text"]
    out = await run(client, "note that the dentist moved to 4pm")
    assert "the dentist moved to 4pm" in texts(out)


async def test_reminders(client):
    out = await run(client, "remind me to call mom in 10 minutes")
    reminder_id = _id_after(texts(out))
    assert "call mom" in texts(out)
    items = (await client.get("/api/reminders")).json()["reminders"]
    mine = next(r for r in items if r["id"] == reminder_id)
    when = datetime.fromisoformat(mine["remind_at"])
    assert abs((when - (datetime.now(UTC) + timedelta(minutes=10))).total_seconds()) < 120
    assert "when?" in errors(await run(client, "remind call grandma sometime"))[0]
    assert "call mom" in cells(await run(client, "remind ls"))
    assert "removed reminder" in texts(await run(client, f"remind rm {reminder_id}"))


async def test_search_finds_terminal_history(client):
    out = await run(client, "ask please remember quokkasynth is my band name")
    await follow_job(client, out["job"]["id"])

    async def found():
        result = await run(client, "search quokkasynth")
        return result if "quokkasynth" in texts(result) else None

    result = await wait_until(found, timeout=20)
    assert "hit(s)" in texts(result)
    assert any(block["type"] == "link" and block["href"].startswith("/chat/") for block in result["blocks"])
    assert errors(await run(client, "search"))


# ----------------------------------------------------------------- system
async def test_jobs_and_kill(client):
    out = await run(client, "selftest 1 8")
    job_id = out["jobs"][0]["id"]

    async def running():
        return (await client.get(f"/api/jobs/{job_id}")).json()["status"] == "running"

    await wait_until(running)
    assert job_id[:7] in cells(await run(client, "jobs"))
    assert "sent SIGTERM" in texts(await run(client, f"kill {job_id[:7]}"))
    assert (await wait_job_status(client, job_id, timeout=15))["status"] == "cancelled"
    assert "already cancelled" in texts(await run(client, f"kill {job_id[:7]}"))
    assert "no job with pid" in errors(await run(client, "kill abcdef12"))[0]
    assert (await run(client, "kill time ideas please"))["job"], "a sentence falls back to the AI"


async def test_selftest_runs_in_parallel(client):
    started = time.monotonic()
    out = await run(client, "selftest 4 1")
    assert len(out["jobs"]) == 4 and all(job["seconds"] == 1.0 for job in out["jobs"])
    results = await asyncio.gather(*(wait_job_status(client, job["id"]) for job in out["jobs"]))
    assert all(r["status"] == "succeeded" for r in results)
    assert time.monotonic() - started < 3.5, "4 one-second jobs must overlap"
    assert "1-16 jobs" in errors(await run(client, "selftest 99 1"))[0]
    assert "numbers please" in errors(await run(client, "selftest many"))[0]


async def test_apikey_lifecycle(client, app_url):
    out = await run(client, 'apikey new "terminal key"')
    secret = next(block for block in out["blocks"] if block["type"] == "secret")
    raw_key = secret["text"]
    assert raw_key.startswith("nyx_") and "only time" in secret["note"]
    hint = next(block for block in out["blocks"] if block.get("template"))
    assert "{origin}/v1" in hint["text"]
    listing = cells(await run(client, "apikey ls"))
    assert raw_key[:12] in listing and raw_key not in listing
    key_id = (await client.get("/api/apikeys")).json()["keys"][0]["id"]
    async with httpx.AsyncClient(base_url=app_url) as raw:
        assert (await raw.get("/v1/models", headers={"Authorization": f"Bearer {raw_key}"})).status_code == 200
        assert "revoked" in texts(await run(client, f"apikey revoke {key_id[:8]}"))
        assert (await raw.get("/v1/models", headers={"Authorization": f"Bearer {raw_key}"})).status_code == 401
    assert "already revoked" in errors(await run(client, f"apikey revoke {key_id[:8]}"))[0]
    assert errors(await run(client, "apikey new"))


async def test_chars_ls_and_use(client, db):
    await db.execute(
        """INSERT INTO characters (name, persona, greeting, voice_engine, kokoro_voice, speech_rate, accent, is_builtin,
           consent_confirmed, created_at, updated_at)
           VALUES ('Ziggy', 'a cheerful synthwave DJ', 'yo!', 'kokoro', 'af_bella', 1.0, '#a78bfa', false, true, now(), now())"""
    )
    try:
        listing = cells(await run(client, "chars"))
        assert "NYX" in listing and "Ziggy" in listing and "kokoro:af_bella" in listing
        assert "Ziggy is now your active companion" in texts(await run(client, "chars use zig"))
        row = await db.fetchval("SELECT value FROM settings WHERE key = 'active_character_id'")
        ziggy = await db.fetchval("SELECT id FROM characters WHERE name = 'Ziggy'")
        assert f'"v": {ziggy}' in row
        assert "no character named" in errors(await run(client, "chars use nobody-here"))[0]
    finally:
        assert "NYX is now your active companion" in texts(await run(client, "chars use NYX"))
        await db.execute("DELETE FROM characters WHERE name = 'Ziggy'")


# ------------------------------------------------------------------ files
async def test_ls_cd_cat_pwd(client, data_dir):
    folder = workspace(data_dir) / "terminal-test"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "notes.txt").write_bytes("line one\r\nline two \u2713\n".encode("utf-8"))
    assert "terminal-test/" in cells(await run(client, "ls"))
    out = await run(client, "cd terminal-test")
    assert out["cwd"] == "terminal-test" and not errors(out)
    assert "notes.txt" in cells(await run(client, "ls -l", cwd="terminal-test"))
    out = await run(client, "cat notes.txt", cwd="terminal-test")
    code = next(block for block in out["blocks"] if block["type"] == "code")
    assert code["text"] == "line one\nline two \u2713\n" and code["lang"] == "txt"
    assert texts(await run(client, "pwd", cwd="terminal-test")).startswith("~/terminal-test")
    assert (await run(client, "cd ..", cwd="terminal-test"))["cwd"] == ""
    assert (await run(client, "cd ~", cwd="terminal-test"))["cwd"] == ""
    assert "not a directory" in errors(await run(client, "cd terminal-test/notes.txt"))[0]
    assert "no such directory" in errors(await run(client, "ls missing-dir"))[0]
    out = await run(client, "ls", cwd="../../windows")  # a bogus cwd is ignored, never trusted
    assert not errors(out)


@pytest.mark.parametrize("line", [
    "cat ../../etc/passwd", "ls ..", "cd ../..", "cat ~/../secret.txt", "rm -y ../secret.txt",
    "cat C:\\Windows\\win.ini", "ls C:/", "cat \\\\server\\share\\x", "cat //server/share/x", "cat notes.txt:hidden",
    "mkdir ../escape",
])
async def test_sandbox_escapes_are_refused(client, data_dir, line):
    (data_dir / "secret.txt").write_text("TOPSECRET-DATA", encoding="utf-8")
    out = await run(client, line)
    assert errors(out), line
    assert "permission denied" in errors(out)[0], errors(out)
    assert "TOPSECRET" not in str(out)
    assert not (data_dir / "escape").exists()


async def test_cat_refuses_large_binary_office_and_dirs(client, data_dir):
    root = workspace(data_dir)
    (root / "big.txt").write_text("x" * (70 * 1024), encoding="utf-8")
    (root / "blob.bin").write_bytes(b"\x00\x01\x02binary")
    (root / "report.docx").write_bytes(b"PK\x03\x04 not really")
    (root / "adir").mkdir(exist_ok=True)
    assert "too large" in errors(await run(client, "cat big.txt"))[0]
    assert "binary file" in errors(await run(client, "cat blob.bin"))[0]
    assert "office document" in errors(await run(client, "cat report.docx"))[0]
    assert "is a directory" in errors(await run(client, "cat adir"))[0]
    assert "no such file" in errors(await run(client, "cat nope.txt"))[0]
    assert (await run(client, "cat videos are the best videos"))["job"], "an English sentence is not a file path"


async def test_rm_needs_y_goes_to_recycle_and_restores(client, data_dir, db):
    target = workspace(data_dir) / "rm-me.txt"
    target.write_text("please keep me", encoding="utf-8")
    out = await run(client, "rm rm-me.txt")
    assert errors(out) == ["rm: refusing without -y"]
    assert target.exists()
    out = await run(client, "rm -y rm-me.txt")
    item_id = _id_after(texts(out))
    assert "recycle bin" in texts(out) and not target.exists()
    assert await db.fetchval("SELECT original_path FROM recycle_bin WHERE id = $1", item_id) == "rm-me.txt"
    assert "rm-me.txt" in cells(await run(client, "trash ls"))
    for refusal in (f"purge {item_id}", f"shred {item_id}", "rm -P -y rm-me.txt", "rm --permanent -y rm-me.txt"):
        out = await run(client, refusal)
        assert errors(out) and "permanent deletion" in errors(out)[0]
    assert await db.fetchval("SELECT count(*) FROM recycle_bin WHERE id = $1", item_id) == 1, "nothing was purged"
    out = await run(client, f"restore {item_id}")
    assert "restored" in texts(out)
    assert target.read_text(encoding="utf-8") == "please keep me"
    assert "no such file" in errors(await run(client, "rm -y definitely-missing.txt"))[0]
    assert errors(await run(client, "restore 99999999"))


async def test_rm_folder_needs_recursive(client, data_dir):
    folder = workspace(data_dir) / "old-folder"
    folder.mkdir(exist_ok=True)
    (folder / "a.txt").write_text("a", encoding="utf-8")
    assert "is a directory" in errors(await run(client, "rm -y old-folder"))[0]
    out = await run(client, "rm -rf ~/old-folder", cwd="old-folder")
    item_id = _id_after(texts(out))
    assert not folder.exists() and out["cwd"] == ""
    await run(client, f"restore {item_id}")
    assert (folder / "a.txt").read_text(encoding="utf-8") == "a"


async def test_mkdir_and_parse_errors(client, data_dir):
    out = await run(client, "mkdir projects/2026")
    assert "created ~/projects/2026/" in texts(out)
    assert (workspace(data_dir) / "projects" / "2026").is_dir()
    assert "parse error" in errors(await run(client, 'ls "my folder'))[0]
    assert "parse error" in errors(await run(client, "cat 'oops"))[0]


# ------------------------------------------------------------- completion
async def test_completion(client, data_dir):
    (workspace(data_dir) / "terminal-test").mkdir(parents=True, exist_ok=True)

    async def complete(line, cwd=""):
        resp = await client.get("/api/terminal/complete", params={"line": line, "cwd": cwd})
        assert resp.status_code == 200
        return resp.json()

    assert "todo" in (await complete("to"))["candidates"]
    assert (await complete("todo "))["candidates"] == ["ls", "add", "done", "undo", "rm"]
    assert (await complete("todo d"))["candidates"] == ["done"]
    assert (await complete("help se"))["candidates"] == ["search", "selftest"]
    assert "terminal-test/" in (await complete("cat ter"))["candidates"]
    assert (await complete("ls ../"))["candidates"] == []
    assert "NYX" in (await complete("chars use N"))["candidates"]
    assert (await complete("cd terminal-test/"))["token"] == "terminal-test/"


# ------------------------------------------------------------------- N+1
async def test_exec_query_count_does_not_grow(client):
    first = await client.post("/api/terminal/exec", json={"line": "todo ls -a"})
    for index in range(15):
        await client.post("/api/todos", json={"title": f"bulk terminal {index}"})
    second = await client.post("/api/terminal/exec", json={"line": "todo ls -a"})
    assert queries(second) == queries(first)
    first = await client.post("/api/terminal/exec", json={"line": "ls"})
    second = await client.post("/api/terminal/exec", json={"line": "ls"})
    assert queries(first) <= 1 and queries(second) <= 1


# ------------------------------------------------------------- browser e2e
def _chromium_ready() -> bool:
    from pathlib import Path
    import os

    base = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
    return base.exists() and any(child.name.startswith("chromium") for child in base.iterdir())


IGNORED_CONSOLE = ("icons8", "Failed to load resource", "favicon")


async def open_page(client, app_url, path):
    from playwright.async_api import async_playwright

    pw = await async_playwright().start()
    browser = await pw.chromium.launch()
    context = await browser.new_context(base_url=app_url, viewport={"width": 1400, "height": 900})
    await context.add_cookies([{"name": "nyx_sid", "value": client.cookies.get("nyx_sid"), "url": app_url}])
    page = await context.new_page()
    problems: list[str] = []
    page.on("console", lambda msg: problems.append(f"console {msg.type}: {msg.text}")
            if msg.type in ("error", "warning") and not any(skip in msg.text for skip in IGNORED_CONSOLE) else None)
    page.on("pageerror", lambda exc: problems.append(f"pageerror: {exc}"))
    await page.goto(path)
    return pw, browser, page, problems


@pytest.mark.e2e
@pytest.mark.skipif(not _chromium_ready(), reason="playwright chromium not installed")
async def test_terminal_in_a_real_browser(client, app_url):
    pw, browser, page, problems = await open_page(client, app_url, "/terminal")
    try:
        output = page.locator("#term-output")
        await output.get_by_text("Kernel:").wait_for(timeout=15000)  # neofetch banner on open
        term = page.locator("#term-input")
        await term.fill("help")
        await term.press("Enter")
        await output.get_by_text(":: talk to NYX").wait_for()
        await term.fill("todo add browser e2e task")
        await term.press("Enter")
        await output.get_by_text("browser e2e task", exact=False).first.wait_for()
        await term.fill("ask hello from the browser")
        await term.press("Enter")
        await output.locator(".nyx-term-answer").last.get_by_text("hello from the browser", exact=False).wait_for(timeout=20000)
        await output.get_by_text("\u00bb gemma", exact=False).last.wait_for()
        await term.fill("selft")
        await term.press("Tab")
        from playwright.async_api import expect

        await expect(term).to_have_value("selftest ")
        await term.fill("selftest 3 0.4")
        await term.press("Enter")
        await output.get_by_text("jobs finished in", exact=False).wait_for(timeout=20000)
        await term.press("Control+l")
        assert await output.locator("div").count() == 0
        await term.fill("history")
        await term.press("Enter")
        await output.get_by_text("selftest 3 0.4", exact=False).first.wait_for()
        assert (await page.locator("#term-prompt").inner_text()).strip() == "[tester@neuronyx ~]$"
        assert not problems, problems
    finally:
        await browser.close()
        await pw.stop()
