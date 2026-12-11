"""Mock answers for planner tasks (Markdown plans with the sections the prompts ask for)."""


def _detail(user: str, label: str) -> str:
    for line in user.split("\n"):
        if line.startswith(f"- {label}:"):
            return line.split(":", 1)[1].strip()
    return "?"


def plan_trip(system: str, user: str) -> str:
    destination = _detail(user, "Destination")
    days_text = _detail(user, "Days")
    days = int(days_text) if days_text.isdigit() else 2
    itinerary = "\n".join(f"### Day {n} - exploring {destination}\n- morning: museum walk\n- afternoon: street food tour\n- evening: night market" for n in range(1, days + 1))
    return (
        f"## Overview\nA relaxed {days}-day plan for {destination}.\n\n## Day-by-day itinerary\n{itinerary}\n\n"
        "## Budget estimate\n| Item | Estimate | Notes |\n|---|---|---|\n| Hotel | 300-500 | estimate |\n| Food | 100-200 | estimate |\n| **Total** | 400-700 | estimate |\n\n"
        "## Packing list\n- passport\n- adapter\n\n## Local tips\n- carry cash\n\n## Bookings checklist\n- [ ] hotel"
    )


def plan_business(system: str, user: str) -> str:
    problem = _detail(user, "Problem")
    return (
        f"## Problem summary\n{problem}\n\n## Root cause - 5 whys\n1. Why 1\n2. Why 2\n3. Why 3\n4. Why 4\n5. Why 5\n\n"
        "## Options\n| Option | Pros | Cons | Cost / effort |\n|---|---|---|---|\n| A | cheap | slow | low |\n\n"
        "## Recommendation\nDo A.\n\n## 30 / 60 / 90 day action plan\n- 30: start\n\n## KPIs to track\n- conversion\n\n## Risks & mitigations\n- risk: churn"
    )


def plan_code(system: str, user: str) -> str:
    return "## Summary\nA mock architecture.\n\n## File tree\n```text\napp/\n  main.py\n```\n\n## Milestones\n1. MVP"


def plan_study(system: str, user: str) -> str:
    return f"## Goals\nMaster {_detail(user, 'Subject')}.\n\n## Weekly schedule\n| Day | Topic |\n|---|---|\n| Mon | basics |"


def plan_event(system: str, user: str) -> str:
    return f"## Overview\n{_detail(user, 'Event type')} for {_detail(user, 'Guests')} guests.\n\n## Day-of schedule\n- 18:00 doors"


TASKS = {"plan_trip": plan_trip, "plan_business": plan_business, "plan_code": plan_code, "plan_study": plan_study, "plan_event": plan_event}
