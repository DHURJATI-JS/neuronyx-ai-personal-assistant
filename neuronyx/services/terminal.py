"""nyxsh - the NEURONYX terminal ("command line talking").

Each line is parsed here (``shlex`` for structured arguments, raw text for free-form
input - no regex) and answered with *structured blocks* the browser renders safely:

    {"type": "text", "text": "...", "tone": "ok|warn|bad|arch|dim|violet|cyan|"}
    {"type": "error", "text": "..."}
    {"type": "table", "columns": [...], "rows": [[...], ...]}
    {"type": "link", "text": "...", "href": "/local/path"}
    {"type": "markdown", "text": "..."}
    {"type": "code", "text": "...", "lang": "py"}
    {"type": "kv", "items": [[key, value], ...], "logo": [lines], "title": "user@host"}
    {"type": "secret", "text": "nyx_...", "note": "..."}

plus optional side effects: a chat ``job`` to stream, self-test ``jobs`` to watch, AI ``actions``
(Accept/Decline popups), ``client`` instructions (clear, history, voice, say, navigate,
new_conversation), the new ``cwd`` and the terminal ``conversation_id``.

Anything that is not a command is sent to the AI. Commands whose name is also an everyday word
("date ideas?", "help me write...", "clear my head") fall back to the AI when they get text they
do not understand. File commands are confined to ``DATA/workspace`` through the sandbox, and the
terminal can never delete permanently: ``rm`` moves files to the Recycle Bin, emptying it is a
manual action in Files -> Recycle Bin.
"""

from __future__ import annotations

import asyncio
import random
import shlex
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

from sqlalchemy import Select, case, delete, func, or_, select, update

from ..config import get_settings
from ..core import jobs as jobs_core
from ..core import recycle as recycle_core
from ..core.paths import workspace
from ..core.sandbox import SandboxViolation
from ..core.sniff import extension
from ..core.text import first_line, truncate_chars
from ..db import session_scope
from ..models import ApiKey, Character, Job, Note, RecycleItem, Reminder, Todo, WorkspaceFile
from ..redisx import get_json, key, set_json
from ..security import apikeys
from ..state import state
from . import actions as actions_service
from . import chat as chat_service
from .intents import detect_intents, parse_when, tokenize
from .memory import hybrid_search
from .settings_store import get_setting, set_setting

MAX_CAT_BYTES = 64 * 1024
PAGE_ROWS = 50  # rows a list command prints at a time; --page N prints the following ones
PAGE_HELP = "Long lists come in pages: add --page 2 (3, 4, ...) to see the following rows."
SHELL = "nyxsh 1.0"
PRIORITY = {1: "!!!", 2: "!!", 3: "!"}
LOGO = [
    "            /\\",
    "           /  \\",
    "          /    \\",
    "         /  /\\  \\",
    "        /  /  \\  \\",
    "       /  / NX \\  \\",
    "      /  /______\\  \\",
    "     /______________\\",
]
FORTUNES = (
    "There is no place like 127.0.0.1.",
    "It works on my machine - and this machine is yours.",
    "Weeks of coding can save you hours of planning.",
    "rm -rf / is not a backup strategy. The Recycle Bin is.",
    "Talk is cheap. Show me the code. - Linus Torvalds",
    "Simplicity is prerequisite for reliability. - Edsger W. Dijkstra",
    "The best error message is the one that never shows up.",
    "First, solve the problem. Then, write the code. - John Johnson",
    "In the beginning was the command line.",
    "Arch users don't fear updates; they fear forgetting to read the news.",
)
# first words that turn the whole line into an AI task proposal (Accept/Decline popups)
TASK_WORDS = frozenset({
    "play", "watch", "listen", "email", "mail", "doc", "docx", "word", "sheet", "excel", "xlsx", "slides", "deck",
    "ppt", "powerpoint", "plan", "write", "make", "create", "draft", "compose", "build", "send", "reply",
    "schedule", "organize", "organise",
})
# task words that should just become a chat question when no task is recognised ("write a haiku")
SOFT_TASK_WORDS = frozenset({"write", "make", "create", "draft", "compose", "build", "send", "reply", "schedule", "organize",
                             "organise", "plan"})
GROUP_ORDER = ("ai", "productivity", "files", "system", "fun")
GROUP_TITLES = {
    "ai": "talk to NYX",
    "productivity": "productivity",
    "files": "files (sandboxed to ~ = DATA/workspace)",
    "system": "system",
    "fun": "arch easter eggs",
}


class UsageError(ValueError):
    """Wrong arguments for a command - shown with the command's usage line."""


class ChatFallback(Exception):
    """The line reads like a sentence, not a command: hand it to the AI."""


# ------------------------------------------------------------------ output
class Out:
    def __init__(self) -> None:
        self.blocks: list[dict[str, Any]] = []
        self.job: dict[str, Any] | None = None
        self.jobs: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self.intents: list[str] = []
        self.client: dict[str, Any] = {}
        self.cwd: str | None = None
        self.conversation_id: int | None = None

    def text(self, text: Any, tone: str = "", template: bool = False) -> "Out":
        block = {"type": "text", "text": str(text), "tone": tone}
        if template:
            block["template"] = True
        self.blocks.append(block)
        return self

    def error(self, text: Any) -> "Out":
        self.blocks.append({"type": "error", "text": str(text)})
        return self

    def table(self, columns: list[str], rows: list[list[Any]], empty: str = "(nothing to show)") -> "Out":
        if not rows:
            return self.text(empty, "dim")
        self.blocks.append({
            "type": "table",
            "columns": [str(c) for c in columns],
            "rows": [["" if cell is None else str(cell) for cell in row] for row in rows],
        })
        return self

    def link(self, text: str, href: str) -> "Out":
        self.blocks.append({"type": "link", "text": text, "href": href})
        return self

    def markdown(self, text: str) -> "Out":
        self.blocks.append({"type": "markdown", "text": text})
        return self

    def code(self, text: str, lang: str = "") -> "Out":
        self.blocks.append({"type": "code", "text": text, "lang": lang})
        return self

    def kv(self, items: list[list[str]], logo: list[str] | None = None, title: str = "") -> "Out":
        self.blocks.append({"type": "kv", "items": items, "logo": logo or [], "title": title})
        return self

    def secret(self, value: str, note: str) -> "Out":
        self.blocks.append({"type": "secret", "text": value, "note": note})
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "blocks": self.blocks,
            "job": self.job,
            "jobs": self.jobs,
            "actions": self.actions,
            "intents": self.intents,
            "client": self.client,
            "cwd": self.cwd,
            "conversation_id": self.conversation_id,
        }


# ----------------------------------------------------------------- context
def shell_split(text: str) -> list[str]:
    """POSIX-style quoting, but backslashes stay literal (Windows paths) and '#' is not a comment."""
    lexer = shlex.shlex(text, posix=True)
    lexer.whitespace_split = True
    lexer.escape = ""
    lexer.commenters = ""
    return list(lexer)


def split_first(text: str) -> tuple[str, str]:
    stripped = text.strip()
    if not stripped:
        return "", ""
    parts = stripped.split(None, 1)
    return parts[0], parts[1] if len(parts) > 1 else ""


def unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1].strip()
    return text


@dataclass(slots=True)
class Ctx:
    user: str
    line: str
    word: str
    rest: str
    cwd: str
    conversation_id: int | None
    tz: tzinfo
    _args: list[str] | None = None

    @property
    def args(self) -> list[str]:
        if self._args is None:
            try:
                self._args = shell_split(self.rest)
            except ValueError as exc:
                raise UsageError(f"parse error: {exc}") from exc
        return self._args

    def now(self) -> datetime:
        return datetime.now(self.tz)


Handler = Callable[[Ctx, Out], Awaitable[None]]


@dataclass(slots=True)
class Command:
    name: str
    usage: str
    summary: str
    group: str
    handler: Handler
    subcommands: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    noargs: bool = False  # extra words mean the line is a sentence -> ask the AI
    files: bool = False  # Tab-completes workspace paths
    details: str = ""


COMMANDS: dict[str, Command] = {}
ALIASES: dict[str, str] = {}


def command(name: str, usage: str, summary: str, group: str, *, subcommands: tuple[str, ...] = (),
            aliases: tuple[str, ...] = (), noargs: bool = False, files: bool = False, details: str = ""):
    def register(fn: Handler) -> Handler:
        COMMANDS[name] = Command(name, usage, summary, group, fn, subcommands, aliases, noargs, files, details)
        for alias in aliases:
            ALIASES[alias] = name
        return fn

    return register


def resolve(word: str) -> Command | None:
    word = word.lower()
    return COMMANDS.get(ALIASES.get(word, word))


def _tz(offset_minutes: int | None) -> tzinfo:
    if offset_minutes is None:
        return datetime.now().astimezone().tzinfo or UTC
    return timezone(timedelta(minutes=int(offset_minutes)))


def _local(moment: datetime | None, tz: tzinfo) -> str:
    if moment is None:
        return "-"
    return moment.astimezone(tz).strftime("%a %d %b %H:%M")


def _ago(moment: datetime | None) -> str:
    if moment is None:
        return "never"
    seconds = (datetime.now(UTC) - moment).total_seconds()
    future = seconds < 0
    seconds = abs(seconds)
    if seconds < 60:
        label = f"{int(seconds)}s"
    elif seconds < 3600:
        label = f"{int(seconds // 60)}m"
    elif seconds < 86400:
        label = f"{int(seconds // 3600)}h"
    else:
        label = f"{int(seconds // 86400)}d"
    return f"in {label}" if future else f"{label} ago"


def _size(num: int) -> str:
    value = float(num)
    for unit in ("B", "K", "M", "G"):
        if value < 1024 or unit == "G":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{num}B"


def _int(text: str, what: str = "id") -> int:
    text = text.strip().lstrip("#")
    if not text.isdigit():
        raise UsageError(f"expected a numeric {what}, got {text!r}" if text else f"missing {what}")
    return int(text)


# ---------------------------------------------------------- list commands
def _sub(ctx: Ctx) -> tuple[str, str]:
    """(subcommand, what follows it). Nothing, or only a page number, means "ls"."""
    sub, tail = split_first(ctx.rest)
    if not sub or sub.partition("=")[0] == "--page":
        return "ls", ctx.rest
    return sub.lower(), tail


def _take_page(words: list[str]) -> tuple[int, list[str]]:
    """Take ``--page N`` / ``--page=N`` out of a command's words: (page number, the other words)."""
    page, rest, left = 1, [], iter(words)
    for word in left:
        name, equals, value = word.partition("=")
        if name != "--page":
            rest.append(word)
            continue
        value = value if equals else next(left, "")
        if not value.isdecimal() or len(value) > 6 or int(value) < 1:
            raise UsageError("--page needs a number from 1 up, e.g. --page 2")
        page = int(value)
    return page, rest


async def _rows(stmt: Select, page: int, size: int = PAGE_ROWS) -> tuple[list[Any], bool]:
    """(rows of that page, are there more?). A typed page number needs OFFSET; one extra row answers "more?" without a COUNT."""
    async with session_scope() as db:
        rows = (await db.execute(stmt.offset((page - 1) * size).limit(size + 1))).all()
    return list(rows[:size]), len(rows) > size


def _listing(out: Out, columns: list[str], rows: list[list[Any]], empty: str, *, page: int, more: bool, again: str) -> None:
    """One page as a table and, when there is more, the command that shows it (``again`` is the command that was typed)."""
    out.table(columns, rows, empty=empty if page == 1 else f"nothing on page {page}: the list ends before it")
    if more:
        out.text(f"page {page} · there is more: {again} --page {page + 1}", "warn")


# -------------------------------------------------------------- workspace
def virtual_path(cwd: str, arg: str) -> str:
    """Resolve ``arg`` against ``cwd`` inside the workspace; ``.``/``..`` work but can never leave ``~``."""
    arg = (arg or "").replace("\\", "/")
    if arg.startswith("//"):
        raise SandboxViolation("network (UNC) paths are not allowed")
    if arg.startswith("~"):
        arg = arg[1:]
        parts: list[str] = []
    elif arg.startswith("/"):
        parts = []
    else:
        parts = [p for p in cwd.replace("\\", "/").split("/") if p and p != "."]
    for piece in arg.split("/"):
        if piece in ("", "."):
            continue
        if piece == "..":
            if not parts:
                raise SandboxViolation("cannot go above ~ (DATA/workspace)")
            parts.pop()
            continue
        parts.append(piece)
    return "/".join(parts)


def display(rel: str) -> str:
    return "~/" + rel if rel else "~"


def valid_cwd(cwd: str) -> str:
    try:
        rel = virtual_path("", cwd or "")
        path = workspace().resolve(rel, allow_root=True)
    except SandboxViolation:
        return ""
    return rel if path.is_dir() else ""


# ------------------------------------------------------------------- AI glue
async def _chat(ctx: Ctx, out: Out, text: str, *, route: str | None = None, note: str = "") -> None:
    if note:
        out.text(note, "dim")
    try:
        result = await chat_service.send(text, conversation_id=ctx.conversation_id, mode="terminal", route=route)
    except LookupError:  # the remembered terminal conversation was deleted
        result = await chat_service.send(text, conversation_id=None, mode="terminal", route=route)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    out.conversation_id = result["conversation_id"]
    out.job = {
        "id": result["job_id"],
        "kind": "chat",
        "message_id": result["assistant_message"]["id"],
        "conversation_id": result["conversation_id"],
        "route": route or "auto",
    }
    if result["actions"]:
        out.actions = result["actions"]
        out.intents = [a["kind"] for a in result["actions"]]
        for action in result["actions"]:
            out.text(f"◆ proposal: {action['title']} [{action['status']}] - review it in the popup", "arch")


async def _propose(ctx: Ctx, out: Out, text: str, intents: list) -> None:
    out.intents = [intent.kind for intent in intents]
    usable = [intent for intent in intents if intent.kind in actions_service.REGISTRY]
    for intent in intents:
        if intent.kind not in actions_service.REGISTRY:
            out.text(f"✗ {intent.summary} - that kind of task is not available on this server yet", "warn")
    if not usable:
        return
    created = await actions_service.propose(usable, text, conversation_id=None, source="terminal")
    out.actions = created
    for action in created:
        out.text(f"◆ proposal {action['id'][:7]}: {action['title']} [{action['status']}]", "arch")
    out.text("the AI prepares it in the background (even if you close this tab) - accept or decline in the popup. "
             "AI and speech accuracy is uncertain: review before accepting.", "dim")


async def natural_task(ctx: Ctx, out: Out, word: str) -> None:
    rest = ctx.rest.strip()
    text = ctx.line
    if word in ("doc", "docx", "word"):
        if not rest:
            raise UsageError("what should the document be about? e.g. doc a one-page brief on solar energy")
        text = f"create a word document about {rest}"
    elif word in ("sheet", "excel", "xlsx"):
        if not rest:
            raise UsageError("what should the spreadsheet track? e.g. sheet monthly budget")
        text = f"create a spreadsheet about {rest}"
    elif word in ("slides", "deck", "ppt", "powerpoint"):
        if not rest:
            raise UsageError("what is the presentation about? e.g. slides 6 the history of Linux")
        count, _, topic = rest.partition(" ")
        text = f"create a {count} slide presentation about {topic}" if count.isdigit() and topic else f"create a presentation about {rest}"
    elif word == "plan":
        lead, _, tail = rest.partition(" ")
        if lead.lower() in ("biz", "business", "startup", "company"):
            text = f"solve my business problem: {tail or rest}"
        elif lead.lower() in ("trip", "tour", "vacation", "holiday", "a", "an", "my"):
            text = f"plan {rest}" if lead.lower() in ("a", "an", "my") else f"plan a {rest}"
        elif rest:
            text = f"plan a trip to {rest}"
    elif word == "mail":
        text = f"email {rest}"
    intents = detect_intents(text, now=ctx.now())
    if not intents:
        if word in SOFT_TASK_WORDS:
            await _chat(ctx, out, ctx.line)
            return
        raise UsageError("I couldn't find a task in that. Try: play some calm lofi / email ana@example.com about friday / doc onboarding guide")
    await _propose(ctx, out, text, intents)


# ------------------------------------------------------------- dispatcher
async def execute(
    line: str,
    *,
    user: str,
    cwd: str = "",
    conversation_id: int | None = None,
    tz_offset: int | None = None,
) -> dict[str, Any]:
    out = Out()
    line = (line or "").strip()
    if not line:
        return out.to_dict()
    word, rest = split_first(line)
    ctx = Ctx(user=user, line=line, word=word, rest=rest, cwd=valid_cwd(cwd), conversation_id=conversation_id, tz=_tz(tz_offset))
    lowered = word.lower()
    cmd = resolve(lowered)
    try:
        if cmd is None:
            if lowered in TASK_WORDS:
                await natural_task(ctx, out, lowered)
            else:
                await _chat(ctx, out, line)
        elif cmd.noargs and rest.strip():
            raise ChatFallback()
        else:
            await cmd.handler(ctx, out)
    except ChatFallback:
        out.blocks.clear()
        await _chat(ctx, out, line, note=f"› '{word}' with those words reads like a question - asking NYX")
    except UsageError as exc:
        name = cmd.name if cmd else lowered
        out.error(f"{name}: {exc}")
        if cmd is not None:
            out.text(f"usage: {cmd.usage}", "dim")
    except SandboxViolation as exc:
        out.error(f"{lowered}: permission denied - {exc}")
        out.text("nyxsh is confined to ~ (DATA/workspace): nothing outside it can be listed, read or changed.", "dim")
    except FileNotFoundError as exc:
        out.error(f"{lowered}: {exc.args[0] if exc.args else 'no such file or directory'}")
    except recycle_core.RecycleError as exc:
        out.error(f"{lowered}: {exc}")
    return out.to_dict()


# =================================================================== AI
@command("ask", "ask <question>", "ask NYX anything (streams the answer)", "ai",
         details="Plain text that is not a command does the same. Answers are stored in a 'terminal' session and are searchable.")
async def cmd_ask(ctx: Ctx, out: Out) -> None:
    text = ctx.rest.strip()
    if not text:
        raise UsageError("what do you want to ask?")
    await _chat(ctx, out, text)


@command("code", "code <request>", "coding question, routed to Qwen3 Coder", "ai",
         details="Forces the coding route: Qwen Coder first, then Gemma, then the cloud fallbacks.")
async def cmd_code(ctx: Ctx, out: Out) -> None:
    text = ctx.rest.strip()
    if not text:
        raise UsageError("describe the code you need, e.g. code a python function that validates an IBAN")
    await _chat(ctx, out, text, route="code")


@command("do", "do <task in plain words>", "let the AI prepare a task (email, doc, music, reminder...)", "ai",
         details="Examples: do remind me to stretch in 20 minutes / do email ana@example.com about friday / "
                 "do make a 5 slide deck about mars. Every task opens an Accept/Decline popup first.")
async def cmd_do(ctx: Ctx, out: Out) -> None:
    text = ctx.rest.strip()
    if not text:
        raise UsageError("tell me what to do, e.g. do remind me to stretch in 20 minutes")
    intents = detect_intents(text, now=ctx.now())
    if not intents:
        raise ChatFallback()
    await _propose(ctx, out, text, intents)


@command("new", "new", "start a fresh terminal conversation", "ai", noargs=True)
async def cmd_new(ctx: Ctx, out: Out) -> None:
    out.client["new_conversation"] = True
    out.text("new terminal session - NYX starts this tty fresh (long-term memory is untouched).", "ok")


@command("voice", "voice [on|off]", "command-line talking: read AI answers aloud", "ai", subcommands=("on", "off"))
async def cmd_voice(ctx: Ctx, out: Out) -> None:
    arg = ctx.rest.strip().lower()
    if arg not in ("", "on", "off", "toggle"):
        raise ChatFallback()
    out.client["voice"] = {"on": True, "off": False}.get(arg, "toggle")
    if arg == "on":
        out.text("voice ON - NYX will speak every answer (Kokoro / cloned voice, browser voice as fallback)", "ok")
    elif arg == "off":
        out.text("voice OFF", "dim")
    else:
        out.text("voice toggled", "dim")


@command("say", "say <text>", "speak text with the active character's voice", "ai")
async def cmd_say(ctx: Ctx, out: Out) -> None:
    text = ctx.rest.strip()
    if not text:
        raise UsageError("what should I say?")
    out.client["say"] = text[:2000]
    out.text(f"\U0001f50a {truncate_chars(text, 200)}", "violet")


@command("search", "search <query>", "semantic search across every conversation", "ai", aliases=("grep",))
async def cmd_search(ctx: Ctx, out: Out) -> None:
    query = unquote(ctx.rest)
    if not query:
        raise UsageError("what should I look for?")
    started = time.perf_counter()
    hits, engine = await hybrid_search(query, limit=8)
    out.text(f"{len(hits)} hit(s) · engine: {engine} · {int((time.perf_counter() - started) * 1000)} ms", "dim")
    for hit in hits:
        similarity = f" · cos {hit.vector_score:.3f}" if hit.vector_score is not None else ""
        out.text(f"[{hit.mode}] {truncate_chars(hit.conversation_title, 48)} · {hit.created_at:%Y-%m-%d} · {hit.role}{similarity}", "arch")
        out.text("  " + truncate_chars(" ".join(hit.content.split()), 260))
        out.link("  open conversation →", f"/chat/{hit.conversation_id}")
    if not hits:
        out.text("nothing in your history matches that yet.", "dim")
    out.link("open in /search →", f"/search?q={quote(query)}")


async def _find_character(wanted: str) -> Any:
    """By id, by name or by an unambiguous start of the name. In SQL: it does not matter how many characters there are."""
    named = Character.name.istartswith(wanted, autoescape=True)
    rank = [(func.lower(Character.name) == func.lower(wanted), 1)]
    if wanted.isdecimal() and len(wanted) < 10:
        named = or_(named, Character.id == int(wanted))
        rank.insert(0, (Character.id == int(wanted), 0))
    best = case(*rank, else_=2)
    async with session_scope() as db:
        found = (
            await db.execute(
                select(Character.id, Character.name, best.label("rank")).where(named)
                .order_by(best, Character.is_builtin.desc(), Character.name, Character.id).limit(11)
            )
        ).all()
    if not found:
        raise UsageError(f"no character named '{wanted}' (see: chars ls)")
    if found[0].rank == 2 and len(found) > 1:
        raise UsageError(f"'{wanted}' matches {', '.join(c.name for c in found[:10])}{', …' if len(found) > 10 else ''}")
    return found[0]


@command("chars", "chars [ls [--page N]] | chars use <name|id>", "companion characters (persona + voice)", "ai",
         subcommands=("ls", "use"), details=PAGE_HELP)
async def cmd_chars(ctx: Ctx, out: Out) -> None:
    sub, tail = _sub(ctx)
    if sub in ("ls", "list"):
        page, _ = _take_page(tail.split())
        active = await get_setting("active_character_id")
        characters, more = await _rows(
            select(Character.id, Character.name, Character.voice_engine, Character.voice_file, Character.kokoro_voice,
                   func.left(Character.persona, 200).label("persona"))
            .order_by(Character.is_builtin.desc(), Character.name, Character.id),
            page,
        )
        _listing(
            out,
            ["id", "", "name", "voice", "persona"],
            [[c.id, "*" if c.id == active else "", c.name,
              "cloned" if c.voice_engine == "clone" and c.voice_file else f"kokoro:{c.kokoro_voice}",
              truncate_chars(" ".join(c.persona.split()), 60)] for c in characters],
            "no characters yet", page=page, more=more, again="chars ls",
        )
        out.text("* = active. switch with: chars use <name>", "dim")
        return
    if sub != "use":
        raise UsageError(f"unknown subcommand '{sub}'")
    wanted = unquote(tail)
    if not wanted:
        raise UsageError("which character?")
    match = await _find_character(wanted)
    await set_setting("active_character_id", match.id)
    out.text(f"{match.name} is now your active companion.", "ok")


# ============================================================ productivity
@command("todo", "todo [ls [-a|--done] [--page N]] | add [-p 1|2|3] <task> | done <id> | undo <id> | rm <id>",
         "your to-do list", "productivity", subcommands=("ls", "add", "done", "undo", "rm"), details=PAGE_HELP)
async def cmd_todo(ctx: Ctx, out: Out) -> None:
    sub_l, tail = _sub(ctx)
    if sub_l in ("ls", "list"):
        page, flags = _take_page(tail.split())
        stmt = select(Todo.id, Todo.priority, Todo.title, Todo.done, Todo.due_at, Todo.source)
        again = "todo ls"
        if "-a" in flags or "--all" in flags:
            again += " -a"
        elif "--done" in flags:
            again += " --done"
            stmt = stmt.where(Todo.done.is_(True))
        else:
            stmt = stmt.where(Todo.done.is_(False))
        todos, more = await _rows(stmt.order_by(Todo.done.asc(), Todo.priority.asc(), Todo.id.desc()), page)
        _listing(
            out,
            ["id", "pri", "task", "due", "from"],
            [[t.id, PRIORITY.get(t.priority, ""), ("✓ " if t.done else "") + t.title, _local(t.due_at, ctx.tz), t.source] for t in todos],
            "nothing to do ✓" if again == "todo ls" else "nothing here", page=page, more=more, again=again,
        )
        return
    if sub_l in ("done", "undo", "rm", "del"):
        todo_id = _int(tail)
        async with session_scope() as db:
            if sub_l in ("rm", "del"):
                found = (await db.execute(delete(Todo).where(Todo.id == todo_id).returning(Todo.title))).scalar_one_or_none()
            else:
                done = sub_l == "done"
                found = (
                    await db.execute(
                        update(Todo).where(Todo.id == todo_id).values(done=done, done_at=datetime.now(UTC) if done else None).returning(Todo.title)
                    )
                ).scalar_one_or_none()
        if found is None:
            raise UsageError(f"no to-do #{todo_id}")
        verb = {"done": "completed", "undo": "re-opened", "rm": "removed", "del": "removed"}[sub_l]
        out.text(f"{verb} #{todo_id}: {found}", "ok")
        return
    text = tail if sub_l == "add" else ctx.rest  # "todo buy milk" works too
    priority = 2
    text = text.strip()
    if text.startswith("-p"):
        _, _, after = text.partition(" ")
        level, _, text = after.strip().partition(" ")
        if level not in ("1", "2", "3"):
            raise UsageError("priority must be 1 (high), 2 (normal) or 3 (low)")
        priority = int(level)
    elif text.startswith("!!!"):
        priority, text = 1, text[3:]
    title = unquote(text)
    if not title:
        raise UsageError("what's the task?")
    async with session_scope() as db:
        todo = Todo(title=title[:300], priority=priority)
        db.add(todo)
        await db.flush()
        todo_id = todo.id
    out.text(f"added #{todo_id} [{PRIORITY[priority]}] {title[:300]}", "ok")


@command("note", "note [ls [--page N]] | add <text>  (title :: body) | show <id>", "quick markdown notes", "productivity",
         subcommands=("ls", "add", "show"), details=PAGE_HELP)
async def cmd_note(ctx: Ctx, out: Out) -> None:
    sub_l, tail = _sub(ctx)
    if sub_l in ("ls", "list"):
        page, _ = _take_page(tail.split())
        notes, more = await _rows(
            select(Note.id, Note.title, Note.updated_at, Note.pinned)
            .order_by(Note.pinned.desc(), Note.updated_at.desc(), Note.id.desc()),
            page,
        )
        _listing(out, ["id", "title", "updated", ""], [[n.id, n.title, _ago(n.updated_at), "pinned" if n.pinned else ""] for n in notes],
                 "no notes yet - try: note add buy film for the camera", page=page, more=more, again="note ls")
        return
    if sub_l in ("show", "cat"):
        note_id = _int(tail)
        async with session_scope() as db:
            note = await db.get(Note, note_id)
        if note is None:
            raise UsageError(f"no note #{note_id}")
        out.markdown(f"### {note.title}\n\n{note.body}")
        return
    text = (tail if sub_l == "add" else ctx.rest).strip()
    if text.lower().startswith("that "):
        text = text[5:]
    text = unquote(text)
    if not text:
        raise UsageError("what should the note say?")
    title, sep, body = text.partition("::")
    if sep:
        title, body = title.strip() or first_line(body, 60), body.strip()
    else:
        title, body = first_line(text, 60), text
    async with session_scope() as db:
        note = Note(title=title[:200] or "Note", body=body)
        db.add(note)
        await db.flush()
        note_id = note.id
    out.text(f"saved note #{note_id}: {title}", "ok")


@command("remind", "remind <what> <when> | remind ls [--page N] | remind rm <id>", "reminders with natural-language time",
         "productivity", subcommands=("ls", "rm"),
         details="Times: in 10 minutes / in 2 hours / at 6pm / at 18:30 / tomorrow at 9am / tonight / next week. " + PAGE_HELP)
async def cmd_remind(ctx: Ctx, out: Out) -> None:
    sub_l, tail = _sub(ctx)
    if sub_l in ("ls", "list"):
        page, _ = _take_page(tail.split())
        rows, more = await _rows(
            select(Reminder.id, Reminder.remind_at, Reminder.delivered, Reminder.text)
            .order_by(Reminder.delivered.asc(), Reminder.remind_at.asc(), Reminder.id.asc()),
            page,
        )
        _listing(out, ["id", "when", "", "reminder"],
                 [[r.id, _local(r.remind_at, ctx.tz), "sent" if r.delivered else _ago(r.remind_at), r.text] for r in rows],
                 "no reminders", page=page, more=more, again="remind ls")
        return
    if sub_l in ("rm", "del") and tail.strip().lstrip("#").isdigit():
        reminder_id = _int(tail)
        async with session_scope() as db:
            gone = (await db.execute(delete(Reminder).where(Reminder.id == reminder_id).returning(Reminder.id))).scalar_one_or_none()
        if gone is None:
            raise UsageError(f"no reminder #{reminder_id}")
        out.text(f"removed reminder #{reminder_id}", "ok")
        return
    tokens = tokenize(ctx.rest)
    moment, used = parse_when(tokens, ctx.now())
    if moment is None:
        raise UsageError("when? try: remind me to stretch in 20 minutes / remind call mom at 6pm / remind standup tomorrow at 9am")
    words = [w.raw for index, w in enumerate(tokens) if index not in used and w.norm != ","]
    while words and words[0].lower() in ("me", "to", "that", "about"):
        words.pop(0)
    body = " ".join(words).strip(" ,.") or "reminder"
    async with session_scope() as db:
        reminder = Reminder(text=body[:300], remind_at=moment.astimezone(UTC))
        db.add(reminder)
        await db.flush()
        reminder_id = reminder.id
    out.text(f"⏰ reminder #{reminder_id}: {body} — {_local(moment, ctx.tz)} ({_ago(moment.astimezone(UTC))})", "ok")


# ================================================================= files
@command("ls", "ls [-l] [--page N] [path]", "list files in your workspace", "files", aliases=("dir", "ll"), files=True, details=PAGE_HELP)
async def cmd_ls(ctx: Ctx, out: Out) -> None:
    page, args = _take_page(ctx.args)
    paths = [arg for arg in args if not arg.startswith("-")]
    rel = virtual_path(ctx.cwd, paths[0] if paths else "")
    sandbox = workspace()
    target = sandbox.resolve(rel, allow_root=True)
    if target.is_file():
        info = target.stat()
        out.table(["mode", "size", "modified", "name"], [["-rw", _size(info.st_size), _local(datetime.fromtimestamp(info.st_mtime, UTC), ctx.tz), display(rel)]])
        return
    try:
        entries = await asyncio.to_thread(sandbox.list_dir, rel)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"cannot access '{display(rel)}': no such directory") from exc
    shown = entries[(page - 1) * PAGE_ROWS:page * PAGE_ROWS]
    file_rels = [entry.rel_path for entry in shown if not entry.is_dir]
    meta: dict[str, tuple[int, str]] = {}
    if file_rels:
        async with session_scope() as db:
            rows = (
                await db.execute(
                    select(WorkspaceFile.rel_path, WorkspaceFile.current_version, WorkspaceFile.scan_status)
                    .where(WorkspaceFile.rel_path.in_(file_rels))
                )
            ).all()
        meta = {row[0]: (row[1], row[2]) for row in rows}
    table_rows = []
    for entry in shown:
        versions, scan = meta.get(entry.rel_path, (0, ""))
        table_rows.append([
            "drwx" if entry.is_dir else "-rw-",
            "-" if entry.is_dir else _size(entry.size),
            _local(entry.modified, ctx.tz),
            f"v{versions}" if versions else "",
            scan,
            entry.name + ("/" if entry.is_dir else ""),
        ])
    _listing(out, ["mode", "size", "modified", "ver", "scan", "name"], table_rows, f"{display(rel)} is empty - upload files in the Files app",
             page=page, more=len(entries) > page * PAGE_ROWS, again=f"ls {shlex.quote(paths[0])}" if paths else "ls")
    dirs = sum(1 for entry in entries if entry.is_dir)
    total = sum(entry.size for entry in entries)
    out.text(f"{display(rel)}: {dirs} dir(s), {len(entries) - dirs} file(s), {_size(total)}", "dim")


@command("cd", "cd [path]", "change directory (inside ~ only)", "files", files=True)
async def cmd_cd(ctx: Ctx, out: Out) -> None:
    paths = ctx.args
    rel = virtual_path(ctx.cwd, paths[0] if paths else "~")
    target = workspace().resolve(rel, allow_root=True)
    if not target.is_dir():
        raise FileNotFoundError(f"{display(rel)}: not a directory")
    out.cwd = rel


@command("pwd", "pwd", "print the working directory", "files", noargs=True)
async def cmd_pwd(ctx: Ctx, out: Out) -> None:
    out.text(display(ctx.cwd))
    out.text("(~ is DATA/workspace - the only folder NYX and this shell may touch)", "dim")


@command("cat", "cat <file>", "print a text file (max 64 KB)", "files", aliases=("type",), files=True)
async def cmd_cat(ctx: Ctx, out: Out) -> None:
    if not ctx.args:
        raise UsageError("which file?")
    sandbox = workspace()
    rel = virtual_path(ctx.cwd, ctx.args[0])
    path = sandbox.resolve(rel)
    if path.is_dir():
        raise UsageError(f"{display(rel)}: is a directory")
    if not path.is_file():
        if len(ctx.args) > 1:
            raise ChatFallback()  # "cat videos are the best" is a sentence
        raise FileNotFoundError(f"{display(rel)}: no such file")
    size = path.stat().st_size
    ext = extension(rel)
    if ext in ("docx", "xlsx", "pptx", "doc", "xls", "ppt"):
        out.error(f"cat: {display(rel)}: office document - open it in the Office apps")
        out.link("open Office →", "/office")
        return
    if size > MAX_CAT_BYTES:
        out.error(f"cat: {display(rel)}: {_size(size)} is too large for the terminal (limit 64 KB)")
        out.link("open in Files →", "/files")
        return
    data = await asyncio.to_thread(sandbox.read_bytes, rel, MAX_CAT_BYTES)
    if b"\x00" in data:
        out.error(f"cat: {display(rel)}: binary file")
        return
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        out.error(f"cat: {display(rel)}: not UTF-8 text")
        return
    out.code(text.replace("\r\n", "\n"), ext)


@command("rm", "rm -y [-r] <file|folder>...", "move files to the Recycle Bin (never permanent)", "files", aliases=("del",), files=True,
         details="Files are moved to the Recycle Bin and can be restored with 'restore <id>'. "
                 "Permanent deletion is only possible by hand in Files → Recycle Bin.")
async def cmd_rm(ctx: Ctx, out: Out) -> None:
    flags: set[str] = set()
    for arg in ctx.args:
        if arg.startswith("--"):
            flags.add(arg)
        elif arg.startswith("-") and len(arg) > 1:
            flags.update("-" + ch for ch in arg[1:])  # -rf -> -r, -f
    names = [arg for arg in ctx.args if not arg.startswith("-")]
    yes = bool(flags & {"-y", "--yes", "-f", "--force"})
    recursive = bool(flags & {"-r", "-R", "--recursive"})
    if flags & {"-P", "--permanent", "--shred", "-u"}:
        out.error("rm: permanent deletion is not possible from the terminal (or by the AI)")
        out.text("files always go to the Recycle Bin; empty it manually in Files → Recycle Bin.", "dim")
        return
    if not names:
        raise UsageError("which file?")
    if not yes:
        out.error("rm: refusing without -y")
        out.text("rm moves files to the Recycle Bin (nothing is erased). Re-run as: rm -y " + " ".join(names), "dim")
        return
    sandbox = workspace()
    for name in names:
        rel = virtual_path(ctx.cwd, name)
        path = sandbox.resolve(rel)
        if not path.exists():
            out.error(f"rm: {display(rel)}: no such file")
            continue
        if path.is_dir() and not recursive:
            out.error(f"rm: {display(rel)}: is a directory (use rm -r -y {name})")
            continue
        async with session_scope() as db:
            if path.is_dir():
                item = await recycle_core.trash_workspace_folder(db, rel)
            else:
                item = await recycle_core.trash_workspace_file(db, rel)
            item_id = item.id
        if ctx.cwd and (ctx.cwd == rel or ctx.cwd.startswith(rel + "/")):
            out.cwd = ""  # we just recycled the folder we were standing in
        out.text(f"moved {display(rel)} → recycle bin (#{item_id}) · undo: restore {item_id}", "ok")


@command("mkdir", "mkdir <folder>", "create a folder in your workspace", "files", files=True)
async def cmd_mkdir(ctx: Ctx, out: Out) -> None:
    if not ctx.args:
        raise UsageError("folder name?")
    for name in ctx.args:
        rel = virtual_path(ctx.cwd, name)
        await asyncio.to_thread(workspace().mkdir, rel)
        out.text(f"created {display(rel)}/", "ok")


@command("trash", "trash [ls] [--page N]", "show the Recycle Bin", "files", subcommands=("ls",), details=PAGE_HELP)
async def cmd_trash(ctx: Ctx, out: Out) -> None:
    page, words = _take_page(ctx.rest.lower().split())
    if words not in ([], ["ls"], ["list"]):
        raise ChatFallback()
    items, more = await _rows(
        select(RecycleItem.id, RecycleItem.kind, RecycleItem.original_path, RecycleItem.size, RecycleItem.deleted_at)
        .order_by(RecycleItem.deleted_at.desc(), RecycleItem.id.desc()),
        page,
    )
    _listing(out, ["id", "kind", "original path", "size", "deleted"],
             [[item.id, item.kind, item.original_path, _size(item.size), _ago(item.deleted_at)] for item in items],
             "the recycle bin is empty", page=page, more=more, again="trash ls")
    out.text("restore with: restore <id>. Permanent deletion is manual only: Files → Recycle Bin.", "dim")
    out.link("open the Recycle Bin →", "/files#recycle")


@command("restore", "restore <id>", "restore a file from the Recycle Bin", "files")
async def cmd_restore(ctx: Ctx, out: Out) -> None:
    arg = ctx.rest.strip().lstrip("#")
    if not arg.isdigit():
        raise ChatFallback() if arg else UsageError("which recycle-bin id? (see: trash ls)")
    async with session_scope() as db:
        restored = await recycle_core.restore(db, int(arg))
    out.text(f"restored #{arg} → {restored}", "ok")


@command("purge", "purge", "(refused) permanent deletion is manual-only", "files", aliases=("shred",))
async def cmd_purge(ctx: Ctx, out: Out) -> None:
    out.error(f"{ctx.word.lower()}: permanent deletion is not available here - not to the terminal and never to the AI")
    out.text("Open Files → Recycle Bin and delete items permanently by hand. That is the only way.", "dim")
    out.link("open the Recycle Bin →", "/files#recycle")


# ================================================================= system
async def _status_snapshot() -> dict[str, Any]:
    from ..routers.system import status_snapshot

    return await status_snapshot()


@command("status", "status", "providers, services and workers", "system", noargs=True, aliases=("systemctl",))
async def cmd_status(ctx: Ctx, out: Out) -> None:
    data = await _status_snapshot()
    rows = []
    for p in data["providers"]:
        if not p["configured"]:
            state_text = "not configured"
        elif p["circuit_open"]:
            state_text = "cooling down"
        else:
            state_text = "active (running)" if p["online"] else "inactive (dead)"
        rows.append([p["name"], state_text, p["model"], "local" if p["local"] else "cloud", p["context_tokens"]])
    out.table(["provider", "state", "model", "where", "ctx"], rows)
    services = data["services"]
    out.table(["service", "state"], [[name, "online" if ok else "offline / not set"] for name, ok in services.items()])
    out.text(f"routing  general: {' → '.join(data['routing']['general'])}", "arch")
    out.text(f"routing  coding : {' → '.join(data['routing']['code'])}", "arch")
    out.text(f"workers  {data['workers']['active']}/{data['workers']['count']} busy", "dim")


@command("jobs", "jobs [ls] [-a] [--page N]", "background tasks (they survive closed tabs)", "system", subcommands=("ls",),
         details="Shows the newest 15 tasks, or 60 at a time with -a. " + PAGE_HELP)
async def cmd_jobs(ctx: Ctx, out: Out) -> None:
    page, words = _take_page(ctx.rest.lower().split())
    if any(w not in ("ls", "list", "-a", "--all") for w in words):
        raise ChatFallback()
    many = "-a" in words or "--all" in words
    jobs, more = await _rows(
        select(Job.id, Job.status, Job.progress, Job.attempts, Job.kind, Job.title, Job.created_at)
        .order_by(Job.created_at.desc(), Job.id.desc()),
        page, 60 if many else 15,
    )
    _listing(
        out,
        ["pid", "state", "prog", "try", "kind", "task", "age"],
        [[j.id[:7], j.status, f"{j.progress}%", j.attempts, j.kind, truncate_chars(j.title, 46), _ago(j.created_at)] for j in jobs],
        "no background tasks yet", page=page, more=more, again="jobs -a" if many else "jobs",
    )
    pool = state().pool
    if pool is not None:
        out.text(f"{len(pool.active)}/{pool.concurrency} workers busy · kill <pid> cancels a task", "dim")


@command("kill", "kill <pid>", "cancel a queued or running background task", "system")
async def cmd_kill(ctx: Ctx, out: Out) -> None:
    prefix = ctx.rest.strip().lower()
    if len(prefix) < 4 or any(ch not in "0123456789abcdef" for ch in prefix):
        if " " in prefix or (prefix and not prefix.isalnum()):
            raise ChatFallback()
        raise UsageError("give at least 4 characters of the job pid (see: jobs)")
    async with session_scope() as db:
        matches = (await db.execute(select(Job.id, Job.status, Job.title).where(Job.id.startswith(prefix)).limit(2))).all()
    if not matches:
        raise UsageError(f"no job with pid {prefix}")
    if len(matches) > 1:
        raise UsageError(f"pid {prefix} is ambiguous - type more characters")
    job_id, status, title = matches[0]
    if status not in ("queued", "running"):
        out.text(f"{job_id[:7]} already {status}", "dim")
        return
    await jobs_core.cancel(job_id)
    out.text(f"sent SIGTERM to {job_id[:7]} ({title})", "ok")


@command("selftest", "selftest [jobs=6] [seconds=2]", "watch the parallel workers run sleeping jobs", "system",
         details="N jobs of S seconds finish in about S seconds on N workers (instead of N×S).")
async def cmd_selftest(ctx: Ctx, out: Out) -> None:
    args = ctx.args
    try:
        count = int(args[0]) if args else 6
        seconds = float(args[1]) if len(args) > 1 else 2.0
    except ValueError as exc:
        raise UsageError("numbers please, e.g. selftest 8 1.5") from exc
    if not (1 <= count <= 16) or not (0.1 <= seconds <= 10):
        raise UsageError("1-16 jobs of 0.1-10 seconds")
    jobs = []
    for index in range(count):
        job_id = await jobs_core.enqueue(
            "system.sleep", {"seconds": seconds, "tag": index}, title=f"self-test #{index + 1} ({seconds:g}s)", notify=False
        )
        jobs.append({"id": job_id, "title": f"self-test #{index + 1}", "seconds": seconds})
    out.jobs = jobs
    workers = state().pool.concurrency if state().pool else get_settings().workers
    out.text(f"spawned {count} job(s) × {seconds:g}s on {workers} parallel workers:", "arch")


@command("apikey", "apikey [ls [--page N]] | new <name> | revoke <id>", "API keys for the OpenAI-compatible /v1 endpoint", "system",
         subcommands=("ls", "new", "revoke"), aliases=("apikeys",), details=PAGE_HELP)
async def cmd_apikey(ctx: Ctx, out: Out) -> None:
    sub_l, tail = _sub(ctx)
    if sub_l in ("ls", "list"):
        page, _ = _take_page(tail.split())
        keys, more = await _rows(
            select(ApiKey.id, ApiKey.name, ApiKey.prefix, ApiKey.request_count, ApiKey.last_used_at, ApiKey.revoked_at)
            .order_by(ApiKey.created_at.desc(), ApiKey.id.desc()),
            page,
        )
        _listing(out, ["id", "name", "key", "requests", "last used", "status"],
                 [[k.id[:8], k.name, k.prefix + "…", k.request_count, _ago(k.last_used_at),
                   "revoked" if k.revoked_at else "active"] for k in keys],
                 "no API keys yet - create one: apikey new my-laptop", page=page, more=more, again="apikey ls")
        return
    if sub_l in ("new", "create"):
        name = unquote(tail)
        if not name:
            raise UsageError("give the key a name, e.g. apikey new my-laptop")
        async with session_scope() as db:
            record, raw = await apikeys.create_key(db, name)
            key_id = record.id
        out.secret(raw, "copy it now - this is the only time the full key is shown")
        out.text(f"key id {key_id[:8]} · base_url {{origin}}/v1 · models: neuronyx-agent, neuronyx-auto, gemma, qwen-coder", "dim", template=True)
        return
    if sub_l in ("revoke", "rm", "del"):
        prefix = tail.strip().lower()
        if len(prefix) < 4:
            raise UsageError("give at least 4 characters of the key id (see: apikey ls)")
        async with session_scope() as db:
            matches = (await db.execute(select(ApiKey.id, ApiKey.name).where(ApiKey.id.startswith(prefix)).limit(2))).all()
            if not matches:
                raise UsageError(f"no key with id {prefix}")
            if len(matches) > 1:
                raise UsageError(f"id {prefix} is ambiguous")
            if not await apikeys.revoke_key(db, matches[0][0]):
                raise UsageError("that key is already revoked")
        out.text(f"revoked {matches[0][0][:8]} ({matches[0][1]})", "ok")
        return
    raise UsageError(f"unknown subcommand '{sub_l}'")


@command("neofetch", "neofetch", "system info with style", "system", noargs=True, aliases=("fastfetch",))
async def cmd_neofetch(ctx: Ctx, out: Out) -> None:
    from ..routers.system import neofetch as neofetch_info

    data = await neofetch_info(session=SimpleNamespace(user=ctx.user))
    items = [
        ["OS", data["os"]], ["Kernel", data["kernel"]], ["Uptime", data["uptime"]], ["Shell", SHELL],
        ["Python", data["python"]], ["LLM", data["primary_model"]], ["Coder", data["coder_model"]],
        ["Embeddings", data["embeddings"]], ["Memory", f"{data['messages']} msgs ({data['embedded']} embedded)"],
        ["Sessions", str(data["conversations"])], ["Characters", str(data["characters"])], ["Media", str(data["media"])],
        ["Workspace", f"{data['files']} files"], ["Todo", f"{data['open_todos']} open"], ["API keys", str(data["api_keys"])],
    ]
    out.kv(items, logo=LOGO, title=f"{ctx.user}@neuronyx")


@command("whoami", "whoami", "who you are logged in as", "system", noargs=True)
async def cmd_whoami(ctx: Ctx, out: Out) -> None:
    out.text(ctx.user)
    out.text("uid=1000(%s) gid=1000(nyx) groups=1000(nyx),998(wheel),995(audio),986(video) — single-user system" % ctx.user, "dim")


@command("date", "date", "current date and time", "system", noargs=True)
async def cmd_date(ctx: Ctx, out: Out) -> None:
    out.text(ctx.now().strftime("%a %b %d %H:%M:%S %Z %Y").replace("  ", " "))


@command("uptime", "uptime", "how long NEURONYX has been running", "system", noargs=True)
async def cmd_uptime(ctx: Ctx, out: Out) -> None:
    seconds = int(time.time() - state().started_at)
    pool = state().pool
    busy = f"{len(pool.active)}/{pool.concurrency}" if pool else "0/0"
    out.text(f" {ctx.now():%H:%M:%S} up {seconds // 3600}:{seconds % 3600 // 60:02d}, 1 user, workers busy: {busy}")


@command("echo", "echo <text>", "print text", "system")
async def cmd_echo(ctx: Ctx, out: Out) -> None:
    out.text(ctx.rest)


@command("history", "history", "show your command history", "system", noargs=True)
async def cmd_history(ctx: Ctx, out: Out) -> None:
    out.client["history"] = True


@command("clear", "clear", "clear the screen (Ctrl+L)", "system", noargs=True, aliases=("cls", "reset"))
async def cmd_clear(ctx: Ctx, out: Out) -> None:
    out.client["clear"] = True


@command("exit", "exit", "leave the terminal", "system", noargs=True, aliases=("logout", "quit"))
async def cmd_exit(ctx: Ctx, out: Out) -> None:
    out.text("logout", "dim")
    out.client["navigate"] = "/"


@command("help", "help [command]", "list commands or explain one", "system", aliases=("?", "man"))
async def cmd_help(ctx: Ctx, out: Out) -> None:
    topic = ctx.rest.strip()
    if topic:
        target = resolve(topic.split()[0])
        if target is None:
            raise ChatFallback()  # "help me write a cover letter"
        out.text(f"{target.name} — {target.summary}", "arch")
        out.text(f"usage: {target.usage}")
        if target.subcommands:
            out.text("subcommands: " + ", ".join(target.subcommands), "dim")
        if target.aliases:
            out.text("aliases: " + ", ".join(target.aliases), "dim")
        if target.details:
            out.text(target.details, "dim")
        return
    out.text(f"{SHELL} — NEURONYX terminal. Anything that is not a command is sent to NYX.", "arch")
    for group in GROUP_ORDER:
        rows = [[c.usage, c.summary] for c in COMMANDS.values() if c.group == group]
        if group == "ai":
            rows.append(["play | watch | email | doc | sheet | slides | plan …", "natural-language tasks → Accept/Decline popups"])
        if rows:
            out.text(f":: {GROUP_TITLES[group]}", "violet")
            out.table(["command", "what it does"], rows)
    out.text("keys: Tab completes · ↑/↓ history · Ctrl+C stops an answer · Ctrl+L clears · mic button dictates", "dim")
    out.text("long lists (ls, trash, jobs, todo ls, note ls, remind ls, apikey ls, chars ls) come in pages: add --page 2", "dim")


# =================================================================== fun
@command("pacman", "pacman -Syu", "sync & upgrade (really checks every backend)", "fun")
async def cmd_pacman(ctx: Ctx, out: Out) -> None:
    args = ctx.args
    if not args or args[0] not in ("-Syu", "-Syyu", "-Sy", "-Su", "-Q", "-Qq"):
        out.error("error: you cannot perform this operation unless you are root.")
        return
    data = await _status_snapshot()
    if args[0].startswith("-Q"):
        rows = [[f"neuronyx-{p['name']}", p["model"]] for p in data["providers"] if p["configured"]]
        rows += [[f"neuronyx-{name}", "online" if ok else "offline"] for name, ok in data["services"].items()]
        out.table(["package", "version"], rows)
        return
    out.text(":: Synchronizing package databases...", "arch")
    for p in data["providers"]:
        if not p["configured"]:
            continue
        ok = p["online"] and not p["circuit_open"]
        out.text(f" {p['name']:<10} {'[online] ' if ok else '[offline]'} {p['model']}", "ok" if ok else "bad")
    for name, ok in data["services"].items():
        out.text(f" {name:<10} {'[online] ' if ok else '[offline]'}", "ok" if ok else "dim")
    out.text(":: Starting full system upgrade...", "arch")
    local_down = [p["name"] for p in data["providers"] if p["local"] and p["configured"] and not p["online"]]
    if local_down:
        out.text(f" warning: {', '.join(local_down)} unreachable - requests fall back along the chain", "warn")
    else:
        out.text(" there is nothing to do", "ok")


@command("sudo", "sudo <command>", "nope", "fun", aliases=("su", "doas"))
async def cmd_sudo(ctx: Ctx, out: Out) -> None:
    out.error("nyx is not in the sudoers file. This incident will be reported.")


@command("uname", "uname [-a]", "kernel name", "fun")
async def cmd_uname(ctx: Ctx, out: Out) -> None:
    from ..routers.system import VERSION

    if "-a" in ctx.args:
        out.text(f"NEURONYX neuronyx nyx-{VERSION}-arch #1 SMP PREEMPT_DYNAMIC x86_64 GNU/Linux")
    else:
        out.text("NEURONYX")


@command("fortune", "fortune", "a random fortune", "fun", noargs=True)
async def cmd_fortune(ctx: Ctx, out: Out) -> None:
    out.text(random.choice(FORTUNES), "violet")


# ============================================================ completion
def _token(line: str) -> str:
    if not line or line.endswith((" ", "\t")):
        return ""
    return line.split()[-1]


async def _file_candidates(cwd: str, token: str) -> list[str]:
    tok = token.replace("\\", "/")
    folder, sep, base = tok.rpartition("/")
    prefix = folder + sep
    try:
        rel = virtual_path(cwd, folder if sep else "")
        entries = await asyncio.to_thread(workspace().list_dir, rel)
    except (SandboxViolation, FileNotFoundError, NotADirectoryError, OSError):
        return []
    lowered = base.lower()
    return [prefix + entry.name + ("/" if entry.is_dir else "") for entry in entries if entry.name.lower().startswith(lowered)][:80]


async def complete(line: str, cwd: str = "") -> dict[str, Any]:
    stripped = line.lstrip()
    token = _token(line)
    cwd = valid_cwd(cwd)
    if not stripped or (" " not in stripped and "\t" not in stripped):
        prefix = stripped.lower()
        pool = sorted(set(COMMANDS) | TASK_WORDS)
        return {"token": stripped, "candidates": [name for name in pool if name.startswith(prefix)][:80]}
    word = stripped.split()[0].lower()
    cmd = resolve(word)
    typed = stripped.split()
    arg_index = len(typed) - (0 if line.endswith(" ") else 1)  # index of the word being completed
    if cmd is None:
        return {"token": token, "candidates": []}
    if cmd.name == "help" and arg_index == 1:
        return {"token": token, "candidates": sorted(name for name in COMMANDS if name.startswith(token.lower()))}
    if cmd.subcommands and arg_index == 1:
        subs = [sub for sub in cmd.subcommands if sub.startswith(token.lower())]
        if subs:
            return {"token": token, "candidates": subs}
    if cmd.name == "chars" and arg_index == 2 and typed[1].lower() == "use":
        named = Character.name.istartswith(token, autoescape=True)
        async with session_scope() as db:
            names = (await db.execute(select(Character.name).where(named).order_by(Character.name, Character.id).limit(80))).scalars().all()
        return {"token": token, "candidates": list(names)}
    if cmd.files and not token.startswith("-"):
        return {"token": token, "candidates": await _file_candidates(cwd, token)}
    return {"token": token, "candidates": []}


def command_catalog() -> list[dict[str, Any]]:
    """Used by the page to render the cheat-sheet."""
    return [
        {"name": c.name, "usage": c.usage, "summary": c.summary, "group": c.group, "aliases": list(c.aliases)}
        for c in COMMANDS.values()
    ]
