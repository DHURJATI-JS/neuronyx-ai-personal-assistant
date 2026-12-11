"""E-mail: drafts, sending, header-injection defence, threading, rate limit, AI help, action, IMAP."""

from __future__ import annotations

from collections import namedtuple

import pytest

from tests.helpers import follow_job, queries, wait_until

pytestmark = pytest.mark.asyncio

Response = namedtuple("Response", "result lines")


async def _clear_rate(redis):
    async for name in redis.scan_iter(match="nyx:rl:mail-send*"):
        await redis.delete(name)


async def _inbox_email(db, *, subject="Project update", sender="Alice <alice@remote.test>", message_id="<orig-1@remote.test>",
                       body="Hi, the project is on track.") -> int:
    return await db.fetchval(
        """INSERT INTO emails (folder, status, message_id, "references", from_addr, to_addrs, cc_addrs, subject, body_text,
                               seen, received_at, created_at, updated_at)
           VALUES ('inbox', 'ok', $1, '<root@remote.test>', $2, 'nyx@neuronyx.test', '', $3, $4, false, now(), now(), now())
           RETURNING id""",
        message_id, sender, subject, body,
    )


async def test_status(client):
    st = (await client.get("/api/mail/status")).json()
    assert st["smtp_configured"] is True and st["imap_configured"] is False
    assert st["from"] == "nyx@neuronyx.test"
    assert set(st["counts"]) == {"inbox", "draft", "sent", "trash"}


async def test_drafts_autosave_and_listing_queries(client):
    draft = (await client.post("/api/mail/drafts", json={"to": "a@b.co", "subject": "hi", "body": "first"})).json()
    updated = (await client.put(f"/api/mail/drafts/{draft['id']}", json={"to": ["a@b.co", "c@d.co"], "subject": "hi 2", "body": "second"})).json()
    assert updated["subject"] == "hi 2" and updated["to"] == ["a@b.co", "c@d.co"] and updated["body"] == "second"
    first = await client.get("/api/mail?folder=draft")
    for index in range(12):
        await client.post("/api/mail/drafts", json={"subject": f"bulk {index}", "body": "x"})
    second = await client.get("/api/mail?folder=draft")
    assert len(second.json()["emails"]) >= 13
    assert queries(second) == queries(first)
    assert (await client.put("/api/mail/drafts/999999", json={"body": "x"})).status_code == 404


async def test_send_requires_confirmation(client):
    resp = await client.post("/api/mail/send", json={"to": ["bob@example.com"], "subject": "x", "body": "y"})
    assert resp.status_code == 400


async def test_send_delivers_with_headers(client, mock, redis):
    await _clear_rate(redis)
    resp = await client.post("/api/mail/send", json={"to": ["bob@example.com"], "cc": "carol@example.com", "subject": "Lunch?",
                                                     "body": "Want to grab lunch?", "confirm": True})
    assert resp.status_code == 200, resp.text
    sent = resp.json()
    assert sent["folder"] == "sent" and sent["message_id"].startswith("<")
    mails = await mock.mails()
    assert len(mails) == 1
    assert sorted(mails[0]["to"]) == ["bob@example.com", "carol@example.com"]
    assert mails[0]["subject"] == "Lunch?" and mails[0]["message_id"] == sent["message_id"]
    assert "Want to grab lunch?" in mails[0]["body"]
    sent_list = (await client.get("/api/mail?folder=sent")).json()["emails"]
    assert any(m["id"] == sent["id"] for m in sent_list)


@pytest.mark.parametrize("to", ["bob@example.com\r\nBcc: evil@x.com", "bob@example.com, not-an-address", "<script>@x", "a b@c.com"])
async def test_invalid_or_injected_recipients_rejected(client, mock, to):
    resp = await client.post("/api/mail/send", json={"to": to, "subject": "x", "body": "y", "confirm": True})
    assert resp.status_code == 422
    assert await mock.mails() == []


async def test_subject_header_injection_is_neutralised(client, mock, redis):
    await _clear_rate(redis)
    resp = await client.post("/api/mail/send", json={"to": ["bob@example.com"], "subject": "Hello\r\nBcc: evil@x.com", "body": "y", "confirm": True})
    assert resp.status_code == 200
    mail = (await mock.mails())[0]
    assert mail["to"] == ["bob@example.com"]
    assert "\n" not in mail["subject"] and "\r" not in mail["subject"]


async def test_reply_threading(client, mock, redis, db):
    await _clear_rate(redis)
    original = await _inbox_email(db)
    draft = (await client.post(f"/api/mail/{original}/reply")).json()
    assert draft["to"] == ["alice@remote.test"]
    assert draft["subject"] == "Re: Project update"
    assert draft["in_reply_to"] == "<orig-1@remote.test>"
    assert "> Hi, the project is on track." in draft["body"]
    sent = await client.post("/api/mail/send", json={"draft_id": draft["id"], "body": "Great news, thanks!\n" + draft["body"], "confirm": True})
    assert sent.status_code == 200, sent.text
    mail = (await mock.mails())[-1]
    assert mail["in_reply_to"] == "<orig-1@remote.test>"
    refs = await db.fetchval('SELECT "references" FROM emails WHERE id = $1', draft["id"])
    assert "<root@remote.test>" in refs and "<orig-1@remote.test>" in refs


async def test_send_rate_limit(client, redis):
    from neuronyx.config import get_settings

    settings = get_settings()
    previous = settings.mail_send_limit_per_hour
    settings.mail_send_limit_per_hour = 2
    await _clear_rate(redis)
    try:
        for index in range(2):
            resp = await client.post("/api/mail/send", json={"to": ["x@example.com"], "subject": f"n{index}", "body": "b", "confirm": True})
            assert resp.status_code == 200
        resp = await client.post("/api/mail/send", json={"to": ["x@example.com"], "subject": "n3", "body": "b", "confirm": True})
        assert resp.status_code == 429 and "Retry-After" in resp.headers
    finally:
        settings.mail_send_limit_per_hour = previous
        await _clear_rate(redis)


async def test_ai_draft_is_saved_into_the_draft(client):
    draft = (await client.post("/api/mail/drafts", json={"to": "sam@example.com"})).json()
    job = (await client.post("/api/mail/ai", json={"mode": "draft", "prompt": "ask Sam to move the meeting to Friday", "draft_id": draft["id"]})).json()
    out = await follow_job(client, job["job_id"])
    assert out.status == "succeeded"
    assert "move the meeting to Friday" in out.result["body"]
    stored = (await client.get(f"/api/mail/{draft['id']}")).json()
    assert stored["body"] == out.result["body"], "the AI result must land in the draft even if nobody is watching"


async def test_ai_rewrite_reply_and_smart_replies(client, db):
    job = (await client.post("/api/mail/ai", json={"mode": "rewrite", "tone": "friendly", "subject": "Notice", "body": "Please send the files."})).json()
    out = await follow_job(client, job["job_id"])
    assert out.result["body"].startswith("(friendly)")
    original = await _inbox_email(db, subject="Dinner on Friday?", message_id="<dinner-1@remote.test>", body="Are you free for dinner?")
    job = (await client.post("/api/mail/ai", json={"mode": "reply", "email_id": original, "prompt": "say yes"})).json()
    out = await follow_job(client, job["job_id"])
    assert out.result["subject"] == "Re: Dinner on Friday?"
    job = (await client.post("/api/mail/ai", json={"mode": "smart_replies", "email_id": original})).json()
    out = await follow_job(client, job["job_id"])
    assert len(out.result["replies"]) == 3
    assert (await client.post("/api/mail/ai", json={"mode": "rewrite", "body": "  "})).status_code == 422


async def _proposed(client, text):
    created = (await client.post("/api/actions/propose", json={"text": text})).json()["actions"]
    assert created and created[0]["kind"] == "email.draft", created
    action_id = created[0]["id"]

    async def ready():
        action = (await client.get(f"/api/actions/{action_id}")).json()
        return action if action["status"] == "proposed" else None

    return await wait_until(ready, timeout=30)


async def test_email_action_sends_when_address_known(client, mock, redis):
    await _clear_rate(redis)
    action = await _proposed(client, "write an email to bob@example.com about the quarterly report")
    assert action["preview"]["to"] == ["bob@example.com"]
    assert action["preview"]["body"]
    result = (await client.post(f"/api/actions/{action['id']}/accept", json={"edits": {"subject": "Q3 report"}})).json()
    assert result["status"] == "accepted" and result["result"]["sent"] is True
    mail = (await mock.mails())[-1]
    assert mail["subject"] == "Q3 report" and mail["to"] == ["bob@example.com"]


async def test_email_action_without_address_becomes_draft(client, mock):
    action = await _proposed(client, "email Zebedee about lunch tomorrow")
    assert action["preview"]["to"] == []
    assert "No address found for Zebedee" in action["preview"]["note"]
    result = (await client.post(f"/api/actions/{action['id']}/accept", json={})).json()
    assert result["result"]["sent"] is False
    draft = (await client.get(f"/api/mail/{result['result']['email_id']}")).json()
    assert draft["folder"] == "draft"
    assert await mock.mails() == []


async def test_email_action_finds_known_contact(client, db):
    await _inbox_email(db, sender="Priya Raman <priya@remote.test>", message_id="<priya-1@remote.test>", subject="Hello")
    action = await _proposed(client, "email Priya about the launch party")
    assert action["preview"]["to"] == ["priya@remote.test"]


async def test_trash_restore_and_delete_forever(client, db):
    email_id = await _inbox_email(db, message_id="<trash-1@remote.test>", subject="Spammy")
    assert (await client.post(f"/api/mail/{email_id}/trash")).status_code == 200
    assert any(m["id"] == email_id for m in (await client.get("/api/mail?folder=trash")).json()["emails"])
    assert (await client.delete(f"/api/mail/{email_id}")).status_code == 400
    restored = (await client.post(f"/api/mail/{email_id}/restore")).json()
    assert restored["folder"] == "inbox"
    assert (await client.delete(f"/api/mail/{email_id}?confirm=true")).status_code == 404, "only trash can be purged"
    await client.post(f"/api/mail/{email_id}/trash")
    assert (await client.delete(f"/api/mail/{email_id}?confirm=true")).status_code == 200
    assert (await client.get(f"/api/mail/{email_id}")).status_code == 404


# ------------------------------------------------------------------ parsing
RAW_MULTIPART = (
    b"From: =?utf-8?q?Jos=C3=A9_P=C3=A9rez?= <jose@example.com>\r\n"
    b"To: me@neuronyx.test, Other <other@example.com>\r\n"
    b"Cc: cc@example.com\r\n"
    b"Subject: =?utf-8?B?Q2Fmw6kgbWVldGluZyDimJU=?=\r\n"
    b"Date: Tue, 08 Dec 2026 10:30:00 +0100\r\n"
    b"Message-ID: <multi-1@example.com>\r\n"
    b"In-Reply-To: <parent@example.com>\r\n"
    b"MIME-Version: 1.0\r\n"
    b"Content-Type: multipart/mixed; boundary=\"OUTER\"\r\n\r\n"
    b"--OUTER\r\n"
    b"Content-Type: multipart/alternative; boundary=\"INNER\"\r\n\r\n"
    b"--INNER\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nSee you at the caf\xc3\xa9 at 3pm.\r\n"
    b"--INNER\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>See you at the <b>caf\xc3\xa9</b></p>\r\n"
    b"--INNER--\r\n"
    b"--OUTER\r\n"
    b"Content-Type: application/pdf; name=\"agenda.pdf\"\r\n"
    b"Content-Disposition: attachment; filename=\"agenda.pdf\"\r\n"
    b"Content-Transfer-Encoding: base64\r\n\r\nJVBERi0xLjQKJcOkw7zDtsOf\r\n"
    b"--OUTER--\r\n"
)
RAW_HTML_ONLY = (
    b"From: news@example.com\r\nTo: me@neuronyx.test\r\nSubject: Weekly digest\r\nMessage-ID: <html-1@example.com>\r\n"
    b"Content-Type: text/html; charset=utf-8\r\n\r\n"
    b"<html><head><style>p{color:red}</style><script>alert(1)</script></head><body><h1>Top stories</h1>"
    b"<p>First &amp; foremost</p><ul><li>one</li><li>two</li></ul></body></html>"
)


async def test_parse_multipart_message():
    from neuronyx.services.mail import parse_message

    parsed = parse_message(RAW_MULTIPART)
    assert parsed["subject"] == "Café meeting ☕"
    assert parsed["from"] == "jose@example.com" and "José" in parsed["from_display"]
    assert parsed["to"] == ["me@neuronyx.test", "other@example.com"] and parsed["cc"] == ["cc@example.com"]
    assert parsed["body"] == "See you at the café at 3pm."
    assert parsed["message_id"] == "<multi-1@example.com>" and parsed["in_reply_to"] == "<parent@example.com>"
    assert parsed["attachments"][0]["filename"] == "agenda.pdf" and parsed["attachments"][0]["size"] > 0
    assert parsed["date"].year == 2026


async def test_parse_html_only_message():
    from neuronyx.services.mail import parse_message

    parsed = parse_message(RAW_HTML_ONLY)
    assert "alert" not in parsed["body"] and "color" not in parsed["body"]
    assert "Top stories" in parsed["body"] and "First & foremost" in parsed["body"] and "- one" in parsed["body"]


async def test_extract_fetch_messages():
    from neuronyx.services.mail import extract_fetch_messages

    lines = [b"1 FETCH (UID 42 BODY[] {12}", bytearray(b"Subject: x\r\n"), b")", b"Fetch completed."]
    assert extract_fetch_messages(lines) == [("42", b"Subject: x\r\n")]


class FakeIMAP:
    def __init__(self, messages: dict[str, bytes]) -> None:
        self.messages = messages
        self.fetched: list[str] = []

    async def wait_hello_from_server(self):
        return None

    async def login(self, user, password):
        return Response("OK", [b"LOGIN completed"])

    async def select(self, mailbox="INBOX"):
        return Response("OK", [f"{len(self.messages)} EXISTS".encode()])

    async def uid_search(self, *criteria, charset="utf-8"):
        return Response("OK", [" ".join(self.messages).encode(), b"Search completed."])

    async def uid(self, command, uid, parts):
        self.fetched.append(uid)
        raw = self.messages[uid]
        return Response("OK", [f"1 FETCH (UID {uid} BODY[] {{{len(raw)}}}".encode(), bytearray(raw), b")", b"Fetch completed."])

    async def logout(self):
        return Response("OK", [b"BYE"])


async def test_imap_sync_with_fake_client(client, monkeypatch):
    from neuronyx.config import get_settings
    from neuronyx.services import mail as mail_service

    fake = FakeIMAP({"101": RAW_MULTIPART, "102": RAW_HTML_ONLY})
    monkeypatch.setattr(mail_service, "imap_client_factory", lambda: fake)
    settings = get_settings()
    monkeypatch.setattr(settings, "imap_host", "imap.mock.test")
    monkeypatch.setattr(settings, "imap_username", "me@neuronyx.test")
    job = (await client.post("/api/mail/sync")).json()
    out = await follow_job(client, job["job_id"])
    assert out.status == "succeeded" and out.result["added"] == 2
    inbox = (await client.get("/api/mail?folder=inbox&q=digest")).json()["emails"]
    assert inbox and inbox[0]["subject"] == "Weekly digest" and inbox[0]["seen"] is False
    again = await follow_job(client, (await client.post("/api/mail/sync")).json()["job_id"])
    assert again.result["added"] == 0, "already-synced messages must not be duplicated"
    assert fake.fetched == ["101", "102"]


async def test_sync_requires_imap(client):
    assert (await client.post("/api/mail/sync")).status_code == 409


async def test_mail_page_renders(client):
    resp = await client.get("/mail?folder=draft")
    assert resp.status_code == 200
    assert "REVIEW BEFORE SENDING" in resp.text and 'data-page="mail"' in resp.text
