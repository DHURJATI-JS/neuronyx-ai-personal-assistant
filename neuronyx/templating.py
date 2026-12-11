"""Jinja2 environment: asset URLs (versioned build dir), Icons8 icons, CSP nonce, CSRF token."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from starlette.requests import Request

from .config import PACKAGE_DIR, get_settings
from .services.settings_store import THEME_COOKIE, cached_theme, clean_theme

STATIC_DIR = PACKAGE_DIR / "static"
TEMPLATE_DIR = PACKAGE_DIR / "templates"
MANIFEST = STATIC_DIR / "dist" / "manifest.json"

ICON_BASE = "https://img.icons8.com"

NAV = [
    # (path, label, icon, hotkey)
    ("/", "dash", "dashboard", "1"),
    ("/chat", "chat", "chat-message", "2"),
    ("/live", "live", "microphone", "3"),
    ("/immersive", "xr", "virtual-reality", "4"),
    ("/terminal", "term", "console", "5"),
    ("/office", "office", "document", "6"),
    ("/media", "media", "musical-notes", "7"),
    ("/mail", "mail", "new-post", "8"),
    ("/files", "files", "folder-invoices", "9"),
    ("/tasks", "tasks", "todo-list", ""),
    ("/planner", "plan", "route", ""),
    ("/search", "search", "search", ""),
    ("/browser", "web", "globe", ""),
    ("/characters", "chars", "user-group-man-man", ""),
    ("/jobs", "jobs", "activity-history", ""),
    ("/settings", "sys", "settings", ""),
]


@lru_cache(maxsize=1)
def _manifest() -> dict[str, Any]:
    try:
        return json.loads(MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def reload_manifest() -> None:
    _manifest.cache_clear()


def asset(path: str) -> str:
    """URL of a built asset: /static/dist/<build>/<path>, falling back to the source file."""
    manifest = _manifest()
    build = manifest.get("build")
    if build and path in manifest.get("files", {}):
        return f"/static/dist/{build}/{path}"
    if path.endswith(".css"):
        return "/static/src/css/fallback.css"
    return f"/static/src/{path}"


def icon(name: str, size: int = 20, color: str = "c9d1d9", style: str = "ios", alt: str = "", cls: str = "") -> Markup:
    """An Icons8 icon. ``color`` is a hex string without '#' (monochrome styles only)."""
    px = 50 if size <= 25 else 100
    safe = "".join(ch for ch in name if ch.isalnum() or ch in "-_")
    shade = "".join(ch for ch in color if ch in "0123456789abcdefABCDEF")[:6]
    if style in ("fluency", "color", "3d-fluency", "emoji", "office", "plasticine", "nolan"):
        src = f"{ICON_BASE}/{style}/{px}/{safe}.png"
    else:
        src = f"{ICON_BASE}/{style}/{px}/{shade}/{safe}.png"
    css = f"nyx-icon {cls}".strip()
    return Markup(
        f'<img src="{escape(src)}" width="{size}" height="{size}" alt="{escape(alt)}" '
        f'class="{escape(css)}" loading="lazy" decoding="async" referrerpolicy="no-referrer">'
    )


def icon_url(name: str, color: str = "c9d1d9", style: str = "ios", px: int = 50) -> str:
    safe = "".join(ch for ch in name if ch.isalnum() or ch in "-_")
    shade = "".join(ch for ch in color if ch in "0123456789abcdefABCDEF")[:6]
    if style in ("fluency", "color", "3d-fluency", "emoji", "office", "plasticine", "nolan"):
        return f"{ICON_BASE}/{style}/{px}/{safe}.png"
    return f"{ICON_BASE}/{style}/{px}/{shade}/{safe}.png"


def _context(request: Request) -> dict[str, Any]:
    settings = get_settings()
    state = request.scope.get("state", {})
    session = state.get("nyx_session")
    return {
        "csp_nonce": state.get("csp_nonce", ""),
        "csrf_token": session.csrf if session else state.get("pre_csrf", ""),
        "signed_in": session is not None,
        "username": session.user if session else "",
        "app_name": settings.app_name,
        "author_name": settings.author_name,
        "author_github": settings.author_github,
        "nav": NAV,
        "current_path": request.url.path,
        "year": datetime.now(UTC).year,
        "env": settings.env,
        # this browser's copy of the theme (cookie), else the saved one: the first paint is already right
        "theme": clean_theme(request.cookies.get(THEME_COOKIE)) or cached_theme(),
    }


templates = Jinja2Templates(directory=str(TEMPLATE_DIR), context_processors=[_context])
templates.env.globals.update(asset=asset, icon=icon, icon_url=icon_url)
templates.env.policies["json.dumps_kwargs"] = {"sort_keys": False, "ensure_ascii": False}


def render(request: Request, name: str, status_code: int = 200, **context: Any):
    return templates.TemplateResponse(request, name, context, status_code=status_code)
