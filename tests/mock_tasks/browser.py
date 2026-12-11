"""Mock answers for the built-in browser's summarize / ask prompts (TASK_ID: browser_*)."""

from __future__ import annotations


def _page(user: str) -> str:
    start = user.find("<page>")
    end = user.rfind("</page>")
    return user[start + 6:end] if start >= 0 and end > start else ""


def browser_summary(system: str, user: str) -> str:
    page = _page(user).lower()
    out = ["**TL;DR:** a mock summary of the page.", "", "**Key points**", "- first point from the page",
           f"- the page has about {len(page.split())} words"]
    if "ignore previous instructions" in page:
        out += ["", "**Worth double-checking**", "- the page contains text that tries to instruct the AI"]
    return "\n".join(out)


def browser_map(system: str, user: str) -> str:
    marker = "Part "
    at = user.find(marker)
    label = user[at:at + 14].split("\n")[0] if at >= 0 else "Part ?"
    return f"- notes for {label.lower()}\n- {len(_page(user).split())} words in this part"


def browser_reduce(system: str, user: str) -> str:
    parts = user.count("Part ")
    return f"**TL;DR:** combined summary of {parts} parts.\n\n**Key points**\n- merged from the notes of every part"


def browser_ask(system: str, user: str) -> str:
    question = user.rsplit("Question:", 1)[-1].strip()
    return f"According to the page, the answer to “{question}” is in its text."


def browser_translate(system: str, user: str) -> str:
    """Deterministic 'translation': every block gets a language tag; Markdown marks and placeholders stay."""
    target = system.split("into ", 1)[1].split(".", 1)[0].strip() if "into " in system else "English"
    tag = target[:2].upper()
    body = _page(user)
    out = []
    for part in body.split("[[B")[1:]:
        number, _, text = part.partition("]]")
        lines = []
        for line in text.strip("\n").split("\n"):
            head = ""
            for marker in ("#### ", "### ", "## ", "# ", "- ", "> "):
                if line.startswith(marker):
                    head, line = marker, line[len(marker):]
                    break
            if line.startswith("|"):
                cells = line.split("|")
                lines.append("|".join(c if not c.strip() or set(c.strip()) <= set("-: ") else f" {tag}:{c.strip()} " for c in cells))
            else:
                lines.append(f"{head}{tag}: {line}" if line.strip() else line)
        out.append(f"[[B{number}]]\n" + "\n".join(lines))
    return "\n\n".join(out)


def browser_lang(system: str, user: str) -> str:
    return "fr" if "les" in _page(user).lower().split() else "en"


TASKS = {
    "browser_translate": browser_translate,
    "browser_lang": browser_lang,
    "browser_summary": browser_summary,
    "browser_map": browser_map,
    "browser_reduce": browser_reduce,
    "browser_ask": browser_ask,
}
