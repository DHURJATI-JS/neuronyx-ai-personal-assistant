"""Mock answers for e-mail writing tasks."""

import json


def _instructions(user: str) -> str:
    for marker in ("Instructions:", "How I want to reply:"):
        if marker in user:
            return user.split(marker, 1)[1].strip()
    return user.strip()


def mail_draft(system: str, user: str) -> str:
    topic = _instructions(user)[:120]
    return json.dumps({"subject": f"About: {topic[:60]}", "body": f"Hi,\n\nThis is a mock draft about {topic}.\n\nBest regards,\nNYX test"})


def mail_rewrite(system: str, user: str) -> str:
    tone = "formal"
    if user.startswith("Tone:"):
        tone = user.split("\n", 1)[0].split(":", 1)[1].strip()
    body = user.split("\n\n", 1)[1] if "\n\n" in user else user
    return json.dumps({"subject": f"[{tone}] rewritten", "body": f"({tone}) {body.strip()}"})


def mail_reply(system: str, user: str) -> str:
    wish = _instructions(user)[:100]
    return json.dumps({"subject": "Re: mock", "body": f"Thanks for your e-mail. {wish}\n\nBest,\nNYX test"})


def mail_smart_replies(system: str, user: str) -> str:
    return json.dumps({"replies": ["Sounds great, count me in!", "Could you share a bit more detail first?", "Sorry, I can't make it this week."]})


TASKS = {
    "mail_draft": mail_draft,
    "mail_rewrite": mail_rewrite,
    "mail_reply": mail_reply,
    "mail_smart_replies": mail_smart_replies,
}
