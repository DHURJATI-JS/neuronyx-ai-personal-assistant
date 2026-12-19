"""E-mail: SMTP sending (aiosmtplib), IMAP sync (aioimaplib), drafts, and AI writing help.

* Addresses are validated structurally (``core.text.is_email_address``) and header values are
  stripped of CR/LF, so user or model input can never inject extra headers (Bcc:, etc.).
* Sending is rate limited (``NYX_MAIL_SEND_LIMIT_PER_HOUR``) and requires an explicit confirm flag.
* Replies carry ``In-Reply-To`` / ``References`` so clients thread them correctly.
* AI help (draft, rewrite in a tone, reply, three smart replies) runs as the ``mail.compose`` job; the
  result is written straight into the draft, so it survives a closed tab.
* ``email.draft`` is the action kind used by chat / live talk ("email bob that ...").
"""

from __future__ import annotations

import logging
from collections import namedtuple
from collections.abc import Callable
from datetime import UTC, datetime
from email import message_from_bytes
from email.message import EmailMessage, Message
from email.policy import default as default_policy
from email.utils import formatdate, make_msgid, parseaddr
from html.parser import HTMLParser
from typing import Any

import aiosmtplib
from sqlalchemy import func, or_, select

from ..config import get_settings
from ..core.jobs import JobContext, JobFatal, enqueue, handler
from ..core.paging import DEFAULT_PAGE, Page, fetch_page
from ..core.text import first_line, is_email_address, split_addresses, truncate_chars
from ..db import session_scope
from ..llm.base import AllProvidersFailed, ChatMessage
from ..models import Email
from ..security.ratelimit import hit, peek
from ..state import state
from . import actions as actions_service
from .memory import TOPIC_BY_KEY, active_facts

log = logging.getLogger("neuronyx.mail")

FOLDERS = ("inbox", "draft", "sent", "trash")
TONES = {
    "formal": "more formal and professional",
    "friendly": "warmer and friendlier, still respectful",
    "shorter": "shorter and more direct (at most half the length)",
    "longer": "more detailed and complete, adding helpful structure but no invented facts",
    "grammar": "grammatically correct with fixed spelling and punctuation, otherwise unchanged",
    "polite": "more polite and tactful",
    "confident": "more confident and assertive, without being rude",
}


class MailError(ValueError):
    """A user-facing validation or delivery problem."""


class RateLimited(MailError):
    def __init__(self, reset_in: int) -> None:
        super().__init__(f"Hourly send limit reached - try again in {max(1, reset_in // 60)} min.")
        self.reset_in = reset_in


# ------------------------------------------------------------------ helpers
def clean_header(value: str, limit: int = 500) -> str:
    """Header-safe single line: CR/LF and other control characters become spaces."""
    cleaned = "".join(" " if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in str(value or ""))
    return " ".join(cleaned.split())[:limit]


def parse_recipients(value: Any) -> list[str]:
    """Accept a list or a comma/semicolon separated string; every entry must be a plain address."""
    if value is None:
        return []
    items = value if isinstance(value, list) else split_addresses(str(value))
    out: list[str] = []
    for raw in items:
        candidate = str(raw).strip()
        if not candidate:
            continue
        if "<" in candidate and candidate.endswith(">"):
            candidate = candidate[candidate.rfind("<") + 1 : -1].strip()
        if not is_email_address(candidate):
            raise MailError(f"invalid e-mail address: {clean_header(candidate, 80)!r}")
        if candidate.lower() not in (existing.lower() for existing in out):
            out.append(candidate)
    if len(out) > 50:
        raise MailError("too many recipients (max 50)")
    return out


def sender_identity() -> tuple[str, str]:
    """(display name, address) used for From:."""
    settings = get_settings()
    name, addr = parseaddr(settings.mail_from or "")
    if not addr:
        addr = settings.smtp_username if is_email_address(settings.smtp_username or "") else ""
    return (name or settings.user_display_name, addr)


def serialize_email(item: "Email | ListRow", full: bool = True) -> dict[str, Any]:
    body = item.body_text or ""
    return {
        "id": item.id,
        "folder": item.folder,
        "status": item.status,
        "message_id": item.message_id,
        "in_reply_to": item.in_reply_to,
        "from": item.from_addr,
        "to": split_addresses(item.to_addrs or ""),
        "cc": split_addresses(item.cc_addrs or ""),
        "subject": item.subject,
        "body": body if full else "",
        "snippet": truncate_chars(" ".join(body.split()), 160),
        "error": item.error,
        "seen": item.seen,
        "received_at": item.received_at.isoformat() if item.received_at else None,
        "sent_at": item.sent_at.isoformat() if item.sent_at else None,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


# What a row of the mail list needs. The database cuts the long columns: a newsletter body is easily 200 KB, and a
# mailing list can put thousands of addresses in To:.
SNIPPET_SOURCE = 600  # characters of the body; the snippet made from them is 160
MAX_LIST_ADDRS = 4000  # the same cap a draft has
LIST_COLUMNS = (
    Email.id, Email.folder, Email.status, Email.message_id, Email.in_reply_to, Email.from_addr, Email.subject, Email.error,
    Email.seen, Email.received_at, Email.sent_at, Email.created_at, Email.updated_at,
    func.left(Email.to_addrs, MAX_LIST_ADDRS).label("to_addrs"), func.left(Email.cc_addrs, MAX_LIST_ADDRS).label("cc_addrs"),
    func.left(Email.body_text, SNIPPET_SOURCE).label("body_text"),
)
ListRow = namedtuple("ListRow", [column.key for column in LIST_COLUMNS])
LIST_ORDER = (func.coalesce(Email.received_at, Email.sent_at, Email.updated_at, Email.created_at).desc(), Email.id.desc())


def _whole_addresses(value: str) -> str:
    """Without the address the database cut in half (if it cut any)."""
    return value.rpartition(",")[0] if len(value) >= MAX_LIST_ADDRS else value


async def list_emails(folder: str, query: str = "", *, limit: int = DEFAULT_PAGE, cursor: str | None = None) -> Page:
    """One page of a folder, newest first (index ix_emails_page). The search covers the whole folder, in SQL."""
    stmt = select(*LIST_COLUMNS).where(Email.folder == folder)
    query = query.replace("\x00", "").strip()
    if query:
        searched = (Email.subject, Email.from_addr, Email.to_addrs, Email.body_text)
        stmt = stmt.where(or_(*(column.icontains(query, autoescape=True) for column in searched)))
    async with session_scope() as db:
        page = await fetch_page(db, stmt, LIST_ORDER, limit=limit, cursor=cursor)
    rows = (ListRow._make(row) for row in page.items)
    page.items = [
        serialize_email(row._replace(to_addrs=_whole_addresses(row.to_addrs), cc_addrs=_whole_addresses(row.cc_addrs)), full=False)
        for row in rows
    ]
    return page


# --------------------------------------------------------------- HTML -> text
class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "section", "article", "table", "ul", "ol"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001 - HTMLParser API
        if tag in ("script", "style", "head", "title"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("- ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "head", "title") and self.skip:
            self.skip -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # malformed markup: keep whatever was extracted
        pass
    lines = [" ".join(line.split()) for line in "".join(parser.parts).split("\n")]
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


# ------------------------------------------------------------- MIME parsing
def _addresses(header: Any) -> list[str]:
    found = []
    for address in getattr(header, "addresses", ()) or ():
        spec = getattr(address, "addr_spec", "")
        if spec:
            found.append(spec)
    if not found and header:
        _, addr = parseaddr(str(header))
        if addr:
            found.append(addr)
    return found


def _content(part: Message) -> str:
    try:
        return str(part.get_content())
    except (LookupError, ValueError, AttributeError):
        payload = part.get_payload(decode=True) or b""
        return payload.decode("utf-8", "replace") if isinstance(payload, bytes) else str(payload)


def parse_message(raw: bytes) -> dict[str, Any]:
    """RFC 822 bytes -> plain dict (stdlib email package with policy=default)."""
    msg = message_from_bytes(raw, policy=default_policy)
    body_part = None
    try:
        body_part = msg.get_body(preferencelist=("plain", "html"))
    except (KeyError, AttributeError):
        body_part = None
    if body_part is None and not msg.is_multipart():
        body_part = msg
    text = ""
    if body_part is not None:
        text = _content(body_part)
        if body_part.get_content_type() == "text/html":
            text = html_to_text(text)
    attachments = []
    try:
        for part in msg.iter_attachments():
            payload = part.get_payload(decode=True) or b""
            attachments.append({"filename": clean_header(part.get_filename() or "attachment", 200),
                                "content_type": part.get_content_type(), "size": len(payload)})
    except (KeyError, AttributeError, TypeError):
        pass
    sent = None
    date_header = msg["date"]
    if date_header is not None:
        sent = getattr(date_header, "datetime", None)
    if sent is not None and sent.tzinfo is None:
        sent = sent.replace(tzinfo=UTC)
    from_list = _addresses(msg["from"])
    return {
        "message_id": clean_header(str(msg["message-id"] or ""), 300) or None,
        "in_reply_to": clean_header(str(msg["in-reply-to"] or ""), 300) or None,
        "references": clean_header(str(msg["references"] or ""), 4000),
        "from": from_list[0] if from_list else clean_header(str(msg["from"] or ""), 320),
        "from_display": clean_header(str(msg["from"] or ""), 320),
        "to": _addresses(msg["to"]),
        "cc": _addresses(msg["cc"]),
        "subject": clean_header(str(msg["subject"] or ""), 500),
        "date": sent,
        "body": text.strip()[:200_000],
        "attachments": attachments,
    }


# ------------------------------------------------------------------- SMTP
def build_message(*, to: list[str], cc: list[str], subject: str, body: str, in_reply_to: str | None,
                  references: str | None) -> EmailMessage:
    name, sender = sender_identity()
    if not sender:
        raise MailError("set NYX_MAIL_FROM (or an SMTP username that is an address) in .env")
    msg = EmailMessage(policy=default_policy)
    msg["From"] = f"{clean_header(name, 120)} <{sender}>"
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = clean_header(subject, 500) or "(no subject)"
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    if in_reply_to:
        msg["In-Reply-To"] = clean_header(in_reply_to, 300)
        chain = clean_header(f"{references or ''} {in_reply_to}", 4000).split()
        deduped = []
        for ref in chain:
            if ref not in deduped:
                deduped.append(ref)
        msg["References"] = " ".join(deduped[-20:])
    msg["X-Mailer"] = "NEURONYX"
    msg.set_content(body or "")
    return msg


async def deliver(message: EmailMessage, recipients: list[str]) -> None:
    settings = get_settings()
    if not settings.smtp_configured:
        raise MailError("SMTP is not configured (NYX_SMTP_HOST / NYX_MAIL_FROM in .env)")
    options: dict[str, Any] = {
        "hostname": settings.smtp_host,
        "port": settings.smtp_port,
        "timeout": 30,
        "use_tls": settings.smtp_ssl,
        "start_tls": settings.smtp_starttls if not settings.smtp_ssl else False,
    }
    if settings.smtp_username:
        options["username"] = settings.smtp_username
        options["password"] = settings.smtp_password.get_secret_value()
    try:
        await aiosmtplib.send(message, recipients=recipients, **options)
    except aiosmtplib.SMTPException as exc:
        raise MailError(f"SMTP error: {exc}") from exc
    except OSError as exc:
        raise MailError(f"cannot reach the SMTP server: {exc}") from exc


async def send_email_record(email_id: int) -> dict[str, Any]:
    """Send a stored draft; on success it moves to Sent. Raises MailError on validation/delivery problems."""
    settings = get_settings()
    async with session_scope() as db:
        item = await db.get(Email, email_id)
        if item is None or item.folder not in ("draft", "outbox"):
            raise MailError("draft not found")
        to = parse_recipients(item.to_addrs)
        cc = parse_recipients(item.cc_addrs)
        if not to:
            raise MailError("add at least one recipient")
        message = build_message(to=to, cc=cc, subject=item.subject, body=item.body_text,
                                in_reply_to=item.in_reply_to, references=item.references)
        item.status = "sending"
    limit = await hit("mail-send", limit=max(1, settings.mail_send_limit_per_hour), window_s=3600)
    if not limit.allowed:
        async with session_scope() as db:
            item = await db.get(Email, email_id)
            item.status = "ok"
        raise RateLimited(limit.reset_in)
    try:
        await deliver(message, to + cc)
    except MailError as exc:
        async with session_scope() as db:
            item = await db.get(Email, email_id)
            item.status = "failed"
            item.error = str(exc)[:1000]
        raise
    async with session_scope() as db:
        item = await db.get(Email, email_id)
        item.folder = "sent"
        item.status = "ok"
        item.error = None
        item.message_id = str(message["Message-ID"])
        item.references = str(message["References"] or "")
        item.from_addr = str(message["From"])
        item.sent_at = datetime.now(UTC)
        item.seen = True
        await db.flush()
        return serialize_email(item)


async def save_draft(fields: dict[str, Any], draft_id: int | None = None) -> dict[str, Any]:
    """Create or update a draft. Addresses are stored as typed; they are validated on send."""
    async with session_scope() as db:
        if draft_id is not None:
            item = await db.get(Email, draft_id)
            if item is None or item.folder != "draft":
                raise MailError("draft not found")
        else:
            item = Email(folder="draft", status="ok", seen=True)
            db.add(item)
        if "to" in fields:
            item.to_addrs = ", ".join(_as_list(fields["to"]))[:4000]
        if "cc" in fields:
            item.cc_addrs = ", ".join(_as_list(fields["cc"]))[:4000]
        if "subject" in fields:
            item.subject = clean_header(fields["subject"] or "", 500)
        if "body" in fields:
            item.body_text = str(fields["body"] or "")[:200_000]
        for key in ("in_reply_to", "references"):
            if key in fields and fields[key] is not None:
                setattr(item, key, clean_header(fields[key], 4000 if key == "references" else 300))
        if item.status == "failed":
            item.status = "ok"
        await db.flush()
        return serialize_email(item)


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [clean_header(v, 320) for v in value if str(v).strip()]
    return [clean_header(v, 320) for v in split_addresses(str(value))]


async def create_reply_draft(email_id: int, reply_all: bool = False) -> dict[str, Any]:
    async with session_scope() as db:
        original = await db.get(Email, email_id)
        if original is None:
            raise MailError("email not found")
        _, own = sender_identity()
        if original.folder == "sent":
            to = split_addresses(original.to_addrs)
        else:
            _, sender = parseaddr(original.from_addr or "")
            to = [sender] if sender else []
        cc: list[str] = []
        if reply_all:
            for addr in split_addresses(original.to_addrs) + split_addresses(original.cc_addrs):
                if addr.lower() != (own or "").lower() and addr not in to:
                    cc.append(addr)
        subject = original.subject or ""
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}".strip()
        stamp = (original.received_at or original.sent_at or original.created_at or datetime.now(UTC)).strftime("%a %d %b %Y %H:%M")
        quoted = "\n".join(f"> {line}" for line in (original.body_text or "").splitlines()[:200])
        body = f"\n\nOn {stamp}, {original.from_addr or 'they'} wrote:\n{quoted}"
        reply = Email(
            folder="draft", status="ok", seen=True, to_addrs=", ".join(to), cc_addrs=", ".join(cc),
            subject=clean_header(subject, 500), body_text=body, in_reply_to=original.message_id,
            references=clean_header(f"{original.references or ''} {original.message_id or ''}", 4000),
        )
        db.add(reply)
        await db.flush()
        return serialize_email(reply)


async def lookup_address(name: str) -> str | None:
    """Best-effort: find the address of a person you already exchanged mail with ("email Bob ...")."""
    name = name.strip().lower()
    if len(name) < 2 or name.startswith("my "):
        return None
    pattern = f"%{name}%"
    async with session_scope() as db:
        rows = (
            await db.execute(
                select(Email.from_addr, Email.to_addrs)
                .where(or_(Email.from_addr.ilike(pattern), Email.to_addrs.ilike(pattern)))
                .order_by(Email.created_at.desc())
                .limit(20)
            )
        ).all()
    for from_addr, to_addrs in rows:
        for candidate in [from_addr or ""] + split_addresses(to_addrs or ""):
            display, addr = parseaddr(candidate)
            if addr and is_email_address(addr) and (name in addr.lower() or name in display.lower()):
                return addr
    return None


async def status() -> dict[str, Any]:
    settings = get_settings()
    _, sender = sender_identity()
    async with session_scope() as db:
        counts = dict(
            (await db.execute(select(Email.folder, func.count(Email.id)).group_by(Email.folder))).all()
        )
        unread = await db.scalar(select(func.count(Email.id)).where(Email.folder == "inbox", Email.seen.is_(False)))
    return {
        "smtp_configured": settings.smtp_configured,
        "imap_configured": settings.imap_configured,
        "from": sender,
        "send_limit_per_hour": settings.mail_send_limit_per_hour,
        "sent_this_hour": await peek("mail-send", 3600),
        "counts": {folder: counts.get(folder, 0) for folder in FOLDERS},
        "unread": unread or 0,
    }


# ------------------------------------------------------------------- IMAP
def _default_imap_factory():
    import aioimaplib

    settings = get_settings()
    if settings.imap_ssl:
        return aioimaplib.IMAP4_SSL(host=settings.imap_host, port=settings.imap_port, timeout=30)
    return aioimaplib.IMAP4(host=settings.imap_host, port=settings.imap_port, timeout=30)


# Tests (and alternative providers) can replace this with a fake client exposing the same coroutines.
imap_client_factory: Callable[[], Any] = _default_imap_factory


def extract_fetch_messages(lines: list[Any]) -> list[tuple[str, bytes]]:
    """aioimaplib FETCH response lines -> [(uid, raw RFC822 bytes)] (literal blocks are bytearrays)."""
    found: list[tuple[str, bytes]] = []
    header = ""
    for line in lines:
        if isinstance(line, bytearray):
            uid = ""
            tokens = header.replace("(", " ").replace(")", " ").split()
            for index, token in enumerate(tokens):
                if token.upper() == "UID" and index + 1 < len(tokens):
                    uid = tokens[index + 1]
            found.append((uid, bytes(line)))
        elif isinstance(line, (bytes, str)):
            header = line.decode("utf-8", "replace") if isinstance(line, bytes) else line
    return found


async def sync_inbox(limit: int = 50, ctx: JobContext | None = None) -> dict[str, Any]:
    settings = get_settings()
    if not settings.imap_configured:
        raise MailError("IMAP is not configured (NYX_IMAP_HOST / NYX_IMAP_USERNAME in .env)")
    client = imap_client_factory()
    await client.wait_hello_from_server()
    login = await client.login(settings.imap_username, settings.imap_password.get_secret_value())
    if getattr(login, "result", "OK") != "OK":
        raise MailError("IMAP login failed")
    added = 0
    try:
        await client.select("INBOX")
        search = await client.uid_search("ALL")
        first = search.lines[0] if search.lines else b""
        raw_ids = first.decode() if isinstance(first, (bytes, bytearray)) else str(first)
        uids = [token for token in raw_ids.split() if token.isdigit()][-limit:]
        async with session_scope() as db:
            known = set(
                (await db.execute(select(Email.imap_uid).where(Email.imap_uid.in_(uids or ["-"])))).scalars().all()
            )
        fresh = [uid for uid in uids if uid not in known]
        for position, uid in enumerate(fresh):
            response = await client.uid("fetch", uid, "(BODY.PEEK[])")
            for fetched_uid, raw in extract_fetch_messages(response.lines):
                parsed = parse_message(raw)
                async with session_scope() as db:
                    if parsed["message_id"]:
                        exists = await db.scalar(select(func.count(Email.id)).where(Email.message_id == parsed["message_id"]))
                        if exists:
                            continue
                    db.add(Email(
                        folder="inbox", status="ok", imap_uid=fetched_uid or uid, message_id=parsed["message_id"],
                        in_reply_to=parsed["in_reply_to"], references=parsed["references"],
                        from_addr=parsed["from_display"] or parsed["from"], to_addrs=", ".join(parsed["to"]),
                        cc_addrs=", ".join(parsed["cc"]), subject=parsed["subject"], body_text=parsed["body"],
                        received_at=parsed["date"] or datetime.now(UTC), seen=False,
                    ))
                    added += 1
            if ctx is not None:
                await ctx.progress(int((position + 1) * 100 / max(1, len(fresh))), f"fetched {position + 1}/{len(fresh)}")
    finally:
        try:
            await client.logout()
        except Exception:  # noqa: BLE001 - logout is best effort
            pass
    return {"checked": len(uids), "added": added}


@handler("mail.sync")
async def sync_job(ctx: JobContext) -> dict[str, Any]:
    try:
        result = await sync_inbox(int(ctx.payload.get("limit", 50)), ctx)
    except MailError as exc:
        raise JobFatal(str(exc)) from exc
    result["link"] = "/mail?folder=inbox"
    return result


# --------------------------------------------------------------- AI writing
def _sign_name() -> str:
    name, _ = sender_identity()
    return name or "[Your name]"


async def _context_block() -> str:
    facts = await active_facts(5)
    if not facts:
        return ""
    lines = []
    for fact in facts:
        topic = TOPIC_BY_KEY.get(fact.topic)
        lines.append(f"- {topic.said if topic else fact.topic}: \"{truncate_chars(fact.text, 160)}\"")
    return "Things the user mentioned recently (use only if relevant to this e-mail):\n" + "\n".join(lines)


def _system(task: str, extra: str = "") -> str:
    return (
        f"You write e-mails on behalf of the user. Write in the first person, in the user's voice: natural, clear and "
        f"concise. Never invent facts, dates, numbers or promises the user did not give - use a short [placeholder] "
        f"instead. Sign off with the name \"{_sign_name()}\". The body is plain text with line breaks, no Markdown. "
        f"{extra}\nReturn JSON only: {{\"subject\": \"...\", \"body\": \"...\"}}. TASK_ID: {task}"
    )


def _coerce(data: Any, fallback_subject: str, fallback_text: str) -> dict[str, str]:
    subject, body = fallback_subject, fallback_text
    if isinstance(data, dict):
        subject = str(data.get("subject") or fallback_subject)
        body = str(data.get("body") or fallback_text)
    return {"subject": clean_header(subject, 300), "body": body.strip()}


async def ai_compose(mode: str, *, prompt: str = "", subject: str = "", body: str = "", tone: str = "",
                     email_id: int | None = None, to_name: str = "") -> dict[str, Any]:
    router = state().router
    original = None
    if email_id is not None:
        async with session_scope() as db:
            original = await db.get(Email, email_id)
    source = ""
    if original is not None:
        source = (f"From: {original.from_addr}\nTo: {original.to_addrs}\nSubject: {original.subject}\n\n"
                  f"{truncate_chars(original.body_text or '', 3500)}")
    if mode == "draft":
        context = await _context_block()
        messages = [
            ChatMessage("system", _system("mail_draft", context)),
            ChatMessage("user", f"Write an e-mail{(' to ' + to_name) if to_name else ''}.\nInstructions: {prompt or subject or 'a short, friendly note'}"),
        ]
    elif mode == "rewrite":
        instruction = TONES.get(tone, TONES["formal"])
        messages = [
            ChatMessage("system", _system("mail_rewrite", f"Rewrite the user's e-mail to be {instruction}. Keep the meaning and every fact.")),
            ChatMessage("user", f"Tone: {tone or 'formal'}\nSubject: {subject}\n\n{body}"),
        ]
    elif mode == "reply":
        messages = [
            ChatMessage("system", _system("mail_reply", "Draft a reply to the e-mail the user received.")),
            ChatMessage("user", f"E-mail received:\n{source or body}\n\nHow I want to reply: {prompt or 'a helpful, polite reply'}"),
        ]
    elif mode == "smart_replies":
        messages = [
            ChatMessage("system", "Suggest three short, distinct replies (one or two sentences each) to the e-mail: one that agrees or "
                                  "accepts, one that asks a clarifying question, one that politely declines or postpones. "
                                  "Return JSON only: {\"replies\": [\"...\", \"...\", \"...\"]}. TASK_ID: mail_smart_replies"),
            ChatMessage("user", source or body or prompt),
        ]
        data, completion = await router.complete_json(messages, route="general", max_tokens=400)
        replies = [str(r).strip() for r in (data.get("replies", []) if isinstance(data, dict) else []) if str(r).strip()]
        return {"replies": replies[:3], "provider": completion.provider}
    else:
        raise MailError(f"unknown mode {mode!r}")
    fallback_subject = subject or (f"Re: {original.subject}" if original is not None and mode == "reply" else first_line(prompt, 60)) or "Hello"
    try:
        data, completion = await router.complete_json(messages, route="general", max_tokens=900)
        result = _coerce(data, fallback_subject, "")
        provider = completion.provider
    except ValueError:  # the model answered with prose: use it as the body
        completion = await router.complete(messages, route="general", max_tokens=900)
        result = _coerce(None, fallback_subject, completion.text)
        provider = completion.provider
    if mode == "reply" and original is not None:  # threading: a reply keeps the original subject
        base = original.subject or ""
        result["subject"] = base if base.lower().startswith("re:") else f"Re: {base}".strip()
    result["provider"] = provider
    return result


@handler("mail.compose")
async def compose_job(ctx: JobContext) -> dict[str, Any]:
    payload = ctx.payload
    mode = payload.get("mode", "draft")
    await ctx.progress(10, "writing")
    try:
        result = await ai_compose(
            mode, prompt=payload.get("prompt", ""), subject=payload.get("subject", ""), body=payload.get("body", ""),
            tone=payload.get("tone", ""), email_id=payload.get("email_id"), to_name=payload.get("to_name", ""),
        )
    except AllProvidersFailed as exc:
        raise JobFatal("no language model is reachable right now") from exc
    except MailError as exc:
        raise JobFatal(str(exc)) from exc
    draft_id = payload.get("draft_id")
    if draft_id and mode in ("draft", "rewrite", "reply"):
        try:
            await save_draft({"subject": result["subject"], "body": result["body"]}, draft_id)
        except MailError:
            draft_id = None
    result.update({"mode": mode, "draft_id": draft_id, "link": f"/mail?draft={draft_id}" if draft_id else "/mail"})
    return result


async def start_compose(payload: dict[str, Any]) -> str:
    title = {"draft": "AI e-mail draft", "rewrite": f"rewrite e-mail ({payload.get('tone') or 'formal'})",
             "reply": "AI reply draft", "smart_replies": "smart replies"}.get(payload.get("mode", ""), "AI e-mail")
    return await enqueue("mail.compose", payload, title=title, notify=True, max_attempts=2)


# ----------------------------------------------------------- action kind
async def _action_prepare(draft: actions_service.ActionDraft) -> dict[str, Any]:
    params = draft.params
    recipients = [addr for addr in params.get("to") or [] if is_email_address(addr)]
    to_name = str(params.get("to_name") or "")
    note = ""
    if not recipients and to_name:
        found = await lookup_address(to_name)
        if found:
            recipients = [found]
        else:
            note = f"No address found for {to_name} - add one, or accept to keep it as a draft."
    elif not recipients:
        note = "Add a recipient, or accept to keep it as a draft."
    if draft.ctx is not None:
        await draft.ctx.progress(30, "drafting")
    instructions = str(params.get("instructions") or draft.request_text or params.get("topic") or "")
    result = await ai_compose("draft", prompt=instructions, to_name=to_name if not recipients else "")
    preview = {"to": recipients, "to_name": to_name, "cc": [], "subject": result["subject"], "body": result["body"]}
    if note:
        preview["note"] = note
    if not get_settings().smtp_configured:
        preview["note"] = (preview.get("note", "") + " SMTP is not configured, so accepting saves a draft.").strip()
    return preview


async def _action_commit(draft: actions_service.ActionDraft) -> dict[str, Any]:
    preview = draft.preview
    fields = {"to": preview.get("to") or [], "cc": preview.get("cc") or [], "subject": preview.get("subject", ""),
              "body": preview.get("body", "")}
    try:
        recipients = parse_recipients(fields["to"])
        parse_recipients(fields["cc"])
    except MailError:
        recipients = []
    saved = await save_draft(fields)
    if recipients and get_settings().smtp_configured:
        sent = await send_email_record(saved["id"])
        return {"email_id": sent["id"], "sent": True, "link": "/mail?folder=sent"}
    return {"email_id": saved["id"], "sent": False, "link": f"/mail?draft={saved['id']}"}


actions_service.register(actions_service.ActionSpec(
    "email.draft", "Mail", "new-post", "mail", _action_prepare, _action_commit, editable=["to", "subject", "body"],
))
