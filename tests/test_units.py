"""Pure unit tests: sandbox, text utils, intents, memory topics, minifier, ranges, sniffing, scanner heuristics."""

from __future__ import annotations

import io
import os
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from neuronyx.buildtools.jsmin import JSMinError, minify
from neuronyx.core.ranges import RangeNotSatisfiable, parse_range
from neuronyx.core.sandbox import Sandbox, SandboxViolation
from neuronyx.core.scanner import EICAR, heuristic_scan
from neuronyx.core.sniff import sniff
from neuronyx.core.text import (SentenceStream, extract_json_block, is_email_address, safe_filename, split_sentences,
                                strip_markdown, words)
from neuronyx.llm.classify import classify_text
from neuronyx.services.intents import detect_intents, is_cancel, parse_when, tokenize
from neuronyx.services.memory import detect_topics


# ---------------------------------------------------------------- sandbox
@pytest.fixture
def box(tmp_path):
    root = tmp_path / "workspace"
    sandbox = Sandbox(root)
    (root / "docs").mkdir()
    (root / "docs" / "a.txt").write_text("hello")
    (tmp_path / "secret.txt").write_text("top secret")
    return sandbox


@pytest.mark.parametrize("evil", [
    "../secret.txt", "..\\secret.txt", "docs/../../secret.txt", "/etc/passwd", "C:\\Windows\\win.ini", "C:/Windows/win.ini",
    "\\\\server\\share\\x", "//server/share/x", "~/x", "docs/a.txt:hidden", "file:///etc/passwd", "CON", "nul.txt",
    "docs/COM1.log", "trailingdot.", "trailingspace ", "bad\x00name", "x\nname", "a" * 500, "docs/<x>.txt", "what?.txt",
    "..", "docs/..", "%2e%2e/secret.txt" if False else "../",
])
def test_sandbox_rejects_escapes(box, evil):
    with pytest.raises(SandboxViolation):
        box.resolve(evil)


def test_sandbox_allows_normal_paths(box):
    assert box.resolve("docs/a.txt").read_text() == "hello"
    assert box.rel(box.resolve("./docs//a.txt")) == "docs/a.txt"
    box.write_bytes_atomic("new/deep/file.md", b"# hi")
    assert box.read_bytes("new/deep/file.md") == b"# hi"
    assert box.unique_rel("docs/a.txt") == "docs/a (2).txt"


def test_sandbox_refuses_symlink_escape(box, tmp_path):
    link = box.root / "escape"
    try:
        os.symlink(tmp_path, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted on this machine")
    with pytest.raises(SandboxViolation):
        box.resolve("escape/secret.txt")


def test_atomic_write_leaves_no_temp_on_failure(box, monkeypatch):
    box.write_bytes_atomic("keep.txt", b"original")

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        box.write_bytes_atomic("keep.txt", b"new content")
    monkeypatch.undo()
    assert box.read_bytes("keep.txt") == b"original"
    assert not [p for p in box.root.iterdir() if p.name.startswith(".nyx-")]


@settings(max_examples=400, deadline=None)
@given(st.text(min_size=1, max_size=80))
def test_sandbox_fuzz_never_escapes(tmp_path_factory, rel):
    root = tmp_path_factory.mktemp("fuzz")
    sandbox = Sandbox(root / "ws")
    try:
        path = sandbox.resolve(rel)
    except SandboxViolation:
        return
    resolved = os.path.realpath(path)
    assert resolved.startswith(str(sandbox.root)), (rel, resolved)


# ------------------------------------------------------------------- text
def test_words_and_sentences():
    assert words("I'm SICK, really!") == ["i'm", "sick", "really"]
    parts = split_sentences("Hello there. Dr. Smith said 3.14 is pi! Is it? Yes.")
    assert parts[0].startswith("Hello there.")
    assert any("Dr. Smith said 3.14 is pi!" in p for p in parts)
    stream = SentenceStream(min_chars=5)
    out = []
    for chunk in ["Hel", "lo wor", "ld. This is ", "streaming! And ", "the end"]:
        out += stream.feed(chunk)
    out += stream.flush()
    assert out == ["Hello world.", "This is streaming!", "And the end"]


def test_strip_markdown_and_json_extract():
    assert strip_markdown("# Title\n**bold** and [link](http://x)\n```py\ncode\n```") == "Title\nbold and link\n(code block omitted)"
    assert extract_json_block('Sure! ```json\n{"a": [1, {"b": "}"}]}\n``` done') == '{"a": [1, {"b": "}"}]}'
    assert extract_json_block("no json here") is None


@pytest.mark.parametrize("name,expected", [
    ("../../etc/passwd", "passwd"), ("CON.txt", "_CON.txt"), ("my file?.docx", "my file_.docx"),
    ("..hidden", "hidden"), ("", "file"), ("a" * 300 + ".pdf", "a" * 116 + ".pdf"), ("re\u0301sume\u0301.docx", "r\u00e9sum\u00e9.docx"),
])
def test_safe_filename(name, expected):
    assert safe_filename(name) == expected


@pytest.mark.parametrize("value,ok", [
    ("a@b.co", True), ("first.last+tag@sub.example.org", True), ("no-at.example", False), ("a@b", False),
    ("a@@b.com", False), ("a b@c.com", False), (".a@b.com", False), ("a@b..com", False), ("<a@b.com>", False),
])
def test_email_validation(value, ok):
    assert is_email_address(value) is ok


# ---------------------------------------------------------------- routing
@pytest.mark.parametrize("text,route", [
    ("write a python function that reverses a linked list", "code"),
    ("```js\nconst x = 1;\n```\nwhy is this broken?", "code"),
    ("Traceback (most recent call last):\n  File \"a.py\", line 3\nKeyError: 'x'", "code"),
    ("Write a python one-liner to reverse a string.", "code"),
    ("Write a SQL query counting rows in a table named users.", "code"),
    ("give me a bash one liner to find big files", "code"),
    ("I saw a python at the zoo today", "general"),
    ("plan a relaxing weekend in Goa", "general"),
    ("how are you feeling today?", "general"),
    ("what's a good birthday gift for my mom?", "general"),
])
def test_classifier(text, route):
    assert classify_text(text).route == route


# ---------------------------------------------------------------- intents
NOW = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("text,kind", [
    ("write an email to john@example.com about the budget meeting", "email.draft"),
    ("hey nyx, could you please draft an email to my boss saying I'm sick", "email.draft"),
    ("play some calm lofi music", "media.play"),
    ("I want to watch a funny movie", "media.play"),
    ("create a word document about renewable energy", "doc.create"),
    ("make a 5 slide presentation on solar power", "slides.create"),
    ("build a budget spreadsheet for december", "sheet.create"),
    ("remind me to call mom in 10 minutes", "reminder.add"),
    ("add buy milk to my todo list", "todo.add"),
    ("take a note that the wifi password is hunter2", "note.add"),
    ("plan a 4-day trip to Tokyo", "plan.trip"),
])
def test_detect_intents(text, kind):
    intents = detect_intents(text, now=NOW)
    assert intents and intents[0].kind == kind, intents


@pytest.mark.parametrize("text", [
    "I watched a movie yesterday", "my email inbox is a mess", "the trip was amazing", "I played football",
    "what do you think about documents?", "",
])
def test_no_false_positive_intents(text):
    assert detect_intents(text, now=NOW) == []


def test_multi_intent_and_params():
    intents = detect_intents("make a 6 slide deck about mars and then play some epic music", now=NOW)
    kinds = [i.kind for i in intents]
    assert kinds == ["slides.create", "media.play"]
    assert intents[0].params["slides"] == 6
    assert "epic" in intents[1].params["moods"]
    email = detect_intents("email sarah@corp.io that the report is late", now=NOW)[0]
    assert email.params["to"] == ["sarah@corp.io"]
    assert "report is late" in email.params["topic"]
    trip = detect_intents("plan a 5-day trip to Kyoto next month", now=NOW)[0]
    assert trip.params["destination"].startswith("Kyoto") and trip.params["days"] == 5


def test_parse_when():
    def when(text):
        return parse_when(tokenize(text), NOW)[0]

    assert when("in 10 minutes") == NOW + timedelta(minutes=10)
    assert when("in half an hour") == NOW + timedelta(minutes=30)
    assert when("in two hours") == NOW + timedelta(hours=2)
    assert when("at 5pm") == NOW.replace(hour=17, minute=0)
    assert when("at 9:30 am") == NOW.replace(hour=9, minute=30) + timedelta(days=1)
    assert when("tomorrow at 8am") == (NOW + timedelta(days=1)).replace(hour=8, minute=0)
    assert when("tomorrow") == (NOW + timedelta(days=1)).replace(hour=9, minute=0)
    assert when("sometime") is None


def test_cancel_words():
    assert is_cancel("cancel") and is_cancel("never mind") and is_cancel("no thanks, stop")
    assert not is_cancel("please cancel my gym membership by writing an email to them today")


# ----------------------------------------------------------------- memory
@pytest.mark.parametrize("text,topic", [
    ("I'm sick today, fever and headache", "sick"),
    ("I've been feeling unwell since yesterday", "sick"),
    ("we're flying to Rome on friday for vacation", "travel"),
    ("I have a job interview tomorrow at 10", "interview"),
    ("my project deadline is due tomorrow", "deadline"),
    ("I am so stressed and overwhelmed", "stressed"),
])
def test_detect_topics(text, topic):
    assert topic in [d.topic.key for d in detect_topics(text)]


@pytest.mark.parametrize("text,topic", [
    ("I'm not sick anymore", "sick"), ("my friend is sick", "sick"), ("I'm visiting my mom who is ill", "sick"),
    ("I am no longer stressed", "stressed"), ("the sick beats in this track", "sick"), ("I never travel", "travel"),
])
def test_detect_topics_negation_and_third_person(text, topic):
    assert topic not in [d.topic.key for d in detect_topics(text)]


# --------------------------------------------------------------- minifier
def test_minify_basic_and_asi_safety():
    src = """
    // comment
    const a = 1   /* block */
    const b = a
    ++counter
    function f() {
      return
        42
    }
    const s = `tpl ${a + `nested ${b}`} // not a comment`;
    let c = a - -b + +a;
    """
    out = minify(src)
    assert "comment" not in out.split("`")[0]
    assert "return\n42" in out, "newline after return must survive (ASI)"
    assert "=a\n++counter" in out
    assert "`tpl ${a + `nested ${b}`} // not a comment`" in out
    assert "a- -b+ +a" in out


def test_minify_rejects_regex_literals():
    with pytest.raises(JSMinError):
        minify("const r = /ab+c/i;")
    with pytest.raises(JSMinError):
        minify("if (x) { return /a/.test(y) }")
    assert minify("const half = total / 2 / count;").strip() == "const half=total/2/count;"


def test_project_js_has_no_regex():
    from pathlib import Path

    package = Path(__file__).resolve().parent.parent / "neuronyx"
    # the app's own JS plus scripts injected into web pages (services/*.js, e.g. the browser's helper world);
    # vendored libraries (static/vendor) and build output (static/dist) are not ours
    paths = [*(package / "static" / "src" / "js").rglob("*.js"), *(package / "services").rglob("*.js")]
    assert any(path.name == "browser_world.js" for path in paths)
    for path in paths:
        text = path.read_text(encoding="utf-8")
        minify(text)  # raises on any regex literal
        assert "RegExp" not in text, f"{path.name} constructs a RegExp"


# ----------------------------------------------------------------- ranges
@pytest.mark.parametrize("header,expected", [
    ("bytes=0-99", (0, 99)), ("bytes=100-", (100, 999)), ("bytes=-100", (900, 999)), ("bytes=990-2000", (990, 999)),
    ("", None), ("items=0-1", None), ("bytes=0-1,5-9", (0, 1)),
])
def test_parse_range(header, expected):
    assert parse_range(header, 1000) == expected


@pytest.mark.parametrize("header", ["bytes=1000-", "bytes=5-2", "bytes=-0", "bytes=abc", "bytes=-", "bytes=1-x"])
def test_parse_range_invalid(header):
    with pytest.raises(RangeNotSatisfiable):
        parse_range(header, 1000)


# ------------------------------------------------------------ sniff + scan
def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buf.getvalue()


def test_sniff_kinds():
    assert sniff(b"%PDF-1.7 ...").kind == "pdf"
    assert sniff(b"\x89PNG\r\n\x1a\n....").kind == "png"
    assert sniff(b"MZ\x90\x00").family == "executable"
    docx = _zip({"[Content_Types].xml": b"<x/>", "word/document.xml": b"<w/>"})
    assert sniff(docx).kind == "docx"
    assert sniff("plain text \u00e9".encode()).kind == "text"


def test_heuristics():
    assert any("EICAR" in f for f in heuristic_scan(EICAR, "eicar.txt", sniff(EICAR)))
    macro = _zip({"[Content_Types].xml": b"<x/>", "word/document.xml": b"<w/>", "word/vbaProject.bin": b"\x00" * 10})
    assert any("macro" in f for f in heuristic_scan(macro, "report.docx", sniff(macro)))
    exe = b"MZ" + b"\x00" * 100
    assert heuristic_scan(exe, "invoice.pdf", sniff(exe))
    pdf_js = b"%PDF-1.4\n1 0 obj << /OpenAction << /JS (app.alert(1)) /S /JavaScript >> >>"
    assert any("active content" in f for f in heuristic_scan(pdf_js, "x.pdf", sniff(pdf_js)))
    svg = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
    assert heuristic_scan(svg, "logo.svg", sniff(svg))
    slip = _zip({"../../evil.txt": b"x"})
    assert any("zip-slip" in f for f in heuristic_scan(slip, "a.zip", sniff(slip)))
    clean = b"just some notes"
    assert heuristic_scan(clean, "notes.txt", sniff(clean)) == []


# ------------------------------------------------------------- echo guard
def test_echo_guard_drops_nyx_voice_but_not_the_user():
    from neuronyx.services.echo import EchoGuard

    now = [100.0]
    guard = EchoGuard(clock=lambda: now[0])
    guard.spoken("A short break every 25 minutes can really help, especially after lunch.")
    guard.spoken("Would you like me to set a reminder?")
    # Whisper hears NYX through the speakers (slightly different wording / numbers)
    assert guard.check("a short break every 25 minutes can really help especially after lunch").echo
    assert guard.check("short break every twenty five minutes can really help").echo
    assert guard.check("would you like me to set a reminder").echo
    # genuine replies that share a few words are kept
    assert not guard.check("yes please set a reminder for 3pm").echo
    assert not guard.check("what should I eat for lunch today").echo
    assert not guard.check("tell me a joke").echo
    # one-word answers count as echo only when caught while NYX was audible and it just said them
    assert not guard.check("reminder").echo
    assert guard.check("reminder", overlap=True).echo
    assert not guard.check("yes", overlap=True).echo
    # old speech is forgotten
    now[0] += 60
    assert not guard.check("would you like me to set a reminder").echo


NYX_SAID = (
    "The northern lights are best seen between September and March, away from city lights.",
    "I can set a reminder for tomorrow morning if you like.",
)


def _guard(now=None):
    from neuronyx.services.echo import EchoGuard

    clock = now if now is not None else [0.0]
    guard = EchoGuard(clock=lambda: clock[0])
    for sentence in NYX_SAID:
        guard.spoken(sentence)
    return guard


def test_echo_guard_normalises_numbers_contractions_and_misheard_words():
    from neuronyx.services.echo import is_backchannel, similar, tokens_of

    assert tokens_of("It's 3pm, NYX's 25 minutes - don't nix it, um") == [
        "it", "is", "three", "pm", "nyx", "twenty", "five", "minute", "do", "not", "nyx", "it"]
    assert similar("northern", "nothern") and similar("tomorrow", "tomorow")
    # short words must match exactly: right / night / light mean different things
    assert not similar("right", "night") and not similar("lunch", "launch")
    guard = _guard()
    assert guard.check("the nothern lights are best seen between september and march away from city lights").echo
    # an echo that runs across a sentence boundary
    assert guard.check("and march away from city lights i can set a reminder", overlap=True).echo
    assert is_backchannel("mm-hmm") and is_backchannel("Okay.") and is_backchannel("i see") and is_backchannel("uh huh")
    assert not is_backchannel("okay stop") and not is_backchannel("yes") and not is_backchannel("no wait") and not is_backchannel("")


def test_echo_guard_keeps_the_users_words_around_an_echo():
    guard = _guard()
    verdict = guard.check("the northern lights are best seen between september and march can you also tell me about iceland?", overlap=True)
    assert verdict.echo and not verdict.drop and verdict.keep == "can you also tell me about iceland?"
    assert guard.check("Stop, stop. The northern lights are best seen between September", overlap=True).keep == "Stop, stop."
    # one stray word next to the echo is not "the user": the whole thing is dropped
    assert guard.check("gemma the northern lights are best seen between september and march", overlap=True).drop


def test_echo_guard_is_lenient_during_playback_strict_after_it():
    guard = _guard()
    quote = "set a reminder for tomorrow morning at nine please"
    assert not guard.check(quote).echo  # said after NYX went quiet: the user, repeating NYX's offer
    assert guard.check(quote, overlap=True).drop  # recorded while NYX was saying it: most likely echo
    assert not guard.check("why are the northern lights best seen between september and march").echo
    assert guard.check("the northern lights are best seen between september and march").echo  # word for word


def test_echo_guard_never_drops_ordinary_user_replies():
    guard = _guard()
    replies = [
        "yes please set it for nine", "no thanks, what is the weather like in tromso", "tell me a joke about penguins",
        "how cold does it get in march", "can you book a flight to oslo next week", "what about the city of bergen",
        "remind me to call my mother tomorrow", "play some calm music", "write an email to my boss about the lights",
        "is september better than march for the trip", "what should I pack for norway", "thanks that was really helpful",
        "lights off in the living room", "summarise that in one sentence", "best seen from where exactly",
    ]
    for text in replies:
        for overlap in (False, True):
            verdict = guard.check(text, overlap=overlap)
            assert not verdict.drop, (text, overlap, verdict)


def test_echo_guard_remembers_sentences_while_they_play():
    from neuronyx.services.echo import EchoGuard

    now = [0.0]
    guard = EchoGuard(clock=lambda: now[0])
    guard.spoken("Here is a very long story about the sea.", key=(9, 1))
    guard.spoken("The waves were tall and grey that winter.", key=(9, 2))
    now[0] = 40.0
    assert guard.touch((9, 2)) and not guard.touch((9, 99))  # sentence 2 started playing 40 s after it was sent
    now[0] = 80.0
    assert guard.check("the waves were tall and grey that winter", overlap=True).echo
    assert not guard.check("here is a very long story about the sea", overlap=True).echo  # long gone
