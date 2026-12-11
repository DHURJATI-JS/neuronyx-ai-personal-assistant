"""Mock answers for core tasks (routing classifier, memory extraction)."""

import json

CODE_HINTS = ("code", "function", "python", "javascript", "bug", "script", "sql", "compile", "program", "class ")


def route_classify(system: str, user: str) -> str:
    return "CODE" if any(hint in user.lower() for hint in CODE_HINTS) else "CHAT"


def memory_extract(system: str, user: str) -> str:
    facts = []
    if "my favourite" in user.lower() or "my favorite" in user.lower():
        facts.append({"topic": "favorite_thing", "kind": "preference", "text": user[:200]})
    return json.dumps({"facts": facts})


TASKS = {"route_classify": route_classify, "memory_extract": memory_extract}
