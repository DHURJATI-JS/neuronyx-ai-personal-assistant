"""Ad / tracker blocker and component blocker for the built-in browser (both engines).

Network rules - a safe subset of Adblock Plus syntax, parsed by hand (no regex):
  ||example.com^                 block the host and every sub-domain
  ||example.com^$third-party     only when the page belongs to another site
  ||example.com^$~third-party    only on the site itself
  @@||example.com^               exception: never block it (wins over every block rule)
Element hiding (cosmetic):
  ##.ad-banner                   on every site (generic)
  example.com##.promo            on one site (and its sub-domains)
Everything else (paths, regex rules, other options, scriptlets, #@#, #?#, #$#, procedural selectors) is skipped and
counted. The component blocker adds the user's own site##selector rules (stored server-side), applied through the
same cosmetic mechanism.

Lists: a small built-in list that works offline, plus EasyList / EasyPrivacy downloaded on demand through the
SSRF-safe fetcher (size-capped) into DATA/.browser/filters - never the repo - and refreshed weekly. The global on/off
switch, per-site "allow ads" and the website dark-mode choices live in PostgreSQL; this module keeps an in-memory
snapshot that both the Chromium engine (its proxy) and the reader-mode fetcher read. The blocker only ever REFUSES
more: it is checked before, never instead of, the address rules.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..core.jobs import JobContext, JobFatal, enqueue, handler
from ..config import get_settings
from ..core.paging import DEFAULT_PAGE, fetch_page
from ..core.paths import get_paths
from ..db import session_scope
from ..models import BrowserComponent, BrowserSite
from . import browser
from .browser_library import LibraryError, _iso, in_batches, one_snapshot
from .settings_store import get_setting, set_setting

PREFS_KEY = "browser"
LISTS_KEY = "browser.filters"
MAX_LIST_BYTES = 8 * 1024 * 1024
MAX_GENERIC = 6000  # generic element-hiding selectors injected into pages
MAX_SELECTOR = 300
REFRESH_DAYS = 7
SEARCH_ENGINES = {
    "duckduckgo": ("DuckDuckGo", "https://duckduckgo.com/?q={q}"),
    "bing": ("Bing", "https://www.bing.com/search?q={q}"),
    "google": ("Google", "https://www.google.com/search?q={q}"),
    "startpage": ("Startpage", "https://www.startpage.com/do/search?q={q}"),
    "brave": ("Brave Search", "https://search.brave.com/search?q={q}"),
}
DARK_MODES = ("off", "prefer", "force", "app")
LISTS = {
    "easylist": {"title": "EasyList", "url": "https://easylist.to/easylist/easylist.txt", "license": "GPLv3 / CC BY-SA 3.0"},
    "easyprivacy": {"title": "EasyPrivacy", "url": "https://easylist.to/easylist/easyprivacy.txt", "license": "GPLv3 / CC BY-SA 3.0"},
}
DEFAULT_PREFS: dict[str, Any] = {
    "adblock": True, "dark_mode": "app", "search_engine": "duckduckgo", "search_template": "",
    "translate_to": "en", "auto_translate": [], "lists": {},
}
UNSUPPORTED_PSEUDO = (":-abp-", ":has-text", ":xpath", ":matches-css", ":upward", ":remove", ":style(", ":min-text-length",
                      ":watch-attr", ":others", ":matches-path", ":contains", ":-ext-", ":if", ":nth-ancestor", ":matches-attr")
SECOND_LEVEL = {"co", "com", "net", "org", "gov", "ac", "edu", "or", "ne", "go", "mil", "ltd", "plc", "nic", "sch"}

BUILTIN = """! NEURONYX built-in list: well-known ad and tracker hosts (works offline)
||doubleclick.net^
||googlesyndication.com^
||googleadservices.com^
||google-analytics.com^
||googletagmanager.com^$third-party
||googletagservices.com^
||adservice.google.com^
||pagead2.googlesyndication.com^
||adnxs.com^
||adsrvr.org^
||amazon-adsystem.com^
||criteo.com^
||criteo.net^
||taboola.com^
||outbrain.com^
||scorecardresearch.com^
||quantserve.com^
||quantcount.com^
||moatads.com^
||rubiconproject.com^
||pubmatic.com^
||openx.net^
||casalemedia.com^
||advertising.com^
||adform.net^
||smartadserver.com^
||yieldmo.com^
||teads.tv^
||media.net^
||zedo.com^
||bidswitch.net^
||sharethrough.com^
||33across.com^
||adsafeprotected.com^
||serving-sys.com^
||popads.net^
||propellerads.com^
||adcolony.com^
||chartbeat.com^
||hotjar.com^
||mouseflow.com^
||fullstory.com^
||crazyegg.com^
||newrelic.com^$third-party
||nr-data.net^
||segment.io^
||mixpanel.com^$third-party
||amplitude.com^$third-party
||hs-analytics.net^
||clarity.ms^
||bat.bing.com^
||ads.linkedin.com^
||ads-twitter.com^
||analytics.twitter.com^
||ads.yahoo.com^
||adtech.yahooinc.com^
||connect.facebook.net^$third-party
||pixel.facebook.com^
||an.facebook.com^
||ads.tiktok.com^
||analytics.tiktok.com^
||adroll.com^
||demdex.net^
||omtrdc.net^
||everesttech.net^
||krxd.net^
||bluekai.com^
||exelator.com^
||rlcdn.com^
||tapad.com^
||agkn.com^
||mathtag.com^
||turn.com^
||contextweb.com^
||lijit.com^
||sovrn.com^
||gumgum.com^
||indexww.com^
||spotxchange.com^
||springserve.com^
||onetag-sys.com^
||adsymptotic.com^
||doubleverify.com^
||imrworldwide.com^
||cxense.com^
||parsely.com^$third-party
##.adsbygoogle
##.ad-banner
##.ad-slot
##.ad-container
##.advertisement
##.sponsored-ad
##[id^="div-gpt-ad"]
##[id^="google_ads_iframe"]
##.taboola
##.OUTBRAIN
"""


class BlockerError(LibraryError):
    pass


# ---------------------------------------------------------------- site helpers
def site_of(host: str) -> str:
    """Registrable-domain approximation ("news.example.co.uk" -> "example.co.uk"); IPs stay themselves."""
    host = (host or "").lower().strip().strip(".").strip("[]")
    if not host or ":" in host or host.replace(".", "").isdigit():
        return host
    labels = host.split(".")
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def suffixes(host: str) -> list[str]:
    labels = host.lower().strip(".").split(".")
    return [".".join(labels[i:]) for i in range(len(labels))]


def selector_ok(selector: str) -> bool:
    """A selector that may go into an injected style sheet: no way out of the rule, no at-rules, sane length."""
    text = selector.strip()
    if not text or len(text) > MAX_SELECTOR or any(ch in text for ch in "{}<@;\\") or "/*" in text:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return False
    lower = text.lower()
    return not any(p in lower for p in UNSUPPORTED_PSEUDO)


# --------------------------------------------------------------------- parsing
@dataclass
class Rules:
    block_any: set[str] = field(default_factory=set)
    block_third: set[str] = field(default_factory=set)
    block_first: set[str] = field(default_factory=set)
    allow_any: set[str] = field(default_factory=set)
    allow_third: set[str] = field(default_factory=set)
    allow_first: set[str] = field(default_factory=set)
    generic: list[str] = field(default_factory=list)
    site_css: dict[str, list[str]] = field(default_factory=dict)
    lines: int = 0
    used: int = 0
    skipped: int = 0

    def merge(self, other: Rules) -> None:
        for name in ("block_any", "block_third", "block_first", "allow_any", "allow_third", "allow_first"):
            getattr(self, name).update(getattr(other, name))
        seen = set(self.generic)
        self.generic.extend(s for s in other.generic if s not in seen)
        for site, selectors in other.site_css.items():
            self.site_css.setdefault(site, []).extend(selectors)
        self.lines += other.lines
        self.used += other.used
        self.skipped += other.skipped


def _network(rule: str, rules: Rules) -> bool:
    exception = rule.startswith("@@")
    body = rule[2:] if exception else rule
    if not body.startswith("||"):
        return False
    body, _, options = body[2:].partition("$")
    if not body.endswith("^"):
        return False  # a path or a partial host: not something a host-level blocker can do safely
    host = body[:-1].lower()
    if not host or any(ch in host for ch in "/*^|:?=&") or "." not in host:
        return False
    party = "any"
    for option in (o.strip().lower() for o in options.split(",") if o.strip()):
        if option == "third-party" or option == "3p":
            party = "third"
        elif option in ("~third-party", "first-party", "1p", "~3p"):
            party = "first"
        elif option == "important":
            continue
        else:
            return False  # resource types / domain= / redirect ...: not a host-level rule
    target = {("any", False): rules.block_any, ("third", False): rules.block_third, ("first", False): rules.block_first,
              ("any", True): rules.allow_any, ("third", True): rules.allow_third, ("first", True): rules.allow_first}[(party, exception)]
    target.add(host)
    return True


def _cosmetic(rule: str, rules: Rules) -> bool:
    domains, marker, selector = rule.partition("##")
    if not marker or not selector_ok(selector):
        return False
    if any(token in domains for token in ("#", "@", "$", "?")):
        return False
    selector = selector.strip()
    if not domains.strip():
        rules.generic.append(selector)
        return True
    added = False
    for domain in (d.strip().lower() for d in domains.split(",")):
        if not domain or domain.startswith("~") or "*" in domain or "/" in domain:
            continue
        rules.site_css.setdefault(domain, []).append(selector)
        added = True
    return added


def parse_filters(text: str) -> Rules:
    rules = Rules()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("!") or line.startswith("["):
            continue
        rules.lines += 1
        if "#@#" in line or "#?#" in line or "#$#" in line or "#%#" in line or "#+js" in line:
            ok = False
        elif "##" in line:
            ok = _cosmetic(line, rules)
        else:
            ok = _network(line, rules)
        if ok:
            rules.used += 1
        else:
            rules.skipped += 1
    return rules


def list_version(text: str) -> str:
    for raw in text.splitlines()[:40]:
        line = raw.strip()
        if line.lower().startswith("! version:"):
            return line.split(":", 1)[1].strip()[:40]
    return ""


# --------------------------------------------------------------------- state
@dataclass
class State:
    loaded: bool = False
    prefs: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_PREFS))
    rules: Rules = field(default_factory=Rules)
    allow_ads: frozenset[str] = frozenset()
    dark: dict[str, str] = field(default_factory=dict)
    components: dict[str, list[str]] = field(default_factory=dict)
    lists: dict[str, dict[str, Any]] = field(default_factory=dict)
    generation: int = 0
    checked_at: float = 0.0


STATE = State()
_load_lock = asyncio.Lock()


def _match(host: str, wanted: set[str]) -> str:
    for suffix in suffixes(host):
        if suffix in wanted:
            return suffix
    return ""


def decide(host: str, page_host: str | None) -> str | None:
    """Why this request would be blocked (a rule), or None. Pure in-memory: safe from any thread."""
    state = STATE
    if not state.prefs.get("adblock", True):
        return None
    host = (host or "").lower().strip(".")
    page_site = site_of(page_host) if page_host else ""
    if page_site and page_site in state.allow_ads:
        return None
    rules = state.rules
    known = bool(page_site)
    third = known and site_of(host) != page_site
    first = known and not third
    if _match(host, rules.allow_any) or (third and _match(host, rules.allow_third)) or (first and _match(host, rules.allow_first)):
        return None
    hit = _match(host, rules.block_any) or (third and _match(host, rules.block_third)) or (first and _match(host, rules.block_first))
    if not hit:
        return None
    return f"||{hit}^" + ("$third-party" if hit in rules.block_third and hit not in rules.block_any else "")


def blocks_page(url_host: str) -> str | None:
    """Strict blocking for a top-level document (reader mode / an address typed in): only rules for every party."""
    state = STATE
    if not state.prefs.get("adblock", True) or site_of(url_host) in state.allow_ads:
        return None
    rules = state.rules
    if _match(url_host, rules.allow_any) or _match(url_host, rules.allow_first):
        return None
    hit = _match(url_host, rules.block_any) or _match(url_host, rules.block_first)
    return f"||{hit}^" if hit else None


def cosmetic_for(host: str) -> tuple[list[str], list[str]]:
    """(generic selectors, selectors for this site) - the blocker's plus the user's own component rules."""
    state = STATE
    host = (host or "").lower()
    site = site_of(host)
    ads = state.prefs.get("adblock", True) and site not in state.allow_ads
    specific: list[str] = []
    if ads:
        for suffix in suffixes(host):
            specific.extend(state.rules.site_css.get(suffix, ()))
    specific.extend(state.components.get(site, ()))
    return (state.rules.generic[:MAX_GENERIC] if ads else []), specific


def dark_for(host: str) -> str:
    """The website dark mode for a host: the site's override ("light" / "dark") or the global mode."""
    override = STATE.dark.get(site_of(host), "")
    if override in ("light", "dark"):
        return override
    mode = STATE.prefs.get("dark_mode", "app")
    return mode if mode in DARK_MODES else "app"


def search_url(query: str) -> tuple[str, str]:
    from urllib.parse import quote_plus

    prefs = STATE.prefs
    engine = prefs.get("search_engine", "duckduckgo")
    if engine == "custom" and "{q}" in (prefs.get("search_template") or ""):
        return "custom", prefs["search_template"].replace("{q}", quote_plus(query))
    name, template = SEARCH_ENGINES.get(engine, SEARCH_ENGINES["duckduckgo"])
    return name, template.replace("{q}", quote_plus(query))


# ----------------------------------------------------------------- loading
def _filters_dir():
    return get_paths().root / ".browser" / "filters"  # under DATA, outside the workspace (the AI never sees it)


def _read_lists(enabled: dict[str, bool]) -> Rules:
    rules = parse_filters(BUILTIN)
    folder = _filters_dir()
    for name, on in enabled.items():
        path = folder / f"{name}.txt"
        if on and name in LISTS and path.exists():
            rules.merge(parse_filters(path.read_text(encoding="utf-8", errors="replace")))
    return rules


async def load(force: bool = False) -> State:
    """Read prefs, per-site rows and the lists into the in-memory snapshot (once; again after a change)."""
    if STATE.loaded and not force:
        return STATE
    async with _load_lock:
        if STATE.loaded and not force:
            return STATE
        prefs = {**DEFAULT_PREFS, **(await get_setting(PREFS_KEY, {}) or {})}
        lists = await get_setting(LISTS_KEY, {}) or {}
        async with session_scope() as db:
            sites = (await db.execute(select(BrowserSite))).scalars().all()
            components = (await db.execute(select(BrowserComponent.site, BrowserComponent.selector).order_by(BrowserComponent.id))).all()
        enabled = {name: bool((prefs.get("lists") or {}).get(name)) for name in LISTS}
        rules = await asyncio.to_thread(_read_lists, enabled)
        grouped: dict[str, list[str]] = {}
        for site, selector in components:
            grouped.setdefault(site, []).append(selector)
        STATE.prefs = prefs
        STATE.lists = lists
        STATE.rules = rules
        STATE.allow_ads = frozenset(s.site for s in sites if s.allow_ads)
        STATE.dark = {s.site: s.dark for s in sites if s.dark}
        STATE.components = grouped
        STATE.generation += 1
        STATE.loaded = True
    await _maybe_refresh()
    return STATE


async def _maybe_refresh() -> None:
    """Weekly refresh of the downloaded lists (at most one check an hour per process)."""
    if time.monotonic() - STATE.checked_at < 3600:
        return
    STATE.checked_at = time.monotonic()
    wanted = [n for n, on in (STATE.prefs.get("lists") or {}).items() if on and n in LISTS]
    stale = []
    for name in wanted:
        fetched = (STATE.lists.get(name) or {}).get("fetched_at")
        try:
            old = not fetched or datetime.now(UTC) - datetime.fromisoformat(fetched) > timedelta(days=REFRESH_DAYS)
        except ValueError:
            old = True
        if old:
            stale.append(name)
    if stale:
        try:
            await enqueue("browser.filters", {"lists": stale}, title="update ad-blocker lists", notify=False, max_attempts=1)
        except Exception:  # noqa: BLE001 - a refresh is never worth failing a page for
            pass


# ------------------------------------------------------------------- prefs
def prefs_json() -> dict[str, Any]:
    state = STATE
    rules = state.rules
    out_lists = [{"id": "builtin", "title": "NEURONYX built-in", "enabled": True, "license": "part of NEURONYX", "url": ""}]
    for name, meta in LISTS.items():
        info = state.lists.get(name) or {}
        out_lists.append({"id": name, "title": meta["title"], "url": meta["url"], "license": meta["license"],
                          "enabled": bool((state.prefs.get("lists") or {}).get(name)), "version": info.get("version", ""),
                          "fetched_at": info.get("fetched_at"), "rules": info.get("rules", 0), "bytes": info.get("bytes", 0),
                          "error": info.get("error", "")})
    return {**{k: state.prefs.get(k, v) for k, v in DEFAULT_PREFS.items() if k != "lists"},
            "lists": out_lists, "search_engines": [{"id": k, "title": v[0]} for k, v in SEARCH_ENGINES.items()] + [{"id": "custom", "title": "custom"}],
            "rules": {"hosts": len(rules.block_any) + len(rules.block_third) + len(rules.block_first),
                      "exceptions": len(rules.allow_any) + len(rules.allow_third) + len(rules.allow_first),
                      "generic_css": min(len(rules.generic), MAX_GENERIC), "site_css": sum(len(v) for v in rules.site_css.values())}}


_prefs_lock = asyncio.Lock()


async def update_prefs(changes: dict[str, Any]) -> dict[str, Any]:
    async with _prefs_lock:  # read-modify-write: two quick changes must not undo each other
        return await _update_prefs(changes)


async def _update_prefs(changes: dict[str, Any]) -> dict[str, Any]:
    prefs = {**DEFAULT_PREFS, **(await get_setting(PREFS_KEY, {}) or {})}  # what is stored, not a stale snapshot
    if "adblock" in changes:
        prefs["adblock"] = bool(changes["adblock"])
    if "dark_mode" in changes:
        if changes["dark_mode"] not in DARK_MODES:
            raise BlockerError("dark mode must be off, prefer, force or app")
        prefs["dark_mode"] = changes["dark_mode"]
    if "search_engine" in changes:
        if changes["search_engine"] not in (*SEARCH_ENGINES, "custom"):
            raise BlockerError("unknown search engine")
        prefs["search_engine"] = changes["search_engine"]
    if "search_template" in changes:
        template = str(changes["search_template"] or "").strip()
        if template and (not template.startswith(("https://", "http://")) or "{q}" not in template or len(template) > 500):
            raise BlockerError("a custom search address must start with https:// (or http://) and contain {q}")
        prefs["search_template"] = template
    if "translate_to" in changes:
        prefs["translate_to"] = str(changes["translate_to"] or "en").strip()[:40] or "en"
    if "auto_translate" in changes:
        prefs["auto_translate"] = sorted({str(x).strip().lower()[:12] for x in changes["auto_translate"] or [] if str(x).strip()})[:30]
    if "lists" in changes:
        prefs["lists"] = {name: bool(on) for name, on in (changes["lists"] or {}).items() if name in LISTS}
    await set_setting(PREFS_KEY, prefs)
    await load(force=True)
    return prefs_json()


async def list_components(host: str, *, limit: int = DEFAULT_PAGE, cursor: str | None = None) -> dict[str, Any]:
    """One page of the components the user hid on a site, oldest first."""
    stmt = select(BrowserComponent).where(BrowserComponent.site == site_of(host))
    async with session_scope() as db:
        page = await fetch_page(db, stmt, [BrowserComponent.id.asc()], limit=limit, cursor=cursor)
    return {"components": [{"id": r.id, "selector": r.selector, "note": r.note, "created_at": _iso(r.created_at)} for r in page.items],
            "next_cursor": page.next_cursor}


async def site_json(host: str) -> dict[str, Any]:
    """The choices for one site and the first page of its hidden components."""
    await load()
    site = site_of(host)
    return {"site": site, "allow_ads": site in STATE.allow_ads, "dark": STATE.dark.get(site, ""), "effective_dark": dark_for(host),
            **(await list_components(host))}


async def set_site(host: str, *, allow_ads: bool | None = None, dark: str | None = None) -> dict[str, Any]:
    site = site_of(host)
    if not site or len(site) > 253:
        raise BlockerError("that is not a site")
    if dark is not None and dark not in ("", "light", "dark"):
        raise BlockerError("dark must be '', light or dark")
    values: dict[str, Any] = {"site": site}
    updates: dict[str, Any] = {"updated_at": datetime.now(UTC)}
    if allow_ads is not None:
        values["allow_ads"] = updates["allow_ads"] = bool(allow_ads)
    if dark is not None:
        values["dark"] = updates["dark"] = dark
    stmt = pg_insert(BrowserSite).values(**values).on_conflict_do_update(index_elements=[BrowserSite.site], set_=updates)
    async with session_scope() as db:
        await db.execute(stmt)
    await load(force=True)
    return await site_json(host)


async def add_component(host: str, selector: str, note: str = "") -> dict[str, Any]:
    site = site_of(host)
    selector = " ".join(selector.split())
    if not site or not selector_ok(selector):
        raise BlockerError("that selector cannot be used (too long, or it contains { } < @ ; \\ or comments)")
    stmt = pg_insert(BrowserComponent).values(site=site, selector=selector, note=" ".join(note.split())[:200])
    stmt = stmt.on_conflict_do_nothing(constraint="uq_browser_component")
    async with session_scope() as db:
        await db.execute(stmt)
    await load(force=True)
    return await site_json(host)


async def remove_components(host: str, ids: list[int] | None = None) -> dict[str, Any]:
    site = site_of(host)
    stmt = delete(BrowserComponent).where(BrowserComponent.site == site)
    if ids is not None:
        stmt = stmt.where(BrowserComponent.id.in_(ids))
    async with session_scope() as db:
        await db.execute(stmt.execution_options(synchronize_session=False))
    await load(force=True)
    return await site_json(host)


async def export_settings() -> dict[str, Any]:
    """Everything, read in batches."""
    await load()
    sites: list[dict[str, Any]] = []
    components: list[dict[str, Any]] = []
    async with session_scope() as db:
        await one_snapshot(db)
        async for rows in in_batches(db, select(BrowserSite.site, BrowserSite.allow_ads, BrowserSite.dark), [BrowserSite.site.asc()]):
            sites += [{"site": site, "allow_ads": allow_ads, "dark": dark} for site, allow_ads, dark in rows]
        stmt = select(BrowserComponent.site, BrowserComponent.selector, BrowserComponent.note)
        async for rows in in_batches(db, stmt, [BrowserComponent.site.asc(), BrowserComponent.id.asc()]):
            components += [{"site": site, "selector": selector, "note": note} for site, selector, note in rows]
    return {"format": "neuronyx-browser-blocker/1", "exported_at": datetime.now(UTC).isoformat(),
            "adblock": STATE.prefs.get("adblock", True), "lists": STATE.prefs.get("lists", {}), "sites": sites, "components": components}


async def import_settings(data: dict[str, Any]) -> dict[str, int]:
    if not isinstance(data, dict) or data.get("format") != "neuronyx-browser-blocker/1":
        raise BlockerError("that is not a NEURONYX blocker export")
    sites = [s for s in data.get("sites") or [] if isinstance(s, dict)][:5000]
    components = [c for c in data.get("components") or [] if isinstance(c, dict)][:5000]
    site_rows, comp_rows = [], []
    for s in sites:
        site = site_of(str(s.get("site") or ""))
        dark = str(s.get("dark") or "")
        if site and dark in ("", "light", "dark"):
            site_rows.append({"site": site, "allow_ads": bool(s.get("allow_ads")), "dark": dark})
    for c in components:
        site = site_of(str(c.get("site") or ""))
        selector = " ".join(str(c.get("selector") or "").split())
        if site and selector_ok(selector):
            comp_rows.append({"site": site, "selector": selector, "note": " ".join(str(c.get("note") or "").split())[:200]})
    async with session_scope() as db:
        if site_rows:
            stmt = pg_insert(BrowserSite).values(site_rows)
            await db.execute(stmt.on_conflict_do_update(index_elements=[BrowserSite.site],
                                                        set_={"allow_ads": stmt.excluded.allow_ads, "dark": stmt.excluded.dark}))
        if comp_rows:
            await db.execute(pg_insert(BrowserComponent).values(comp_rows).on_conflict_do_nothing(constraint="uq_browser_component"))
    if "adblock" in data or "lists" in data:
        await update_prefs({k: data[k] for k in ("adblock", "lists") if k in data})
    await load(force=True)
    return {"sites": len(site_rows), "components": len(comp_rows)}


# --------------------------------------------------------------- list update
async def fetch_list(name: str, url: str | None = None) -> dict[str, Any]:
    """Download one list through the SSRF-safe fetcher (size-capped) into DATA/.browser/filters."""
    if name not in LISTS:
        raise BlockerError("unknown list")
    settings = get_settings()
    url = url or {"easylist": settings.browser_easylist_url, "easyprivacy": settings.browser_easyprivacy_url}.get(name) or LISTS[name]["url"]
    folder = _filters_dir()
    folder.mkdir(parents=True, exist_ok=True)
    staging = get_paths().tmp / "filters"
    staging.mkdir(parents=True, exist_ok=True)
    staged = staging / f"{name}.{int(time.time() * 1000)}.part"
    meta = dict(STATE.lists.get(name) or {})
    try:
        await browser.download_to(url, staged, max_bytes=MAX_LIST_BYTES, timeout=120)
        text = (await asyncio.to_thread(staged.read_bytes)).decode("utf-8", errors="replace")
        rules = await asyncio.to_thread(parse_filters, text)
        if rules.used == 0:
            raise BlockerError("that file has no rules this blocker can use")
        await asyncio.to_thread(staged.replace, folder / f"{name}.txt")
        meta = {"version": list_version(text), "fetched_at": datetime.now(UTC).isoformat(), "rules": rules.used,
                "skipped": rules.skipped, "bytes": len(text.encode("utf-8")), "error": "", "url": url}
    except (browser.BrowseError, BlockerError) as exc:
        meta["error"] = str(exc)[:300]
        meta["tried_at"] = datetime.now(UTC).isoformat()
    finally:
        staged.unlink(missing_ok=True)
    lists = dict(await get_setting(LISTS_KEY, {}) or {})
    lists[name] = meta
    await set_setting(LISTS_KEY, lists)
    return meta


@handler("browser.filters")
async def filters_job(ctx: JobContext) -> dict[str, Any]:
    names = [n for n in ctx.payload.get("lists") or list(LISTS) if n in LISTS]
    if not names:
        raise JobFatal("no list to update")
    out = {}
    for i, name in enumerate(names):
        await ctx.progress(5 + int(90 * i / len(names)), f"downloading {LISTS[name]['title']}")
        out[name] = await fetch_list(name, (ctx.payload.get("urls") or {}).get(name))
    await load(force=True)
    return {"lists": out, "link": "/browser"}


# ----------------------------------------------- CSS subset matcher (reader)
@dataclass
class _Compound:
    tag: str = ""
    ids: list[str] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    attrs: list[tuple[str, str, str]] = field(default_factory=list)  # (name, op, value)


def _read_ident(text: str, at: int) -> tuple[str, int]:
    start = at
    while at < len(text) and (text[at].isalnum() or text[at] in "-_" or ord(text[at]) > 127):
        at += 1
    return text[start:at], at


def _compound(text: str) -> _Compound | None:
    comp = _Compound()
    at = 0
    if text[:1] == "*":
        at = 1
    elif text[:1].isalpha():
        comp.tag, at = _read_ident(text, 0)
        comp.tag = comp.tag.lower()
    while at < len(text):
        ch = text[at]
        if ch in ".#":
            name, end = _read_ident(text, at + 1)
            if not name:
                return None
            (comp.classes if ch == "." else comp.ids).append(name)
            at = end
        elif ch == "[":
            close = text.find("]", at)
            if close < 0:
                return None
            inner = text[at + 1:close].strip()
            at = close + 1
            op = ""
            for candidate in ("^=", "$=", "*=", "~=", "|=", "="):
                if candidate in inner:
                    op = candidate
                    break
            if op:
                name, _, value = inner.partition(op)
                value = value.strip()
                if value.endswith((" i", " s")):
                    value = value[:-2].strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                comp.attrs.append((name.strip().lower(), op, value))
            else:
                comp.attrs.append((inner.lower(), "", ""))
        else:
            return None  # pseudo-classes and anything else: not for the reader
    return comp


def compile_selector(selector: str) -> list[list[tuple[str, _Compound]]] | None:
    """Selector list -> [[(combinator, compound), ...], ...] (right-most last); None when unsupported."""
    if not selector_ok(selector):
        return None
    out = []
    for part in selector.split(","):
        part = part.replace(">", " > ").strip()
        if not part or "+" in part or "~" in part.replace("~=", ""):
            return None
        chain: list[tuple[str, _Compound]] = []
        combinator = " "
        for token in part.split():
            if token == ">":
                combinator = ">"
                continue
            comp = _compound(token)
            if comp is None:
                return None
            chain.append((combinator, comp))
            combinator = " "
        if not chain:
            return None
        out.append(chain)
    return out


def _matches(el, comp: _Compound) -> bool:
    if not isinstance(el.tag, str):
        return False
    if comp.tag and el.tag.lower() != comp.tag:
        return False
    if comp.ids and el.get("id") not in comp.ids:
        return False
    if comp.classes:
        have = (el.get("class") or "").split()
        if any(c not in have for c in comp.classes):
            return False
    for name, op, value in comp.attrs:
        actual = el.get(name)
        if actual is None:
            return False
        if op == "=" and actual != value or op == "^=" and not actual.startswith(value) or op == "$=" and not actual.endswith(value):
            return False
        if op == "*=" and value not in actual or op == "~=" and value not in actual.split():
            return False
        if op == "|=" and actual != value and not actual.startswith(value + "-"):
            return False
    return True


def _chain_matches(el, chain: list[tuple[str, _Compound]]) -> bool:
    if not _matches(el, chain[-1][1]):
        return False
    node = el
    for index in range(len(chain) - 1, 0, -1):
        combinator, comp = chain[index][0], chain[index - 1][1]
        node = node.getparent()
        if combinator == ">":
            if node is None or not _matches(node, comp):
                return False
        else:
            while node is not None and not _matches(node, comp):
                node = node.getparent()
            if node is None:
                return False
    return True


def drop_matching(doc, selectors: list[str]) -> int:
    """Remove every element of an lxml tree that matches one of the selectors (indexed by the right-most part)."""
    by_id: dict[str, list] = {}
    by_class: dict[str, list] = {}
    by_tag: dict[str, list] = {}
    by_attr: dict[str, list] = {}
    for selector in selectors:
        compiled = compile_selector(selector)
        for chain in compiled or ():
            last = chain[-1][1]
            if last.ids:
                by_id.setdefault(last.ids[0], []).append(chain)
            elif last.classes:
                by_class.setdefault(last.classes[0], []).append(chain)
            elif last.attrs:
                by_attr.setdefault(last.attrs[0][0], []).append(chain)
            elif last.tag:
                by_tag.setdefault(last.tag, []).append(chain)
    if not (by_id or by_class or by_tag or by_attr):
        return 0
    doomed = []
    for el in doc.iter():
        if not isinstance(el.tag, str):
            continue
        candidates = list(by_tag.get(el.tag.lower(), ()))
        ident = el.get("id")
        if ident:
            candidates += by_id.get(ident, ())
        for cls in (el.get("class") or "").split():
            candidates += by_class.get(cls, ())
        if by_attr:
            for name in el.attrib:
                candidates += by_attr.get(name.lower(), ())
        if any(_chain_matches(el, chain) for chain in candidates):
            doomed.append(el)
    removed = 0
    for el in doomed:
        parent = el.getparent()
        if parent is None:
            continue
        tail = el.tail
        if tail and tail.strip():
            previous = el.getprevious()
            if previous is not None:
                previous.tail = (previous.tail or "") + tail
            else:
                parent.text = (parent.text or "") + tail
        parent.remove(el)
        removed += 1
    return removed


def reader_selectors(host: str) -> list[str]:
    generic, specific = cosmetic_for(host)
    return generic + specific


def cosmetic_script(generic: list[str], specific: list[str]) -> str:
    """JS (isolated world) that hides the selectors with one constructable style sheet (not subject to page CSP)."""
    payload = json.dumps({"generic": generic, "specific": specific})
    return (
        "(() => { const data = " + payload + ";"
        "const sheet = new CSSStyleSheet();"
        "const add = (list) => { for (let i = 0; i < list.length; i += 100) { const chunk = list.slice(i, i + 100);"
        "try { sheet.insertRule(chunk.join(',') + '{display:none!important}', sheet.cssRules.length); }"
        "catch (e) { for (const one of chunk) { try { sheet.insertRule(one + '{display:none!important}', sheet.cssRules.length); } catch (x) {} } } } };"
        "add(data.generic); add(data.specific);"
        "const apply = () => { const have = document.adoptedStyleSheets || []; const old = have.filter((s) => !s.__nyxCosmetic);"
        "sheet.__nyxCosmetic = true; document.adoptedStyleSheets = [...old, sheet]; };"
        "apply(); })();"
    )

