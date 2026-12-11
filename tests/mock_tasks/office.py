"""Mock answers for the office suite's structured LLM tasks.

Put the word BREAK in an edit request to make the mock return an invalid op batch
(used to prove that a bad AI edit changes nothing). Mention "theme" / "background" in a request to get
design ops (generate_background only when the prompt says FLUX is available).
"""

import json


def _title(user: str) -> str:
    user = user.split("(Make exactly")[0]
    words = [w.strip(".,:;!?") for w in user.replace("\n", " ").split() if w.strip(".,:;!?")]
    skip = {"write", "a", "an", "the", "create", "make", "request:", "request", "document", "word", "about", "on", "for"}
    picked = [w for w in words if w.lower() not in skip][:5]
    return " ".join(picked).title() or "Mock Document"


def doc_generate(system: str, user: str) -> str:
    title = _title(user)
    return (
        f"# {title}\n\n## Overview\nThis document was written by the **mock** model for testing.\n\n"
        "## Key points\n- first point\n- second point\n\n| Item | Value |\n|---|---|\n| alpha | 1 |\n| beta | 2 |\n\n"
        "## Next steps\n1. review\n2. ship\n"
    )


def _request(user: str) -> str:
    marker = "Edit request:"
    return user[user.index(marker) + len(marker):].strip() if marker in user else user


def _design_ops(system: str, user: str) -> list[dict]:
    request = _request(user).lower()
    ops: list[dict] = []
    for theme in ("midnight", "forest", "sunset", "ocean", "rose", "mono", "paper", "arch-dark"):
        if theme in request and "theme" in request:
            ops.append({"op": "set_theme", "theme": theme})
            break
    if "background" in request and "picture" in request and "generate_background" in system:
        ops.append({"op": "generate_background", "prompt": "soft abstract waves in deep blue, calm"})
    if "remove the background picture" in request:
        ops.append({"op": "remove_background_image"})
    return ops


def office_design(system: str, user: str) -> str:
    request = user.lower()
    theme = "arch-dark" if "slide deck" in system else "paper"
    for name, words in (("ocean", ("ocean", "sea", "marine")), ("forest", ("forest", "nature", "garden")),
                        ("sunset", ("sunset", "warm")), ("midnight", ("space", "night", "galaxy"))):
        if any(word in request for word in words):
            theme = name
            break
    wants_picture = ("picture" in request or "background" in request) and "no image generator" not in system
    return json.dumps({"theme": theme, "background_color": "", "background_prompt": "calm abstract waves" if wants_picture else ""})


def doc_modify(system: str, user: str) -> str:
    if "BREAK" in user:
        return json.dumps({"summary": "broken on purpose", "ops": [{"op": "append", "markdown": "ok part"}, {"op": "delete", "index": 999}]})
    first_paragraph = None
    for line in user.split("\n"):
        if line.startswith("[") and "] paragraph:" in line:
            first_paragraph = int(line[1 : line.index("]")])
            break
    design = _design_ops(system, user)
    if design:
        return json.dumps({"summary": "changed the design", "ops": design})
    ops = [{"op": "append", "markdown": "## Conclusion\nAdded by the mock AI."}]
    if first_paragraph is not None:
        ops.append({"op": "replace", "index": first_paragraph, "text": "Rewritten by the **mock** AI."})
    return json.dumps({"summary": "added a conclusion and rewrote the intro", "ops": ops})


def sheet_generate(system: str, user: str) -> str:
    rows = [["Rent", 1200, 1200], ["Groceries", 400, 452.5], ["Transport", 120, 98], ["Utilities", 150, 171],
            ["Fun", 200, 260], ["Savings", 500, 500], ["Health", 80, 35], ["Misc", 60, 75]]
    return "Here you go:\n```json\n" + json.dumps({"title": "Monthly Budget", "sheets": [
        {"name": "Budget", "columns": ["Category", "Planned", "Actual"], "rows": rows}]}) + "\n```"


def sheet_modify(system: str, user: str) -> str:
    if "BREAK" in user:
        return json.dumps({"summary": "broken", "ops": [{"op": "sort", "sheet": "Nope", "by": "x"}]})
    sheet, header = "Sheet1", []
    for line in user.split("\n"):
        if line.startswith("Sheet '") and "header = " in line:
            sheet = line[len("Sheet '") : line.index("'", len("Sheet '"))]
            header = json.loads(line[line.index("header = ") + len("header = ") :])
            break
    names = [str(h) for h in header if h is not None]
    if "Planned" in names and "Actual" in names:
        op = {"op": "add_column", "sheet": sheet, "name": "Delta", "expr": "Actual - Planned"}
    else:
        op = {"op": "append_rows", "sheet": sheet, "rows": [["added by mock"] + [None] * max(0, len(names) - 1)]}
    return json.dumps({"summary": "computed the difference", "ops": [op, {"op": "sort", "sheet": sheet, "by": names[0] if names else "A"}]})


def slides_generate(system: str, user: str) -> str:
    count = 6
    marker = "(Make exactly "
    if marker in user:
        tail = user[user.index(marker) + len(marker) :].split(" ")[0]
        if tail.isdigit():
            count = int(tail)
    slides = [{"title": f"Mock slide {i + 1}", "bullets": [f"point {i + 1}.a", f"point {i + 1}.b", "  a sub point"], "notes": f"notes {i + 1}"} for i in range(count)]
    return json.dumps({"title": _title(user), "subtitle": "made by the mock model", "slides": slides})


def slides_modify(system: str, user: str) -> str:
    if "BREAK" in user:
        return json.dumps({"summary": "broken", "ops": [{"op": "set_title", "slide": 2, "text": "fine"}, {"op": "delete_slide", "slide": 99}]})
    design = _design_ops(system, user)
    if design:
        return json.dumps({"summary": "changed the design", "ops": [{"op": "set_title", "slide": 1, "text": "Redesigned deck"}, *design]})
    return json.dumps({"summary": "retitled slide 2 and added one", "ops": [
        {"op": "set_title", "slide": 2, "text": "Retitled by mock"},
        {"op": "add_slide", "after": 2, "title": "Mock inserted slide", "bullets": ["inserted a", "inserted b"], "notes": "n"},
    ]})


def sheet_insights(system: str, user: str) -> str:
    return "- **Mock briefing**: the numbers in the input were summarised.\n- Strongest finding first.\n\n**Next step:** keep collecting data."


TASKS = {
    "doc_generate": doc_generate,
    "doc_modify": doc_modify,
    "sheet_generate": sheet_generate,
    "sheet_modify": sheet_modify,
    "slides_generate": slides_generate,
    "slides_modify": slides_modify,
    "sheet_insights": sheet_insights,
    "office_design": office_design,
}
