// Built-in browser (reader mode): tabs (private ones keep no history), bookmarks + bookmarks bar, history,
// downloads into the malware-scanned workspace, a reading list (offline copies, reading progress, auto-read),
// reader display settings (text size, font, line height / width, reader-only themes), address-bar suggestions,
// "summarize / ask about this page". Pages open LIVE in a real engine (headless Chromium on the server, streamed
// here; see browser-live.js) with reader mode one click away - or reader mode only when Chromium is not available.
// Tools: ad / tracker blocker, website dark mode, element picker, screenshots, translation, read aloud,
// picture in picture (pip.js) and the password manager (vault.js).
// Pages are fetched by the server (SSRF-safe, no scripts, no cookies) and shown as clean Markdown. Every tab has
// its own history, scroll position and AI results (a summary streaming in a background tab keeps streaming).
// Open tabs persist in localStorage (addresses, history, titles - never page content; private tabs never).
// No innerHTML, no regex.
import { JobStream, api, clear, confirmDialog, copyText, errorToast, fmtBytes, fmtRelative, h, modal, onLeave, promptDialog, storage, toast } from "../core.js";
import { renderInto } from "../md.js";
import { contextMenu, openMenu } from "../contextmenu.js";
import { register, withHint } from "../shortcuts.js";
import { effectiveTheme, onThemeChange } from "../theme.js";
import { cursorParam, pager } from "../pager.js";
import { pip } from "../pip.js";
import { LiveLink, LiveView } from "./browser-live.js";
import { ReadAloud } from "./browser-speech.js";
import { createDark, createKey, createPicker, createSettings, createShield, createShots, createTranslate } from "./browser-tools.js";

const TABS_KEY = "browser:tabs";
const CLOSED_KEY = "browser:closed";
const RECENT_KEY = "browser:recent";
const MAX_TABS = 12;
const MAX_CLOSED = 10;
const MAX_RECENT = 30;
const MAX_HISTORY = 50;
const BAR_MARKS = 14; // bookmarks shown in the bar (the folders come after them)
const MENU_MARKS = 100; // bookmarks in a folder's menu; the rest is one click away in about:bookmarks
const MAX_STREAMS = 3; // downloads followed live: a browser opens only 6 connections to a server and the page needs some
const HOME = "about:home";
const INTERNAL = { "about:history": "history", "about:bookmarks": "bookmarks", "about:downloads": "downloads", "about:reading-list": "reading" };
const INTERNAL_TITLES = { history: "History", bookmarks: "Bookmarks", downloads: "Downloads", reading: "Reading list" };
const SAVED = "about:saved/"; // a reading-list item's offline copy
const READABLE = ["page", "text", "saved"];
const READER_KEY = "browser:reader";
const READER_DEFAULT = { size: 15, font: "mono", leading: "normal", width: "medium", theme: "app" };
const READER_SIZE = [13, 26];
const READER_FONTS = [["sans", "sans"], ["serif", "serif"], ["mono", "mono"]];
const READER_LEADING = [["compact", "compact"], ["normal", "normal"], ["relaxed", "relaxed"]];
const READER_WIDTHS = [["narrow", "narrow"], ["medium", "medium"], ["wide", "wide"]];
const READER_THEMES = [["app", "match the app"], ["light", "light"], ["sepia", "sepia"], ["dark", "dark"], ["black", "black (OLED)"]];
const OFFICE_EXT = ["docx", "xlsx", "pptx", "csv"];

const isWeb = (href) => href.startsWith("http://") || href.startsWith("https://");
const hostOf = (url) => {
  try {
    return new URL(url).hostname.replace("www.", "");
  } catch {
    return "";
  }
};
const dayKey = (iso) => {
  const d = new Date(iso);
  return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
};
function dayLabel(iso) {
  const d = new Date(iso);
  const today = new Date();
  const yesterday = new Date(Date.now() - 86400000);
  if (dayKey(iso) === dayKey(today.toISOString())) return "Today";
  if (dayKey(iso) === dayKey(yesterday.toISOString())) return "Yesterday";
  return d.toLocaleDateString(undefined, { weekday: "long", month: "short", day: "numeric", year: "numeric" });
}
const timeOf = (iso) => new Date(iso).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
const whenOf = (iso) => new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
function savedIdOf(target) {
  if (!target.startsWith(SAVED)) return 0;
  const id = Number(target.slice(SAVED.length));
  return Number.isInteger(id) && id > 0 ? id : -1;
}

// rows under headings (days, folders), filled page by page: a group that goes on in the next page keeps its heading
function groupedRows(list) {
  let key = null;
  let rows = null;
  return {
    clear() {
      clear(list);
      key = null;
    },
    add(group, label, row) {
      if (group !== key || !list.contains(rows)) {
        key = group;
        rows = h("ul", { class: "nyx-web-rows" });
        list.append(h("section", {}, h("h2", { class: "nyx-section-title" }, label), rows));
      }
      rows.append(row);
    },
  };
}

export async function init(main, data) {
  const $ = (sel) => main.querySelector(sel);
  const els = {
    strip: $("#web-tabs"), form: $("#web-form"), address: $("#web-address"), lock: $("#web-lock"), star: $("#web-star"),
    suggest: $("#web-suggest"), dl: $("#web-dl"), dlCount: $("#web-dl-count"), bar: $("#web-bar"),
    back: $("#web-back"), forward: $("#web-forward"), reload: $("#web-reload"), home: $("#web-home"),
    view: $("#web-view"), scroll: $("#web-scroll"), summarize: $("#web-summarize"), progress: $("#web-progress"),
    summary: $("#web-summary"), askForm: $("#web-ask-form"), question: $("#web-question"), ask: $("#web-ask"),
    answer: $("#web-answer"), aiNote: $("#web-ai-note"), note: $("#web-note"), chat: $("#web-chat"),
    original: $("#web-original"), copy: $("#web-copy"), later: $("#web-later"), laterLabel: $("#web-later-label"),
    rl: $("#web-rl"), rlCount: $("#web-rl-count"), aa: $("#web-aa"), live: $("#web-live"), cell: $("#web-cell"), mode: $("#web-mode"),
    shield: $("#web-shield"), shieldCount: $("#web-shield-count"), dark: $("#web-dark"), pick: $("#web-pick"), shot: $("#web-shot"),
    translate: $("#web-translate"), speak: $("#web-speak"), key: $("#web-key"), trbar: $("#web-trbar"), summarySpeak: $("#web-summary-speak"),
    settings: $("#web-settings"),
  };
  let nextId = 1;
  let activeId = null;
  let dragId = null;
  let disposed = false;
  const tabs = [];
  const closed = (storage.get(CLOSED_KEY, []) || []).filter((t) => t && Array.isArray(t.history)).slice(-MAX_CLOSED);
  const views = {}; // the internal pages (history, bookmarks, ...): built once, shown again as they were left
  const marks = { bar: [], folders: [], total: 0, rows: new Map(), open: "" }; // rows: the loaded pages of about:bookmarks
  const downloads = { running: new Map(), more: false, rows: new Map(), streams: new Map(), timer: null, seq: 0 }; // rows: the same
  const suggest = { items: [], index: -1, timer: null, seq: 0 };
  const reading = { counts: { unread: 0, read: 0, total: 0 }, view: "unread", sort: "newest", query: "", items: [], selected: new Set(), list: null, bulk: null, meta: null, focus: 0, hadFocus: false };
  const progress = { tab: null, timer: null, since: 0 }; // pending reading-position save of a saved copy
  const aa = { pop: null, preview: null, controls: null };
  let reader = loadReader();
  const engine = { available: false, checked: false, reason: "" }; // the live (Chromium) engine on the server
  let link = null; // the /ws/browser socket, opened on first use
  let view = null; // the live canvas
  let keyTimer = null;

  // ----------------------------------------------------------------- model
  function makeTab(history = [], index = -1, title = "", { priv = false, mode = "", engine: engineId = null } = {}) {
    const list = history.filter((entry) => typeof entry === "string" && entry).slice(-MAX_HISTORY);
    return {
      id: nextId++, title: title || (priv ? "private tab" : "new tab"), status: "idle", history: list, private: priv,
      index: Math.max(-1, Math.min(Number.isInteger(index) ? index : list.length - 1, list.length - 1)),
      scroll: 0, page: null, error: "", seq: 0, ai: new Map(), opener: null,
      mode: mode === "reader" ? "reader" : "live", engine: typeof engineId === "string" && engineId ? engineId : null, live: null,
    };
  }
  const active = () => tabs.find((t) => t.id === activeId) || null;
  const current = (tab) => (tab && tab.index >= 0 ? tab.history[tab.index] : "");
  const liveUrl = (tab) => (tab && tab.mode === "live" && tab.engine && tab.live && isWeb(tab.live.url || "") ? tab.live.url : "");
  const pageUrl = (tab) => liveUrl(tab) || (tab && tab.mode !== "live" && tab.page && READABLE.includes(tab.page.kind) ? tab.page.url : "");
  const isSaved = (tab) => !!(tab && tab.page && tab.page.kind === "saved");
  const anyUrl = (tab) => liveUrl(tab) || (tab && tab.page && tab.page.url ? tab.page.url : "");
  function aiFor(tab, url) {
    if (!tab.ai.has(url)) tab.ai.set(url, { summary: null, answer: null });
    return tab.ai.get(url);
  }

  function save() {
    const kept = tabs.filter((t) => !t.private); // private tabs are never written anywhere
    const activeTab = active();
    storage.set(TABS_KEY, {
      active: Math.max(0, kept.indexOf(activeTab && !activeTab.private ? activeTab : kept[0])),
      tabs: kept.map((t) => ({ title: t.title, history: t.history, index: t.index, mode: t.mode, engine: t.engine })),
    });
  }

  function restore() {
    const saved = storage.get(TABS_KEY, null);
    if (saved && Array.isArray(saved.tabs)) {
      for (const item of saved.tabs.slice(0, MAX_TABS)) {
        if (item && Array.isArray(item.history)) tabs.push(makeTab(item.history, item.index, String(item.title || ""), { mode: item.mode, engine: item.engine }));
      }
    }
    if (!tabs.length) tabs.push(makeTab());
    const at = saved && Number.isInteger(saved.active) ? saved.active : 0;
    activeId = (tabs[at] || tabs[0]).id;
  }

  function remember(page) {
    const recent = (storage.get(RECENT_KEY, []) || []).filter((r) => r && r.url !== page.url);
    recent.unshift({ url: page.url, title: page.title, at: new Date().toISOString() });
    storage.set(RECENT_KEY, recent.slice(0, MAX_RECENT));
  }

  // ------------------------------------------------------------ tab strip
  function renderStrip() {
    clear(els.strip);
    for (const tab of tabs) {
      const on = tab.id === activeId;
      const status = tab.status === "loading"
        ? h("span", { class: "nyx-spinner nyx-web-tab-spin", role: "img", "aria-label": "loading" })
        : tab.status === "error" ? h("span", { class: "nyx-web-tab-err", title: tab.error }, "!") : null;
      const close = h("button", { type: "button", class: "nyx-web-tab-close", tabindex: "-1", "aria-label": `close tab ${tab.title}` }, "×");
      close.addEventListener("click", (event) => {
        event.stopPropagation();
        closeTab(tab.id);
      });
      const el = h("div", {
        class: `nyx-web-tab ${on ? "is-active" : ""} ${tab.private ? "is-private" : ""}`, role: "tab", tabindex: on ? "0" : "-1",
        draggable: "true", "aria-selected": String(on), title: tab.private ? `${tab.title} (private: no history)` : tab.title,
        dataset: { id: String(tab.id) },
      }, tab.private ? h("span", { class: "nyx-web-tab-private" }, "private") : null, status,
      h("span", { class: "nyx-web-tab-title" }, tab.title), close);
      el.addEventListener("click", () => activate(tab.id));
      el.addEventListener("mousedown", (event) => {
        if (event.button === 1) event.preventDefault();
      });
      el.addEventListener("auxclick", (event) => {
        if (event.button !== 1) return;
        event.preventDefault();
        closeTab(tab.id);
      });
      el.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          activate(tab.id);
        }
      });
      el.addEventListener("dragstart", (event) => {
        dragId = tab.id;
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("application/x-nyx-tab", String(tab.id));
        el.classList.add("is-dragging");
      });
      el.addEventListener("dragend", () => {
        dragId = null;
        renderStrip();
      });
      el.addEventListener("dragover", (event) => {
        if (dragId === null || dragId === tab.id) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = "move";
      });
      el.addEventListener("drop", (event) => {
        if (dragId === null || dragId === tab.id) return;
        event.preventDefault();
        const moving = tabs.splice(tabs.findIndex((t) => t.id === dragId), 1)[0];
        const rect = el.getBoundingClientRect();
        tabs.splice(tabs.findIndex((t) => t.id === tab.id) + (event.clientX > rect.left + rect.width / 2 ? 1 : 0), 0, moving);
        dragId = null;
        renderStrip();
        save();
      });
      els.strip.append(el);
    }
    const plus = h("button", { type: "button", class: "nyx-web-tab-new", "aria-label": "new tab", title: `${withHint("new tab", "alt+n")} · right-click: private tab` }, "+");
    plus.addEventListener("click", () => newTab());
    plus.addEventListener("contextmenu", (event) => {
      event.preventDefault();
      openMenu([
        { label: "new tab", icon: "plus-math", hint: "alt+n", action: () => newTab() },
        { label: "new private tab (no history)", icon: "privacy", hint: "alt+shift+n", action: () => newTab("", { priv: true }) },
      ], event.clientX, event.clientY, { trigger: plus });
    });
    els.strip.append(plus);
  }

  // ------------------------------------------------------------ bookmarks
  // There can be thousands, so the page never holds all of them: the bar gets its first bookmarks and the folder names,
  // a folder's menu and the star ask for what they show, about:bookmarks is paged.
  async function loadMarks() {
    try {
      const [bar, folders] = await Promise.all([api(`/api/browser/bookmarks?folder=&limit=${BAR_MARKS}`), api("/api/browser/bookmarks/folders?limit=200")]);
      marks.bar = bar.bookmarks || [];
      marks.folders = folders.folders || [];
      marks.total = folders.total || 0;
    } catch (err) {
      console.debug(err);
    }
    renderBar();
    if (views.bookmarks) views.bookmarks.paintFolders();
  }

  function renderBar() {
    clear(els.bar);
    for (const mark of marks.bar) {
      els.bar.append(h("a", { href: mark.url, class: "nyx-web-mark", title: `${mark.title}\n${mark.url}`, dataset: { url: mark.url, id: String(mark.id) } }, mark.title || hostOf(mark.url)));
    }
    for (const folder of marks.folders) {
      const button = h("button", { type: "button", class: "nyx-web-mark is-folder", "aria-haspopup": "menu" }, `▸ ${folder}`);
      button.addEventListener("click", () => folderMenu(folder, button));
      els.bar.append(button);
    }
    const all = h("button", { type: "button", class: "nyx-web-mark is-all", title: withHint("all bookmarks", "shift+b") }, "all bookmarks");
    all.addEventListener("click", () => openInternal("about:bookmarks"));
    els.bar.append(all);
    els.bar.hidden = false;
  }

  async function folderMenu(folder, button) {
    const rect = button.getBoundingClientRect();
    try {
      const page = await api(`/api/browser/bookmarks?limit=${MENU_MARKS}&folder=${encodeURIComponent(folder)}`);
      const items = page.bookmarks.map((m) => ({ label: m.title || m.url, action: () => load(active(), m.url) }));
      if (page.next_cursor) {
        items.unshift({ label: "show the whole folder…", icon: "bookmark", action: () => {
          marks.open = folder;
          openInternal("about:bookmarks");
        } }, "-");
      }
      openMenu(items, rect.left, rect.bottom + 2, { trigger: button, title: folder });
    } catch (err) {
      errorToast(err);
    }
  }

  // a POST: the address of a private tab must not end up in an access log
  const findMark = async (url) => (await api("/api/browser/bookmarks/lookup", { method: "POST", body: { url } })).bookmark;

  // the bookmark of the page a tab shows; null = none, or not known yet (then the star is painted again with the answer)
  function markOf(tab) {
    const url = pageUrl(tab);
    if (!url) return null;
    if (!tab.mark || tab.mark.url !== url) {
      const asked = { url, row: null };
      tab.mark = asked;
      findMark(url).then((row) => {
        if (tab.mark !== asked) return; // another page by now, or just bookmarked
        asked.row = row;
        if (row && tab.id === activeId) updateStar();
      }).catch((err) => console.debug(err));
    }
    return tab.mark.row;
  }

  function updateStar() {
    const url = pageUrl(active());
    const mark = markOf(active());
    els.star.disabled = !url;
    els.star.textContent = mark ? "★" : "☆";
    els.star.classList.toggle("is-on", !!mark);
    els.star.setAttribute("aria-pressed", String(!!mark));
    els.star.title = mark ? `${withHint("edit bookmark", "b")} · bookmarked in ${mark.folder || "the bookmarks bar"}` : withHint("bookmark this page", "b");
  }

  // a bookmark was added or changed (row) or removed (null): the star of every tab with this page, and the bar
  function noteMark(url, row) {
    for (const tab of tabs) if (tab.mark && tab.mark.url === url) tab.mark = { url, row };
    updateStar();
    return loadMarks();
  }

  function summaryFor(tab, url) {
    const entry = tab && url ? tab.ai.get(url) : null;
    return entry && entry.summary && entry.summary.status === "done" ? entry.summary.text : "";
  }

  async function editBookmark(url, title) {
    let existing = null;
    try {
      existing = await findMark(url); // as it is now: the star and the lists may be older
    } catch (err) {
      errorToast(err);
      return null;
    }
    const titleInput = h("input", { class: "nyx-input", maxlength: "300", "aria-label": "bookmark name" });
    titleInput.value = existing ? existing.title : title || url;
    const list = h("datalist", { id: "web-folders" }, marks.folders.map((f) => h("option", { value: f })));
    const folderInput = h("input", { class: "nyx-input", maxlength: "80", list: "web-folders", placeholder: "empty = bookmarks bar", "aria-label": "folder" });
    folderInput.value = existing ? existing.folder : "";
    const body = h("div", { class: "space-y-2" },
      h("label", { class: "block" }, h("span", { class: "nyx-label" }, "name"), titleInput),
      h("label", { class: "block" }, h("span", { class: "nyx-label" }, "folder"), folderInput, list),
      h("p", { class: "truncate text-[11px] text-mute", title: url }, url));
    const actions = [{ label: "cancel", value: null }, { label: existing ? "save" : "add bookmark", cls: "nyx-btn-primary", value: "save" }];
    if (existing) actions.unshift({ label: "remove", cls: "nyx-btn-danger", value: "remove" });
    const choice = await modal({ title: existing ? "edit bookmark" : "bookmark this page", body, actions });
    if (choice === "remove") return removeBookmark(existing);
    if (choice !== "save") return null;
    try {
      const summary = summaryFor(active(), url);
      const saved = await api("/api/browser/bookmarks", { method: "POST", body: { url, title: titleInput.value, folder: folderInput.value, ...(summary ? { summary } : {}) } });
      toast(existing ? "bookmark saved" : "bookmarked", "ok", 1600);
      if (onPage("bookmarks")) views.bookmarks.pages.refresh(); // it may belong somewhere else now
      return noteMark(url, saved);
    } catch (err) {
      errorToast(err, "bookmark not saved");
      return null;
    }
  }

  async function removeBookmark(mark) {
    if (!mark) return null;
    try {
      await api(`/api/browser/bookmarks/${mark.id}`, { method: "DELETE" });
      toast("bookmark removed", "ok", 1600);
    } catch (err) {
      errorToast(err);
      if (err.status !== 404) return null; // 404: it is gone already, so the lists must lose it too
    }
    if (marks.rows.delete(mark.id)) dropRow(views.bookmarks, views.bookmarks.list.querySelector(`.nyx-web-brow[data-id="${mark.id}"]`));
    return noteMark(mark.url, null);
  }

  async function toggleBookmark() {
    const tab = active();
    const url = pageUrl(tab);
    if (!url) return;
    const title = titleOf(tab) || url;
    const summary = summaryFor(tab, url);
    try {
      const mark = await findMark(url);
      if (mark) {
        await removeBookmark(mark);
        return;
      }
      const saved = await api("/api/browser/bookmarks", { method: "POST", body: { url, title, ...(summary ? { summary } : {}) } });
      toast("bookmarked — press B again to remove, or click ★ to edit", "ok", 2400);
      await noteMark(url, saved);
    } catch (err) {
      errorToast(err, "bookmark not saved");
    }
  }

  // ------------------------------------------------------------ downloads
  function paintIndicator() {
    const count = `${downloads.running.size}${downloads.more ? "+" : ""}`;
    els.dlCount.hidden = downloads.running.size === 0;
    els.dlCount.textContent = count;
    els.dl.title = withHint(downloads.running.size ? `downloads (${count} running)` : "downloads", "shift+d");
  }

  function watchDownload(row) {
    if (!row.active || !row.job_id || downloads.streams.has(row.id) || downloads.streams.size >= MAX_STREAMS) return;
    const stream = new JobStream(row.job_id, {
      progress: (d) => {
        const item = downloads.rows.get(row.id);
        if (!item) return;
        item.progress = d.pct;
        item.note = d.note || "";
        paintDownloadRow(item);
      },
      end: () => {
        downloads.streams.delete(row.id);
        pollDownloads();
      },
    });
    downloads.streams.set(row.id, stream);
  }

  // the state of one download now: the badge, its live progress, and its row in whatever page of the list it is
  function showDownload(row) {
    if (row.active) downloads.running.set(row.id, row);
    else downloads.running.delete(row.id);
    watchDownload(row);
    paintIndicator();
    const old = downloads.rows.get(row.id);
    if (!old) return;
    if (row.active) row.note = old.note;
    downloads.rows.set(row.id, row);
    if (row.status === old.status) {
      paintDownloadRow(row);
      return;
    }
    const el = downloadEl(row.id);
    const fresh = downloadRow(row);
    const focused = el.contains(document.activeElement);
    el.replaceWith(fresh);
    if (focused && fresh.querySelector("button, a")) fresh.querySelector("button, a").focus();
  }

  function forgetDownload(id) {
    downloads.running.delete(id);
    paintIndicator();
    if (downloads.rows.delete(id)) dropRow(views.downloads, downloadEl(id));
  }

  // Only what is running, and each download that has just ended once: the loaded pages are not fetched again for this.
  async function pollDownloads() {
    if (disposed) return;
    const seq = ++downloads.seq;
    try {
      const page = await api("/api/browser/downloads?active=true&limit=200");
      if (disposed || seq !== downloads.seq) return; // a newer answer is on its way
      const running = new Set(page.downloads.map((row) => row.id));
      const ended = Array.from(downloads.running.keys()).filter((id) => !running.has(id)).slice(0, 20);
      downloads.more = !!page.next_cursor;
      page.downloads.forEach(showDownload);
      paintIndicator();
      await Promise.all(ended.map((id) => api(`/api/browser/downloads/${id}`).then(showDownload, (err) => {
        if (err.status === 404) forgetDownload(id); // removed in another window
      })));
    } catch (err) {
      console.debug(err);
    }
  }

  // something new may be in the list: the running ones and, if it is on screen, the pages loaded so far
  const refreshDownloads = () => Promise.all([pollDownloads(), onPage("downloads") ? views.downloads.pages.refresh() : null]);

  async function startDownload(url, kind = "file", filename = "") {
    try {
      const row = await api("/api/browser/downloads", { method: "POST", body: { url, kind, filename } });
      toast(`downloading ${row.filename || hostOf(url)} into workspace/downloads (Shift+D to watch)`, "info", 3200);
      await refreshDownloads();
      return row;
    } catch (err) {
      errorToast(err, "download not started");
      return null;
    }
  }

  async function downloadAction(row, action) {
    try {
      if (action === "remove") {
        await api(`/api/browser/downloads/${row.id}`, { method: "DELETE" });
        forgetDownload(row.id);
      } else showDownload(await api(`/api/browser/downloads/${row.id}/${action}`, { method: "POST" })); // cancel, retry
    } catch (err) {
      errorToast(err);
      await refreshDownloads(); // it has changed meanwhile
    }
  }

  async function clearDownloads() {
    await api("/api/browser/downloads/clear", { method: "POST" }).catch(errorToast);
    await refreshDownloads();
  }

  function follow(href) {
    const link = h("a", { href, class: "hidden" });
    document.body.append(link);
    link.click(); // through the PJAX shell
    link.remove();
  }

  // ------------------------------------------------------------ live engine
  async function checkEngine() {
    try {
      const status = await api("/api/browser/engine");
      engine.available = !!status.available;
      engine.reason = status.reason || "";
    } catch {
      engine.available = false;
    }
    engine.checked = true;
    paintMode();
    return engine.available;
  }

  function ensureLink() {
    if (link) return link;
    link = new LiveLink({
      dark: () => effectiveTheme() === "dark",
      open: () => {
        if (view) view.reattach();
      },
      frame: (tab, bytes) => {
        if (view) view.frame(tab, bytes);
      },
      message: onLiveMessage,
    });
    view = new LiveView(els.live, link, {
      menu: liveMenu,
      leave: () => {
        els.address.focus();
        els.address.select();
      },
      copy: copySelection,
    });
    return link;
  }

  const byEngine = (id) => tabs.find((t) => t.engine === id) || null;
  const isLive = (tab) => !!(tab && tab.mode === "live" && tab.engine);
  const rawHost = (url) => {
    try {
      return new URL(url).hostname;
    } catch {
      return "";
    }
  };
  const originOf = (url) => {
    try {
      const u = new URL(url);
      return u.protocol === "http:" || u.protocol === "https:" ? u.origin : "";
    } catch {
      return "";
    }
  };
  const titleOf = (tab) => (isLive(tab) && tab.live ? tab.live.title || tab.live.url : (tab && tab.page && tab.page.title) || "");

  function paintMode() {
    const tab = active();
    const live = isLive(tab);
    els.mode.hidden = !engine.available;
    els.mode.setAttribute("aria-pressed", String(!live));
    els.mode.title = withHint(live ? "reader view of this page" : "back to the live page", "shift+m");
    els.mode.classList.toggle("is-on", !live && !!(tab && tab.engine));
    for (const b of [els.shield, els.dark, els.pick, els.shot]) b.hidden = !engine.available;
    els.pick.disabled = !live;
  }

  async function liveOpen(tab, target) {
    ensureLink();
    const size = view.size.w ? view.size : { w: els.cell.clientWidth, h: els.cell.clientHeight, dpr: window.devicePixelRatio || 1 };
    try {
      const state = await link.request({ t: "open", target, private: tab.private, w: size.w, h: size.h, dpr: size.dpr });
      if (!tabs.includes(tab)) {
        link.send({ t: "close", tab: state.tab });
        return false;
      }
      tab.engine = state.tab;
      tab.live = { ...state };
      tab.status = state.loading ? "loading" : "ready";
      return true;
    } catch (err) {
      if (String(err.message || "").startsWith("at most")) { // too many live tabs: this one opens in reader mode
        toast(`${err.message}`, "warn", 3600);
        tab.mode = "reader";
        return load(tab, target, { push: false, reader: true });
      }
      tab.status = "error";
      tab.error = err.message || String(err);
      tab.mode = "reader";
      return false;
    }
  }

  function onLiveMessage(m) {
    const tab = m.tab ? byEngine(m.tab) : null;
    if (m.t === "state" && tab) {
      const before = tab.live ? tab.live.url : "";
      tab.live = { ...(tab.live || {}), ...m };
      if (tab.mode === "live") {
        tab.status = m.loading ? "loading" : "ready";
        tab.error = "";
        if (isWeb(m.url)) tab.history[tab.index] = m.url;
        tab.title = m.title || m.url || tab.title;
        if (!m.loading && m.title && isWeb(m.url) && !tab.private && tab.recorded !== m.url) {
          tab.recorded = m.url;
          remember({ url: m.url, title: m.title });
          api("/api/browser/history", { method: "POST", body: { url: m.url, title: m.title } }).catch(() => {});
        }
      }
      renderStrip();
      save();
      if (tab.id === activeId && tab.mode === "live") {
        syncAddress(tab);
        setButtons();
        shield.paint();
        if (m.url !== before || !m.loading) {
          clearTimeout(keyTimer);
          keyTimer = setTimeout(() => keyTool.refresh(), 500);
          if (!m.loading && m.url !== before) setTimeout(() => translator.auto(tab), 600);
        }
      }
    } else if (m.t === "popup") {
      const opener = byEngine(m.opener);
      if (tabs.length >= MAX_TABS) {
        link.send({ t: "close", tab: m.tab });
        toast(`a pop-up was closed: at most ${MAX_TABS} tabs`, "warn");
        return;
      }
      const fresh = makeTab([m.url || "about:blank"], 0, "pop-up", { priv: !!m.private, mode: "live", engine: m.tab });
      fresh.live = { url: m.url || "", title: "", loading: true };
      fresh.opener = opener ? opener.id : null;
      const at = opener ? tabs.indexOf(opener) + 1 : tabs.length;
      tabs.splice(at, 0, fresh);
      activate(fresh.id);
    } else if (m.t === "dialog") {
      showDialog(m);
    } else if (m.t === "notice") {
      if (tab && tab.id === activeId && view) view.notice(m.text, m.kind === "navigation" || m.kind === "blocked" ? "warn" : "info");
      else toast(m.text, "info", 3000);
    } else if (m.t === "refused") {
      if (tab && tab.id === activeId && view) view.notice(`NEURONYX refused ${m.host}: ${m.reason}`, "warn");
    } else if (m.t === "blocked" && tab) {
      tab.live = { ...(tab.live || {}), blocked: m.count };
      if (tab.id === activeId) shield.paint();
    } else if (m.t === "download") {
      if (m.state === "started") toast(`downloading ${m.name}…`, "info", 1800);
      else if (m.state === "scanning") toast(`${m.name}: malware scan, then workspace/downloads (Shift+D)`, "ok", 2600);
      else toast(`${m.name}: ${m.error || m.state}`, "warn");
      refreshDownloads();
    } else if (m.t === "login") {
      keyTool.offer(m);
    } else if (m.t === "translate") {
      translator.onLive(m);
    } else if ((m.t === "closed" || m.t === "gone") && tab) {
      tab.engine = null;
      if (tab.id === activeId && tab.mode === "live") {
        if (view) view.hide();
        load(tab, current(tab), { push: false }); // it was closed while nobody watched: open it again
      }
    } else if (m.t === "error" && m.message) {
      toast(m.message, "warn", 3200);
    }
  }

  async function showDialog(m) {
    const tab = byEngine(m.tab);
    const where = tab && tab.live ? hostOf(tab.live.url) || "the page" : "the page";
    let accept = false;
    let text = "";
    if (m.kind === "prompt") {
      const value = await promptDialog({ title: `${where} asks`, label: m.message || "", value: m.default || "" });
      accept = value !== null && value !== undefined;
      text = accept ? String(value) : "";
    } else if (m.kind === "alert") {
      await modal({ title: `${where} says`, body: h("p", { class: "whitespace-pre-wrap" }, m.message), actions: [{ label: "ok", cls: "nyx-btn-primary", value: true }] });
      accept = true;
    } else {
      accept = await confirmDialog({ title: m.kind === "beforeunload" ? "leave this page?" : `${where} asks`, text: m.message || "Leave this page? Changes may not be saved.", confirm: "ok" });
    }
    link.send({ t: "dialog", tab: m.tab, id: m.id, accept: !!accept, text });
  }

  async function liveHelper(tab, name, ...args) {
    return (await api(`/api/browser/engine/tabs/${tab.engine}/helper/${name}`, { method: "POST", body: { args } })).result;
  }

  async function copySelection() {
    const tab = active();
    if (!isLive(tab)) return;
    setTimeout(async () => {
      try {
        const info = await liveHelper(tab, "elementAt", 0, 0);
        if (info && info.selection) await copyText(info.selection);
      } catch (err) {
        console.debug(err);
      }
    }, 120);
  }

  async function liveMenu(p, event) {
    const tab = active();
    if (!isLive(tab)) return;
    let info = null;
    try {
      info = await liveHelper(tab, "elementAt", p.x, p.y);
    } catch (err) {
      console.debug(err);
    }
    const items = [];
    if (info && info.href && isWeb(info.href)) items.push(...linkItems(info.href, info.text || info.href), "-");
    else if (info && info.src && isWeb(info.src)) {
      items.push({ header: "picture" }, { label: "save picture into my workspace", icon: "download", action: () => startDownload(info.src) },
        { label: "open picture in a new tab", icon: "plus-math", action: () => newTab(info.src) }, "-");
    }
    if (info && info.video >= 0) items.push({ label: "picture in picture", icon: "full-screen", hint: "shift+v", action: () => openPip(info.video) }, "-");
    if (info && info.selection) items.push({ label: "copy the selected text", icon: "copy", action: () => copyText(info.selection).then(() => toast("copied", "ok", 1000)) });
    if (info && info.editable) {
      items.push({ label: "fill a saved password", icon: "key", hint: "shift+f", action: () => keyTool.fill() },
        { label: "generate a strong password", icon: "key", action: () => keyTool.generate() }, "-");
    }
    items.push(...(pageItems(tab) || []));
    openMenu(items, event.clientX, event.clientY, { title: titleOf(tab) });
  }

  async function openPip(index = -1) {
    const tab = active();
    if (!isLive(tab)) {
      toast("picture in picture works with live pages", "info");
      return;
    }
    let videos = [];
    try {
      videos = (await liveHelper(tab, "videos")) || [];
    } catch (err) {
      errorToast(err);
      return;
    }
    let video = videos.find((v) => v.index === index);
    if (!video) { // the most prominent playing one, else the biggest visible one
      const score = (v) => (v.paused ? 0 : 1e9) + v.box.w * v.box.h;
      video = videos.filter((v) => v.box.w > 40).sort((a, b) => score(b) - score(a))[0];
    }
    if (!video) {
      toast("no video on this page", "info");
      return;
    }
    const live = tab.live || {};
    pip.show({ tab: tab.engine, index: video.index, title: live.title || video.title, site: hostOf(live.url || ""), url: live.url || "", video });
  }

  let videoTimer = null;
  function watchVideos() {
    clearInterval(videoTimer);
    videoTimer = setInterval(async () => {
      const tab = active();
      if (!isLive(tab) || document.hidden || !view || els.live.hidden) return;
      try {
        view.videoButtons((await liveHelper(tab, "videos")) || [], (v) => openPip(v.index));
      } catch {
        view.videoButtons([], () => {});
      }
    }, 2500);
  }

  async function readerPageOf(tab) {
    if (!isLive(tab)) return tab && tab.page;
    return api(`/api/browser/engine/tabs/${tab.engine}/reader`, { method: "POST" });
  }

  async function toggleMode() {
    const tab = active();
    if (!tab) return;
    if (isLive(tab)) { // the reader view of what the live page shows (rendered DOM: JavaScript sites work)
      try {
        tab.page = await readerPageOf(tab);
        tab.mode = "reader";
        tab.status = "ready";
        tab.scroll = 0;
        showTab(tab);
      } catch (err) {
        errorToast(err, "no reader view");
      }
      return;
    }
    if (!engine.available || !tab.page || !isWeb(tab.page.url || "")) return;
    tab.mode = "live";
    if (tab.engine) {
      if (!tab.live || tab.live.url !== tab.page.url) link.send({ t: "nav", tab: tab.engine, target: tab.page.url });
      showTab(tab);
    } else load(tab, tab.page.url, { push: false });
  }

  async function readAloud() {
    if (speech.active) {
      speech.toggle();
      return;
    }
    const tab = active();
    if (isLive(tab)) await toggleMode();
    const article = els.view.querySelector(".nyx-web-article");
    if (!article || els.scroll.hidden) {
      toast("open a page to read it aloud", "info");
      return;
    }
    speech.start(article, readKey(active()), { note: "" });
  }

  const readKey = (tab) => (tab ? `${tab.id}|${tab.page ? tab.page.url : ""}|${tab.page && tab.page.kind === "saved" ? tab.page.id : ""}` : "");

  // ------------------------------------------------------- reader display
  function loadReader() {
    const saved = storage.get(READER_KEY, null) || {};
    const pick = (value, options, fallback) => (options.some(([key]) => key === value) ? value : fallback);
    const size = Number(saved.size);
    return {
      size: Number.isInteger(size) && size >= READER_SIZE[0] && size <= READER_SIZE[1] ? size : READER_DEFAULT.size,
      font: pick(saved.font, READER_FONTS, READER_DEFAULT.font),
      leading: pick(saved.leading, READER_LEADING, READER_DEFAULT.leading),
      width: pick(saved.width, READER_WIDTHS, READER_DEFAULT.width),
      theme: pick(saved.theme, READER_THEMES, READER_DEFAULT.theme),
    };
  }

  // the settings live on the reader area (and the preview) as data attributes + one CSS variable (CSSOM: CSP-safe)
  function applyReader(el) {
    el.dataset.readerFont = reader.font;
    el.dataset.readerLeading = reader.leading;
    el.dataset.readerWidth = reader.width;
    el.style.setProperty("--rd-size", `${reader.size}px`);
    if (reader.theme === "app") {
      delete el.dataset.readerTheme;
      delete el.dataset.theme;
    } else {
      el.dataset.readerTheme = reader.theme;
      el.dataset.theme = reader.theme === "light" || reader.theme === "sepia" ? "light" : "dark"; // light.css patches follow
    }
  }

  function setReader(changes, { quiet = true } = {}) {
    const next = { ...reader, ...changes };
    next.size = Math.max(READER_SIZE[0], Math.min(READER_SIZE[1], Math.round(Number(next.size) || READER_DEFAULT.size)));
    const room = els.scroll.scrollHeight - els.scroll.clientHeight;
    const at = room > 0 ? els.scroll.scrollTop / room : 0;
    const reflow = next.size !== reader.size || next.font !== reader.font || next.leading !== reader.leading || next.width !== reader.width;
    reader = next;
    storage.set(READER_KEY, reader);
    applyReader(els.scroll);
    if (aa.preview) applyReader(aa.preview);
    paintAa();
    if (reflow && at > 0) { // keep the reading position while the text reflows
      requestAnimationFrame(() => {
        els.scroll.scrollTop = Math.round(at * (els.scroll.scrollHeight - els.scroll.clientHeight));
      });
    }
    if (!quiet && (!aa.pop || aa.pop.hidden)) toast(`reader text ${reader.size}px`, "info", 900);
  }

  function choice(name, label, options, onPick) {
    const group = h("div", { class: "nyx-web-seg", role: "radiogroup", "aria-label": label });
    for (const [key, text] of options) {
      const input = h("input", { type: "radio", name: `web-aa-${name}`, value: key, class: "sr-only" });
      input.addEventListener("change", () => {
        if (input.checked) onPick(key);
      });
      group.append(h("label", { class: "nyx-web-seg-item", dataset: { value: key } }, input,
        name === "theme" ? h("span", { class: "nyx-web-swatch", dataset: { swatch: key }, "aria-hidden": "true" }) : null, h("span", {}, text)));
    }
    return h("div", { class: "space-y-1", id: `web-aa-${name}` }, h("div", { class: "nyx-label" }, label), group);
  }

  function buildAa() {
    const button = (label, aria, hint, cls = "") => h("button", { type: "button", class: `nyx-btn nyx-btn-sm ${cls}`, "aria-label": aria, title: withHint(aria, hint) }, label);
    const smaller = button("A−", "smaller text", "-");
    const bigger = button("A+", "bigger text", "plus");
    const resetSize = button("reset", "reset the text size", "0", "nyx-btn-ghost");
    smaller.id = "web-aa-smaller";
    bigger.id = "web-aa-bigger";
    const slider = h("input", { type: "range", class: "nyx-web-range", id: "web-aa-size", min: String(READER_SIZE[0]), max: String(READER_SIZE[1]), step: "1", "aria-label": "text size in pixels" });
    const value = h("output", { class: "w-11 flex-none text-right tabular-nums text-fg", id: "web-aa-size-value", for: "web-aa-size" });
    smaller.addEventListener("click", () => setReader({ size: reader.size - 1 }));
    bigger.addEventListener("click", () => setReader({ size: reader.size + 1 }));
    resetSize.addEventListener("click", () => setReader({ size: READER_DEFAULT.size }));
    slider.addEventListener("input", () => setReader({ size: Number(slider.value) }));
    const resetAll = h("button", { type: "button", class: "nyx-btn nyx-btn-sm nyx-btn-ghost" }, "reset everything");
    resetAll.addEventListener("click", () => setReader({ ...READER_DEFAULT }));
    const done = h("button", { type: "button", class: "nyx-btn nyx-btn-sm nyx-btn-primary" }, "done");
    done.addEventListener("click", () => closeAa());
    aa.preview = h("div", { class: "nyx-reader nyx-web-preview", id: "web-aa-preview" },
      h("div", { class: "nyx-web-col" }, h("p", { class: "nyx-md nyx-web-article" },
        "Reader text looks like this, in every tab, saved copy and list. ", h("a", {}, "Links"), " look like this and ", h("code", {}, "code"), " like this.")));
    applyReader(aa.preview);
    const pop = h("div", { class: "nyx-web-pop", id: "web-aa-pop", role: "dialog", "aria-label": "reader display", hidden: true },
      h("div", { class: "flex items-baseline gap-2" }, h("strong", { class: "flex-1 text-[12.5px] text-fg" }, "reader display"),
        h("span", { class: "text-[11px] text-mute" }, "this device · every tab")),
      h("div", { class: "space-y-1" }, h("div", { class: "nyx-label" }, "text size"),
        h("div", { class: "flex items-center gap-1.5" }, smaller, slider, bigger, value, resetSize)),
      choice("font", "font", READER_FONTS, (font) => setReader({ font })),
      choice("leading", "line height", READER_LEADING, (leading) => setReader({ leading })),
      choice("width", "line width", READER_WIDTHS, (width) => setReader({ width })),
      choice("theme", "theme (the reader area only)", READER_THEMES, (theme) => setReader({ theme })),
      aa.preview,
      h("div", { class: "flex items-center justify-between gap-2" }, resetAll, done));
    pop.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        closeAa();
        return;
      }
      if (!event.ctrlKey && !event.metaKey && !event.altKey) {
        const step = event.key === "+" || event.key === "=" ? 1 : event.key === "-" ? -1 : 0;
        if (step) {
          event.preventDefault();
          setReader({ size: reader.size + step });
        } else if (event.key === "0") {
          event.preventDefault();
          setReader({ size: READER_DEFAULT.size });
        }
      }
      event.stopPropagation(); // the page's single-key shortcuts stay off while the popover has the focus
    });
    pop.addEventListener("focusout", (event) => {
      const next = event.relatedTarget;
      if (next && !pop.contains(next) && next !== els.aa) closeAa({ focus: false });
    });
    aa.controls = { slider, value };
    aa.pop = pop;
    main.append(pop);
  }

  function paintAa() {
    if (!aa.pop) return;
    aa.controls.slider.value = String(reader.size);
    aa.controls.value.textContent = `${reader.size}px`;
    for (const input of aa.pop.querySelectorAll("input[type=radio]")) input.checked = reader[input.name.slice(7)] === input.value;
  }

  function outsideAa(event) {
    if (aa.pop && !aa.pop.contains(event.target) && !els.aa.contains(event.target)) closeAa({ focus: false });
  }

  function openAa() {
    if (!aa.pop) buildAa();
    paintAa();
    const rect = els.aa.getBoundingClientRect();
    aa.pop.style.top = `${Math.round(rect.bottom + 6)}px`;
    aa.pop.style.right = `${Math.max(8, Math.round(window.innerWidth - rect.right))}px`;
    aa.pop.hidden = false;
    els.aa.setAttribute("aria-expanded", "true");
    aa.controls.slider.focus();
    document.addEventListener("pointerdown", outsideAa, true);
  }

  function closeAa({ focus = true } = {}) {
    if (!aa.pop || aa.pop.hidden) return;
    aa.pop.hidden = true;
    els.aa.setAttribute("aria-expanded", "false");
    document.removeEventListener("pointerdown", outsideAa, true);
    if (focus) els.aa.focus();
  }

  const toggleAa = () => (aa.pop && !aa.pop.hidden ? closeAa() : openAa());

  // ----------------------------------------------------------- reading list
  function setCounts(counts) {
    if (!counts) return;
    reading.counts = counts;
    const unread = counts.unread || 0;
    els.rlCount.hidden = unread === 0;
    els.rlCount.textContent = unread > 99 ? "99+" : String(unread);
    els.rl.title = withHint(unread ? `reading list (${unread} unread)` : "reading list", "shift+l");
    els.rl.setAttribute("aria-label", unread ? `Reading list, ${unread} unread` : "Reading list");
    if (reading.meta && reading.meta.isConnected) {
      reading.meta.textContent = `${counts.unread} unread · ${counts.read} read · saved copies open offline · kept on your NEURONYX server`;
    }
  }

  async function refreshReadingCount() {
    try {
      setCounts(await api("/api/browser/reading-list/count"));
    } catch (err) {
      console.debug(err);
    }
  }

  // the reading-list entry of what a tab shows: its saved copy, or a live page that is in the list
  function savedInfo(tab) {
    if (!tab || !tab.page) return null;
    if (tab.page.kind === "saved") return { id: tab.page.id, read: tab.page.read };
    return tab.page.reading || null;
  }

  function paintLater() {
    const tab = active();
    const info = savedInfo(tab);
    els.later.disabled = !pageUrl(tab);
    els.later.classList.toggle("is-on", !!info);
    els.later.setAttribute("aria-pressed", String(!!info));
    els.laterLabel.textContent = info ? "saved" : "later";
    els.later.title = withHint(info ? "in your reading list · save again to refresh its offline copy" : "save for later (reading list, with an offline copy)", "shift+s");
  }

  function noteSaved(item) { // reflect a reading-list change in every open tab
    for (const t of tabs) {
      if (!t.page) continue;
      if (t.page.kind === "saved" && t.page.id === item.id) Object.assign(t.page, { read: item.read, progress: item.progress, summary: item.summary });
      else if ((t.page.kind === "page" || t.page.kind === "text") && t.page.url === item.url) {
        t.page.reading = { id: item.id, read: item.read, progress: item.progress, saved_at: item.saved_at };
      }
    }
    paintLater();
  }

  function noteRemoved(ids) {
    const gone = new Set(ids);
    for (const t of tabs) if (t.page && t.page.reading && gone.has(t.page.reading.id)) t.page.reading = null;
    paintLater();
  }

  function onPage(name) { // is this internal page (history, bookmarks, ...) what the active tab shows?
    const tab = active();
    return !!(tab && tab.page && tab.page.kind === "internal" && tab.page.name === name);
  }
  const readingShown = () => onPage("reading");

  async function saveForLater(url = pageUrl(active()), tab = active()) {
    if (!url) return null;
    const own = tab && pageUrl(tab) === url;
    const summary = own ? summaryFor(tab, url) : "";
    const priv = !!(tab && tab.private);
    try {
      const live = own && isLive(tab) ? { tab: tab.engine } : {};
      const result = await api("/api/browser/reading-list", { method: "POST", body: { url, private: priv, ...(summary ? { summary } : {}), ...live } });
      setCounts(result.counts);
      noteSaved(result.item);
      const what = result.created ? "saved for later: an offline copy is in your reading list (Shift+L)" : "already in your reading list: its offline copy was refreshed";
      if (priv) toast(`${what}. This is a private tab, but the reading list is not private: the page and its copy are kept on your NEURONYX server.`, "warn", 6500);
      else toast(what, "ok", 2600);
      if (result.pruned) toast(`the reading list is full: ${result.pruned} old item(s) were removed`, "info", 4000);
      if (own && isSaved(tab)) load(tab, current(tab), { push: false }); // show the refreshed copy
      if (readingShown()) refreshReadingList();
      return result.item;
    } catch (err) {
      errorToast(err, "not saved for later");
      return null;
    }
  }

  async function patchItem(id, body, { quiet = false } = {}) {
    try {
      const result = await api(`/api/browser/reading-list/${id}`, { method: "PATCH", body });
      setCounts(result.counts);
      noteSaved(result.item);
      return result;
    } catch (err) {
      if (!quiet) errorToast(err);
      return null;
    }
  }

  async function setRead(id, read) {
    const result = await patchItem(id, { read });
    if (!result) return;
    toast(read ? "marked as read" : "marked as unread", "ok", 1400);
    const tab = active();
    if (isSaved(tab) && tab.page.id === id) paintSavedBar(tab);
    if (readingShown()) refreshReadingList();
  }

  async function bulkRead(ids, read) {
    try {
      const result = await api("/api/browser/reading-list/bulk", { method: "POST", body: { action: read ? "read" : "unread", ids } });
      setCounts(result.counts);
      toast(`${result.changed} item(s) marked as ${read ? "read" : "unread"}`, "ok", 1600);
    } catch (err) {
      errorToast(err);
    }
    reading.selected.clear();
    if (readingShown()) refreshReadingList();
  }

  async function removeItems(ids, { confirmFirst = false } = {}) {
    if (!ids.length) return;
    if (confirmFirst && !(await confirmDialog({ title: "remove from the reading list", text: `Remove ${ids.length} item(s) and their offline copies? This cannot be undone.`, confirm: "remove", danger: true }))) return;
    try {
      const result = ids.length === 1
        ? await api(`/api/browser/reading-list/${ids[0]}`, { method: "DELETE" })
        : await api("/api/browser/reading-list/bulk", { method: "POST", body: { action: "remove", ids } });
      setCounts(result.counts);
      noteRemoved(ids);
      for (const id of ids) reading.selected.delete(id);
      toast(ids.length === 1 ? "removed from the reading list" : `${result.changed} item(s) removed`, "ok", 1600);
    } catch (err) {
      errorToast(err);
    }
    if (readingShown()) refreshReadingList();
  }

  async function clearRead() {
    if (!reading.counts.read) {
      toast("no read items to clear", "info", 1600);
      return;
    }
    if (!(await confirmDialog({ title: "clear read items", text: `Remove the ${reading.counts.read} read item(s) and their offline copies? Unread items stay.`, confirm: "clear", danger: true }))) return;
    try {
      const result = await api("/api/browser/reading-list/clear-read", { method: "POST" });
      setCounts(result.counts);
      for (const t of tabs) if (t.page && t.page.reading && t.page.reading.read) t.page.reading = null;
      paintLater();
      toast(`${result.deleted} read item(s) removed`, "ok");
    } catch (err) {
      errorToast(err);
    }
    if (readingShown()) refreshReadingList();
  }

  const rowsOf = () => (reading.list ? Array.from(reading.list.querySelectorAll(".nyx-web-rrow")) : []);

  function focusRow(index) {
    const rows = rowsOf();
    if (!rows.length) return;
    reading.focus = Math.max(0, Math.min(rows.length - 1, index));
    rows.forEach((row, i) => row.setAttribute("tabindex", i === reading.focus ? "0" : "-1"));
    rows[reading.focus].focus();
    rows[reading.focus].scrollIntoView({ block: "nearest" });
  }

  function toggleSelected(id, on) {
    if (on) reading.selected.add(id);
    else reading.selected.delete(id);
    const row = reading.list && reading.list.querySelector(`.nyx-web-rrow[data-id="${id}"]`);
    if (row) {
      row.classList.toggle("is-selected", on);
      row.querySelector("input[type=checkbox]").checked = on;
    }
    paintBulk();
  }

  function paintBulk() {
    const bar = reading.bulk;
    if (!bar) return;
    const listed = new Set(reading.items.map((item) => item.id));
    for (const id of Array.from(reading.selected)) if (!listed.has(id)) reading.selected.delete(id);
    clear(bar);
    bar.hidden = !reading.selected.size;
    if (!reading.selected.size) return;
    const ids = Array.from(reading.selected);
    const button = (label, action, cls = "") => {
      const b = h("button", { type: "button", class: `nyx-btn nyx-btn-sm ${cls}` }, label);
      b.addEventListener("click", action);
      return b;
    };
    bar.append(h("span", { class: "mr-1 text-fg" }, `${ids.length} selected`),
      button("mark read", () => bulkRead(ids, true)), button("mark unread", () => bulkRead(ids, false)),
      button("remove…", () => removeItems(ids, { confirmFirst: true }), "nyx-btn-danger"),
      button("select none", () => ids.forEach((id) => toggleSelected(id, false)), "nyx-btn-ghost"));
  }

  function readingRow(item) {
    const pct = item.read ? 100 : Math.round((item.progress || 0) * 100);
    const check = h("input", { type: "checkbox", tabindex: "-1", "aria-label": `select ${item.title}` });
    check.checked = reading.selected.has(item.id);
    check.addEventListener("change", () => toggleSelected(item.id, check.checked));
    const toggle = h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm !px-1.5", tabindex: "-1" }, item.read ? "mark unread" : "mark read");
    toggle.addEventListener("click", () => setRead(item.id, !item.read));
    const remove = h("button", { type: "button", class: "nyx-web-row-x", tabindex: "-1", "aria-label": `remove ${item.title} from the reading list` }, "×");
    remove.addEventListener("click", () => removeItems([item.id]));
    let summary = null;
    if (item.summary) {
      const body = h("div", { class: "nyx-md" });
      summary = h("details", { class: "nyx-web-rsum" }, h("summary", { tabindex: "-1" }, "AI summary"), body);
      summary.addEventListener("toggle", async () => {
        if (!summary.open || body.firstChild) return;
        renderInto(body, item.summary);
        if (!item.summary_cut) return;
        try { // a list only has the beginning of a long one
          renderInto(body, (await api(`/api/browser/reading-list/${item.id}`)).summary);
        } catch (err) {
          errorToast(err);
        }
      });
    }
    const state = item.read ? "read" : pct ? `${pct}% read` : "unread";
    const sub = [item.site || hostOf(item.url), item.minutes ? `${item.minutes} min` : "", `saved ${fmtRelative(item.added_at)}`, state].filter(Boolean).join(" · ");
    return h("li", { class: `nyx-web-rrow ${item.read ? "is-read" : ""} ${reading.selected.has(item.id) ? "is-selected" : ""}`, tabindex: "-1",
      "aria-label": `${item.title}, ${state}`, dataset: { id: String(item.id), url: item.url, title: item.title } },
    check,
    h("div", { class: "min-w-0 flex-1 space-y-1" },
      h("a", { href: `${SAVED}${item.id}`, class: "nyx-web-row-link", tabindex: "-1", title: `${item.url}\nopens the saved copy (offline)`, dataset: { internal: "" } }, item.title || item.url),
      h("div", { class: "nyx-web-row-sub" }, sub),
      item.excerpt ? h("p", { class: "nyx-web-row-excerpt" }, item.excerpt) : null,
      h("div", { class: "nyx-progress nyx-web-rprog", role: "progressbar", "aria-label": "reading progress", "aria-valuemin": "0", "aria-valuemax": "100", "aria-valuenow": String(pct) },
        h("span", { style: { width: `${pct}%` } })),
      summary),
    h("div", { class: "flex flex-none items-center gap-1" }, toggle, remove));
  }

  function settleRows() { // after one or more pages were added: one row in the tab order, the focus where it was
    const rows = rowsOf();
    reading.focus = Math.min(reading.focus, Math.max(0, rows.length - 1));
    if (rows[reading.focus]) rows[reading.focus].setAttribute("tabindex", "0");
    if (reading.hadFocus) focusRow(reading.focus);
    reading.hadFocus = false;
    paintBulk();
  }

  function addReadingRows(page, first) {
    if (first) {
      reading.hadFocus = reading.list.contains(document.activeElement);
      reading.items = [];
      clear(reading.list);
    }
    reading.items.push(...page.items);
    reading.list.append(...page.items.map(readingRow));
    if (!reading.items.length) {
      reading.list.append(h("li", { class: "text-mute" }, reading.query.trim() ? "nothing matches"
        : reading.view === "read" ? "nothing read yet" : "nothing saved yet: press Shift+S on a page to save it for later"));
    }
    setCounts(page.counts);
    queueMicrotask(settleRows); // a refresh adds several pages in one go
  }

  // after a change: the pages loaded so far once more, in place
  const refreshReadingList = () => views.reading.pages.refresh();

  function onReadingKey(event) {
    const row = event.target.closest(".nyx-web-rrow");
    if (!row || event.ctrlKey || event.metaKey || event.altKey) return;
    const rows = rowsOf();
    const index = rows.indexOf(row);
    const item = reading.items.find((i) => String(i.id) === row.dataset.id);
    if (!item) return;
    const onRow = event.target === row;
    const many = reading.selected.size > 1 && reading.selected.has(item.id);
    let handled = true;
    if (event.key === "ArrowDown" && index === rows.length - 1) views.reading.pages.more().catch(() => null).then(() => focusRow(index + 1));
    else if (event.key === "ArrowDown") focusRow(index + 1);
    else if (event.key === "ArrowUp") focusRow(index - 1);
    else if (event.key === "Home") focusRow(0);
    else if (event.key === "End") focusRow(rows.length - 1);
    else if (event.key === "Enter" && onRow && event.shiftKey) newTab(item.url);
    else if (event.key === "Enter" && onRow) load(active(), `${SAVED}${item.id}`);
    else if (event.key === " " && onRow) toggleSelected(item.id, !reading.selected.has(item.id));
    else if (event.key === "m" && !event.shiftKey) setRead(item.id, !item.read);
    else if (event.key === "Delete") {
      reading.focus = index;
      removeItems(many ? Array.from(reading.selected) : [item.id], { confirmFirst: many });
    } else handled = false;
    if (handled) {
      event.preventDefault();
      event.stopPropagation();
    }
  }

  function buildReading() {
    const box = h("div", { class: "nyx-web-internal", id: "web-reading" });
    const restart = () => pages.reset(); // another filter, order or search
    const search = h("input", { class: "nyx-input !w-56", type: "search", placeholder: "search the reading list…", "aria-label": "search the reading list" });
    search.value = reading.query;
    let timer = null;
    search.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        reading.query = search.value;
        restart();
      }, 200);
    });
    const filter = h("div", { class: "nyx-web-filter", role: "group", "aria-label": "show" });
    for (const [view, label] of [["unread", "unread"], ["read", "read"], ["all", "all"]]) {
      const b = h("button", { type: "button", class: "nyx-btn nyx-btn-sm", "aria-pressed": String(reading.view === view), dataset: { view } }, label);
      b.addEventListener("click", () => {
        reading.view = view;
        reading.selected.clear();
        reading.focus = 0;
        for (const other of filter.children) other.setAttribute("aria-pressed", String(other.dataset.view === view));
        restart();
      });
      filter.append(b);
    }
    const sort = h("select", { class: "nyx-input !w-auto", "aria-label": "sort" }, h("option", { value: "newest" }, "newest first"), h("option", { value: "shortest" }, "shortest first"));
    sort.value = reading.sort;
    sort.addEventListener("change", () => {
      reading.sort = sort.value;
      restart();
    });
    const clearButton = h("button", { type: "button", class: "nyx-btn nyx-btn-sm nyx-btn-ghost", id: "web-rl-clear" }, "clear read items");
    clearButton.addEventListener("click", clearRead);
    reading.meta = h("div", { class: "nyx-web-meta" }, "…");
    reading.bulk = h("div", { class: "nyx-web-bulk", id: "web-rl-bulk", hidden: true });
    reading.list = h("ul", { class: "nyx-web-rows", id: "web-rl-list", "aria-label": "reading list" });
    reading.list.addEventListener("keydown", onReadingKey);
    reading.list.addEventListener("focusin", (event) => {
      const row = event.target.closest(".nyx-web-rrow");
      const rows = rowsOf();
      const at = row ? rows.indexOf(row) : -1;
      if (at < 0) return;
      reading.focus = at;
      rows.forEach((r, i) => r.setAttribute("tabindex", i === at ? "0" : "-1"));
    });
    box.append(h("header", { class: "nyx-web-head" }, h("h1", { class: "nyx-web-title" }, "Reading list"), reading.meta),
      h("div", { class: "flex flex-wrap items-center gap-2" }, filter, sort, search, clearButton),
      reading.bulk, reading.list,
      h("p", { class: "text-[11px] text-mute" }, "In the list: ↑ ↓ move · Enter open the saved copy · Shift+Enter the live page in a new tab · Space select · M read / unread · Del remove · Shift+F10 menu"));
    const pages = pager({
      after: reading.list,
      load: (cursor, signal) => {
        const query = new URLSearchParams({ limit: "50", view: reading.view, sort: reading.sort, q: reading.query.trim() });
        return api(`/api/browser/reading-list?${query}${cursorParam(cursor)}`, { signal });
      },
      render: addReadingRows,
    });
    return { box, list: reading.list, pages,
      opened() {
        reading.focus = 0;
      },
      shown: () => setCounts(reading.counts) };
  }

  function savedLabel(page) {
    const state = page.read ? " · read" : page.progress ? ` · ${Math.round(page.progress * 100)}% read` : "";
    return `saved copy from ${whenOf(page.saved_at)}${state}`;
  }

  function savedBar(tab) {
    const page = tab.page;
    const live = h("button", { type: "button", class: "nyx-btn nyx-btn-sm nyx-btn-primary", id: "web-saved-live" }, "load the live page");
    live.addEventListener("click", () => load(tab, page.url));
    const read = h("button", { type: "button", class: "nyx-btn nyx-btn-sm", id: "web-saved-read" }, page.read ? "mark unread" : "mark read");
    read.addEventListener("click", () => setRead(page.id, !page.read));
    return h("div", { class: "nyx-web-saved-bar", role: "note" },
      h("span", { class: "nyx-badge nyx-badge-arch" }, "offline"),
      h("span", { class: "min-w-0 flex-1", id: "web-saved-when" }, savedLabel(page)), read, live);
  }

  function paintSavedBar(tab) {
    const old = els.view.querySelector(".nyx-web-saved-bar");
    if (old && tab.id === activeId && isSaved(tab)) old.replaceWith(savedBar(tab));
  }

  function renderSaved(tab) {
    const page = tab.page;
    const meta = [page.site, page.words ? `${page.words.toLocaleString()} words` : "", page.minutes ? `${page.minutes} min read` : ""].filter(Boolean).join(" · ");
    const article = h("article", { class: "nyx-md nyx-web-article" });
    renderInto(article, page.markdown || "_(the saved copy has no text)_");
    els.view.append(savedBar(tab), h("header", { class: "nyx-web-head" }, h("h1", { class: "nyx-web-title" }, page.title || page.url),
      h("div", { class: "nyx-web-meta" }, meta, h("span", { class: "nyx-badge" }, "reading list"))), article);
    if (page.truncated) els.view.append(h("p", { class: "nyx-note" }, "This page was very long: the saved copy keeps its first part. Load the live page for the rest."));
  }

  // reading position of a saved copy: 0-1 of the scrollable height (survives other window sizes / text sizes)
  function scrollFraction() {
    const room = els.scroll.scrollHeight - els.scroll.clientHeight;
    return room > 8 ? Math.min(1, Math.max(0, els.scroll.scrollTop / room)) : null;
  }

  function queueProgress() {
    const tab = active();
    if (!isSaved(tab) || tab.status !== "ready" || tab.restoring) return;
    progress.tab = tab;
    clearTimeout(progress.timer);
    progress.timer = setTimeout(flushProgress, 600);
    if (!progress.since) progress.since = Date.now();
    else if (Date.now() - progress.since > 2500) flushProgress(); // long scrolls still save now and then
  }

  function flushProgress() {
    clearTimeout(progress.timer);
    progress.timer = null;
    progress.since = 0;
    const tab = progress.tab;
    progress.tab = null;
    if (!tab || tab.id !== activeId || !isSaved(tab) || tab.status !== "ready") return;
    const fraction = scrollFraction();
    if (fraction === null) return;
    const page = tab.page;
    const value = Math.round(fraction * 10000) / 10000;
    const scroll = Math.round(els.scroll.scrollTop);
    if (Math.abs(value - (page.progress || 0)) < 0.002 && Math.abs(scroll - (page.scroll || 0)) < 4) return;
    page.progress = value;
    page.scroll = scroll;
    const label = els.view.querySelector("#web-saved-when");
    if (label) label.textContent = savedLabel(page);
    patchItem(page.id, { progress: value, scroll }, { quiet: true }).then((result) => {
      if (!result || !result.auto_read) return;
      page.read = true;
      toast("you reached the end: marked as read", "ok", 2200);
      paintSavedBar(tab);
    });
  }

  // ------------------------------------------------------------- the view
  function setButtons() {
    const tab = active();
    const live = isLive(tab) && tab.live;
    els.back.disabled = !tab || (tab.index <= 0 && !(live && tab.live.back));
    els.forward.disabled = !tab || (tab.index >= tab.history.length - 1 && !(live && tab.live.forward));
    els.reload.disabled = !tab || tab.index < 0 || current(tab) === HOME;
    const has = !!pageUrl(tab);
    for (const button of [els.note, els.chat, els.copy, els.question, els.ask]) button.disabled = !has;
    els.original.disabled = !anyUrl(tab);
    const entry = has ? tab.ai.get(pageUrl(tab)) : null;
    els.summarize.disabled = !has || !!(entry && entry.summary && entry.summary.status === "running");
    updateStar();
    paintLater();
    paintMode();
    els.speak.disabled = !has;
    els.translate.disabled = !has;
  }

  function syncAddress(tab) {
    const page = tab && tab.page;
    let value = current(tab);
    if (page && page.kind === "search") value = page.query;
    else if (page && page.url) value = page.url;
    if (value === HOME) value = "";
    if (document.activeElement !== els.address) els.address.value = value || "";
    const url = anyUrl(tab);
    const saved = isSaved(tab);
    els.lock.textContent = tab && tab.private ? "private" : saved ? "saved" : url ? (url.startsWith("https://") ? "https" : "http") : "";
    els.lock.className = `nyx-web-lock ${tab && tab.private ? "is-private" : saved ? "is-saved" : url ? (url.startsWith("https://") ? "is-secure" : "is-plain") : ""}`;
    els.lock.title = tab && tab.private ? "private tab: no history, no page cache, not restored after a reload"
      : saved ? "the saved copy from your reading list (opens offline)" : url ? (url.startsWith("https://") ? "encrypted connection" : "not encrypted") : "";
    const target = current(tab);
    const shareable = target && target !== HOME && !(tab && tab.private);
    history.replaceState(history.state, "", shareable ? `/browser?url=${encodeURIComponent(target)}` : "/browser");
  }

  function renderHome(tab) {
    clear(els.view);
    const recent = tab && tab.private ? [] : storage.get(RECENT_KEY, []) || [];
    const list = h("ul", { class: "nyx-web-recent" });
    for (const item of recent.slice(0, 12)) {
      list.append(h("li", {}, h("a", { href: item.url, title: item.url }, item.title || item.url),
        h("span", { class: "text-mute" }, ` · ${hostOf(item.url)} · ${fmtRelative(item.at)}`)));
    }
    els.view.append(h("div", { class: "nyx-web-home" },
      h("h1", { class: "nyx-web-title" }, tab && tab.private ? "private tab" : "web"),
      h("p", { class: "text-dim" }, tab && tab.private
        ? "Pages you open in this tab are not added to your history, not cached, and the tab is not restored after a reload."
        : "Type an address or some words to search above. Pages open in reader mode: the text, links and headings, without scripts, ads, trackers or cookies."),
      recent.length ? h("div", {}, h("div", { class: "nyx-section-title !mt-5" }, "recently read"), list) : null,
      h("p", { class: "mt-5 text-[11.5px] text-mute" },
        "Alt+N new tab · Alt+Shift+N private tab · X close · [ / ] switch · Shift+T reopen · B bookmark · H history · Shift+B bookmarks · Shift+D downloads · Shift+S save for later · Shift+L reading list · Shift+A reader display · + / − text size · S summarize · ? all shortcuts")));
  }

  function renderLoading(tab) {
    clear(els.view).append(h("div", { class: "nyx-web-loading" }, h("span", { class: "nyx-spinner" }), ` opening ${current(tab)}…`));
  }

  function renderError(tab) {
    const target = current(tab);
    clear(els.view).append(h("div", { class: "nyx-web-error", role: "alert" },
      h("h2", {}, "this page can't be shown"),
      h("p", {}, tab.error),
      isWeb(target) && !tab.error.startsWith("blocked")
        ? h("p", {}, h("a", { href: target, target: "_blank", rel: "noopener noreferrer", class: "nyx-web-external" }, "open it in a real browser tab"))
        : null));
  }

  function renderSearch(page) {
    const list = h("ol", { class: "nyx-web-results" });
    for (const result of page.results || []) {
      list.append(h("li", {},
        h("a", { href: result.url, class: "nyx-web-result-title" }, result.title),
        h("div", { class: "nyx-web-result-url" }, result.url),
        result.snippet ? h("p", { class: "nyx-web-result-snippet" }, result.snippet) : null));
    }
    if (page.blocked) {
      list.append(h("li", { class: "nyx-web-blocked" }, h("p", {}, page.note),
        h("p", { class: "flex flex-wrap gap-3" }, (page.alternatives || []).map((alt) => (alt.external
          ? h("a", { href: alt.url, target: "_blank", rel: "noopener noreferrer", class: "nyx-web-external" }, `${alt.label} ↗`)
          : h("a", { href: alt.url }, alt.label))))));
    } else if (!(page.results || []).length) list.append(h("li", { class: "text-mute" }, "no results"));
    els.view.append(h("header", { class: "nyx-web-head" },
      h("h1", { class: "nyx-web-title" }, `“${page.query}”`),
      h("div", { class: "nyx-web-meta" }, `${(page.results || []).length} results · searched with ${page.engine}`,
        page.from_cache ? h("span", { class: "nyx-badge" }, "cached") : null)), list);
  }

  function renderFile(page) {
    const button = h("button", { type: "button", class: "nyx-btn nyx-btn-primary", id: "web-file-download" }, "download into my workspace");
    button.addEventListener("click", () => startDownload(page.url, "file", page.filename));
    els.view.append(h("div", { class: "nyx-web-file" },
      h("div", { class: "nyx-web-file-icon", "aria-hidden": "true" }, (page.filename.split(".").pop() || "file").slice(0, 5).toUpperCase()),
      h("div", { class: "min-w-0 flex-1 space-y-1" },
        h("h1", { class: "nyx-web-title !text-[20px] break-all" }, page.filename || page.url),
        h("p", { class: "text-dim" }, `this address is a file (${page.mime || "unknown type"}${page.size ? ` · ${fmtBytes(page.size)}` : ""}) — reader mode does not open files.`),
        h("p", { class: "text-[11.5px] text-mute" }, "Downloads are malware-scanned first; executables are refused and anything suspicious is quarantined. They land in workspace/downloads."),
        h("div", { class: "flex flex-wrap gap-2 pt-1" }, button,
          h("a", { href: page.url, target: "_blank", rel: "noopener noreferrer", class: "nyx-btn nyx-web-external" }, "open in a real browser tab")))));
  }

  function renderPage(tab) {
    const page = tab.page;
    clear(els.view);
    if (page.kind === "internal") {
      renderInternal(tab);
      return;
    }
    if (page.kind === "search") {
      renderSearch(page);
      return;
    }
    if (page.kind === "file") {
      renderFile(page);
      return;
    }
    if (page.kind === "saved") {
      renderSaved(tab);
      return;
    }
    const meta = [page.site, page.words ? `${page.words.toLocaleString()} words` : "", page.reading_minutes ? `${page.reading_minutes} min read` : ""].filter(Boolean).join(" · ");
    const article = h("article", { class: "nyx-md nyx-web-article" });
    renderInto(article, page.markdown || "_(this page has no readable text)_");
    els.view.append(h("header", { class: "nyx-web-head" },
      h("h1", { class: "nyx-web-title" }, page.title),
      h("div", { class: "nyx-web-meta" }, meta,
        page.status >= 400 ? h("span", { class: "nyx-badge nyx-badge-warn" }, `HTTP ${page.status}`) : null,
        page.from_cache ? h("span", { class: "nyx-badge" }, "cached") : null,
        tab.private ? h("span", { class: "nyx-badge" }, "private") : null),
      page.description ? h("p", { class: "nyx-web-desc" }, page.description) : null), article);
    if (page.truncated) els.view.append(h("p", { class: "nyx-note" }, "This page is very long: reader mode shows its first part."));
  }

  // --------------------------------------------------- internal pages
  function rowLink(url, title) {
    return h("a", { href: url, class: "nyx-web-row-link", title: url }, title || url);
  }

  function dropRow(view, row) { // a deleted row; its heading goes with the last one below it
    const group = row.parentNode;
    if (!group) return;
    row.remove();
    if (group !== view.list && !group.firstChild) group.parentNode.remove();
    if (!view.list.querySelector("li")) view.pages.refresh(); // none of the loaded rows is left: what comes next, if anything
  }

  async function deleteVisit(row) {
    try {
      await api(`/api/browser/history/${row.dataset.id}`, { method: "DELETE" });
    } catch (err) {
      if (err.status !== 404) { // 404: it is gone already
        errorToast(err);
        return;
      }
    }
    dropRow(views.history, row);
  }

  function visitRow(visit) {
    const remove = h("button", { type: "button", class: "nyx-web-row-x", "aria-label": `delete ${visit.title} from history` }, "×");
    remove.addEventListener("click", () => deleteVisit(row));
    const row = h("li", { class: "nyx-web-hrow", dataset: { id: String(visit.id), url: visit.url, title: visit.title } },
      h("span", { class: "nyx-web-row-time" }, timeOf(visit.last_visit)),
      h("div", { class: "min-w-0 flex-1" }, rowLink(visit.url, visit.title), h("div", { class: "nyx-web-row-sub" }, `${hostOf(visit.url)}${visit.visits > 1 ? ` · ${visit.visits} visits` : ""}`)),
      remove);
    return row;
  }

  function buildHistory() {
    const box = h("div", { class: "nyx-web-internal" });
    const search = h("input", { class: "nyx-input", type: "search", placeholder: "search history…", "aria-label": "search history" });
    const ranges = [["hour", "last hour"], ["today", "today"], ["all", "everything"]].map(([range, label]) => {
      const button = h("button", { type: "button", class: "nyx-btn nyx-btn-sm nyx-btn-ghost" }, `clear ${label}`);
      button.addEventListener("click", async () => {
        if (!(await confirmDialog({ title: "clear history", text: `Delete your browsing history from ${label === "everything" ? "all time" : label}? Bookmarks and downloads are kept.`, confirm: "delete", danger: true }))) return;
        try {
          const result = await api("/api/browser/history/clear", { method: "POST", body: { range, tz_offset: new Date().getTimezoneOffset() } });
          toast(`${result.deleted} entr${result.deleted === 1 ? "y" : "ies"} deleted`, "ok");
        } catch (err) {
          errorToast(err);
        }
        pages.refresh();
      });
      return button;
    });
    const list = h("div", { class: "space-y-3", id: "web-history-list" });
    box.append(h("header", { class: "nyx-web-head" }, h("h1", { class: "nyx-web-title" }, "History"),
      h("div", { class: "nyx-web-meta" }, "pages you opened (never private tabs) · stored on your NEURONYX server")),
    h("div", { class: "flex flex-wrap items-center gap-2" }, search, ...ranges), list);
    let query = "";
    const days = groupedRows(list);
    const pages = pager({
      after: list,
      load: (cursor, signal) => api(`/api/browser/history?limit=50&q=${encodeURIComponent(query)}${cursorParam(cursor)}`, { signal }),
      render: (page, first) => {
        if (first) days.clear();
        for (const visit of page.visits) days.add(dayKey(visit.last_visit), dayLabel(visit.last_visit), visitRow(visit));
        if (first && !page.visits.length) list.append(h("p", { class: "text-mute" }, query ? "nothing matches" : "no history yet"));
      },
    });
    let timer = null;
    search.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        query = search.value.trim();
        pages.reset();
      }, 200);
    });
    return { box, list, pages,
      opened() {
        clearTimeout(timer);
        search.value = "";
        query = "";
      } };
  }

  function bookmarkRow(mark) {
    const edit = h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm !px-1.5", "aria-label": `edit ${mark.title}` }, "edit");
    edit.addEventListener("click", () => editBookmark(mark.url, mark.title));
    const remove = h("button", { type: "button", class: "nyx-web-row-x", "aria-label": `delete bookmark ${mark.title}` }, "×");
    remove.addEventListener("click", () => removeBookmark(mark));
    return h("li", { class: "nyx-web-brow", dataset: { id: String(mark.id), url: mark.url, title: mark.title } },
      h("span", { class: "nyx-web-row-time" }, "★"),
      h("div", { class: "min-w-0 flex-1" }, rowLink(mark.url, mark.title),
        h("div", { class: "nyx-web-row-sub" }, hostOf(mark.url), mark.summary ? h("span", { class: "nyx-badge ml-1.5" }, "summary") : null)),
      edit, remove);
  }

  function buildBookmarks() {
    const box = h("div", { class: "nyx-web-internal" });
    const file = h("input", { type: "file", accept: ".html,.htm,text/html", class: "hidden", "aria-label": "bookmarks file" });
    const importButton = h("button", { type: "button", class: "nyx-btn nyx-btn-sm" }, "import (browser bookmarks .html)");
    importButton.addEventListener("click", () => file.click());
    file.addEventListener("change", async () => {
      const picked = file.files && file.files[0];
      if (!picked) return;
      const form = new FormData();
      form.append("file", picked, picked.name);
      try {
        const result = await api("/api/browser/bookmarks/import", { method: "POST", form });
        toast(`imported ${result.added} new and ${result.updated} updated bookmark(s)`, "ok");
      } catch (err) {
        errorToast(err, "import failed");
      }
      file.value = "";
      for (const tab of tabs) tab.mark = null; // any page may be bookmarked now
      updateStar();
      loadMarks();
      pages.refresh();
    });
    const meta = h("div", { class: "nyx-web-meta" });
    const search = h("input", { class: "nyx-input !w-56", type: "search", placeholder: "search bookmarks…", "aria-label": "search bookmarks" });
    const folder = h("select", { class: "nyx-input !w-auto max-w-[14rem]", "aria-label": "folder" }); // "" = all, "/" = the bar, "/name"
    const list = h("div", { class: "space-y-4", id: "web-marks-list" });
    box.append(h("header", { class: "nyx-web-head" }, h("h1", { class: "nyx-web-title" }, "Bookmarks"), meta),
      h("div", { class: "flex flex-wrap items-center gap-2" }, search, folder,
        h("a", { href: "/api/browser/bookmarks/export", class: "nyx-btn nyx-btn-sm", download: "", "data-no-pjax": "" }, "export (.html, works in every browser)"),
        importButton, file), list);
    let query = "";
    const groups = groupedRows(list);
    const pages = pager({
      after: list,
      load: (cursor, signal) => {
        const only = folder.value ? `&folder=${encodeURIComponent(folder.value.slice(1))}` : "";
        return api(`/api/browser/bookmarks?limit=50&q=${encodeURIComponent(query)}${only}${cursorParam(cursor)}`, { signal });
      },
      render: (page, first) => {
        if (first) {
          groups.clear();
          marks.rows.clear();
          if (!query && !folder.value && !(page.bookmarks.length && !page.bookmarks[0].folder)) {
            groups.add("", "Bookmarks bar", h("li", { class: "text-mute" }, "nothing here yet — press B on a page"));
          } else if (!page.bookmarks.length) list.append(h("p", { class: "text-mute" }, query ? "nothing matches" : "nothing in this folder"));
        }
        for (const mark of page.bookmarks) {
          marks.rows.set(mark.id, mark);
          groups.add(mark.folder, mark.folder || "Bookmarks bar", bookmarkRow(mark));
        }
      },
    });
    let timer = null;
    search.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        query = search.value.trim();
        pages.reset();
      }, 200);
    });
    folder.addEventListener("change", () => pages.reset());
    function paintFolders(chosen = folder.value) {
      const name = chosen.slice(1);
      const names = name && !marks.folders.includes(name) ? [...marks.folders, name] : marks.folders;
      clear(folder).append(h("option", { value: "" }, "all folders"), h("option", { value: "/" }, "bookmarks bar"), ...names.map((f) => h("option", { value: `/${f}` }, f)));
      folder.value = chosen;
      meta.textContent = `${marks.total} bookmark(s) · folders are one level deep · an empty folder means the bookmarks bar`;
    }
    return { box, list, pages, paintFolders,
      opened() {
        clearTimeout(timer);
        search.value = "";
        query = "";
        paintFolders(marks.open ? `/${marks.open}` : "");
        marks.open = "";
        marks.rows.clear();
      },
      shown: loadMarks };
  }

  function statusChip(row) {
    const cls = { stored: "nyx-badge-ok", quarantined: "nyx-badge-warn", refused: "nyx-badge-bad", failed: "nyx-badge-bad", cancelled: "" }[row.status] || "nyx-badge-arch";
    return h("span", { class: `nyx-badge ${cls}` }, row.status);
  }

  const downloadEl = (id) => views.downloads.list.querySelector(`.nyx-web-drow[data-id="${id}"]`);

  function paintDownloadRow(row) {
    const el = downloadEl(row.id);
    const bar = el.querySelector(".nyx-progress > span");
    if (bar) bar.style.width = `${Math.max(3, row.progress || 0)}%`;
    const note = el.querySelector(".nyx-web-dl-note");
    if (note && row.note) note.textContent = row.note;
    el.querySelector(".nyx-web-row-sub").textContent = downloadSub(row);
  }

  function downloadButtons(row) {
    const out = [];
    const button = (label, action, cls = "nyx-btn-ghost") => {
      const b = h("button", { type: "button", class: `nyx-btn nyx-btn-sm ${cls}` }, label);
      b.addEventListener("click", () => downloadAction(row, action));
      return b;
    };
    if (row.active) out.push(button("cancel", "cancel"));
    if (row.status === "failed" || row.status === "cancelled") out.push(button("retry", "retry"));
    if (row.open_url) out.push(h("a", { href: row.open_url, class: "nyx-btn nyx-btn-sm nyx-btn-primary" }, "open"));
    if (row.files_url) out.push(h("a", { href: row.files_url, class: "nyx-btn nyx-btn-sm" }, "show in Files"));
    if (row.save_url) out.push(h("a", { href: row.save_url, class: "nyx-btn nyx-btn-sm", download: "", "data-no-pjax": "" }, "save to this device"));
    if (!row.active) out.push(button("remove from list", "remove"));
    return out;
  }

  function downloadSub(row) {
    const size = row.total ? `${fmtBytes(row.size || 0)} of ${fmtBytes(row.total)}` : row.size ? fmtBytes(row.size) : "";
    return `${hostOf(row.url)} · ${fmtRelative(row.created_at)}${size ? ` · ${size}` : ""}`;
  }

  function downloadRow(row) {
    return h("li", { class: "nyx-web-drow", dataset: { id: String(row.id) } },
      h("div", { class: "min-w-0 flex-1 space-y-1" },
        h("div", { class: "flex items-center gap-2" }, h("strong", { class: "truncate" }, row.filename || hostOf(row.url) || row.url), statusChip(row),
          row.kind !== "file" ? h("span", { class: "nyx-badge" }, row.kind === "page" ? "page (.md)" : "page (.html)") : null),
        h("div", { class: "nyx-web-row-sub truncate", title: row.url }, downloadSub(row)),
        row.active ? h("div", { class: "nyx-progress" }, h("span", { style: { width: `${Math.max(3, row.progress || 0)}%` } })) : null,
        row.active ? h("div", { class: "nyx-web-dl-note text-[11px] text-dim" }, row.note || row.status) : null,
        row.error ? h("div", { class: "text-[11.5px] text-warn" }, row.error) : null,
        h("div", { class: "flex flex-wrap gap-1.5 pt-0.5" }, downloadButtons(row))));
  }

  function buildDownloads() {
    const box = h("div", { class: "nyx-web-internal" });
    const clearButton = h("button", { type: "button", class: "nyx-btn nyx-btn-sm nyx-btn-ghost" }, "clear finished");
    clearButton.addEventListener("click", clearDownloads);
    const list = h("ul", { class: "nyx-web-rows", id: "web-dl-list" });
    box.append(h("header", { class: "nyx-web-head" }, h("h1", { class: "nyx-web-title" }, "Downloads"),
      h("div", { class: "nyx-web-meta" }, "malware-scanned into workspace/downloads · removing a row keeps the file (delete it in Files → recycle bin)")),
    h("div", { class: "flex gap-2" }, clearButton), list);
    const pages = pager({
      after: list,
      load: (cursor, signal) => api(`/api/browser/downloads?limit=50${cursorParam(cursor)}`, { signal }),
      render: (page, first) => {
        if (first) {
          clear(list);
          downloads.rows.clear();
        }
        for (const row of page.downloads) {
          downloads.rows.set(row.id, row);
          if (row.active) downloads.running.set(row.id, row); // so the poll also corrects an answer that was already out of date
          watchDownload(row);
          list.append(downloadRow(row));
        }
        if (first && !page.downloads.length) list.append(h("li", { class: "text-mute" }, "no downloads yet — open a file link and choose download"));
        paintIndicator();
      },
    });
    return { box, list, pages, opened: () => downloads.rows.clear(), shown: pollDownloads };
  }

  const BUILD = { history: buildHistory, bookmarks: buildBookmarks, reading: buildReading, downloads: buildDownloads };

  function renderInternal(tab) {
    const { name } = tab.page;
    if (!views[name]) views[name] = BUILD[name]();
    const view = views[name];
    const again = view.page === tab.page && !(name === "bookmarks" && marks.open); // back from another tab, or a reload
    view.page = tab.page;
    clear(els.view).append(view.box);
    if (again) view.pages.refresh(); // the pages loaded so far, with what changed
    else {
      if (view.opened) view.opened();
      const wait = h(view.list.tagName === "UL" ? "li" : "p", { class: "text-mute" }, "loading…");
      clear(view.list).append(wait);
      view.pages.reset().then(() => wait.remove()); // (still there if it could not be loaded: the button then says so)
    }
    if (view.shown) view.shown();
  }

  function showTab(tab) {
    if (isLive(tab) && engine.available) {
      ensureLink();
      els.scroll.hidden = true;
      view.show(tab.engine);
      syncAddress(tab);
      setButtons();
      paintAi();
      shield.paint();
      clearTimeout(keyTimer);
      keyTimer = setTimeout(() => keyTool.refresh(), 300);
      return;
    }
    if (view) view.hide();
    els.scroll.hidden = false;
    if (tab.mode === "live" && !tab.engine && engine.available && isWeb(current(tab) || "") && tab.status !== "loading") {
      load(tab, current(tab), { push: false }); // a live tab after a reload (or after its engine tab closed): open it again
      return;
    }
    if (current(tab) === HOME || (!current(tab) && tab.status !== "loading")) renderHome(tab);
    else if (tab.status === "loading") renderLoading(tab);
    else if (tab.page) renderPage(tab);
    else if (tab.status === "error") renderError(tab);
    else {
      load(tab, current(tab), { push: false }); // restored after a reload: fetched on first view (cache = instant)
      return;
    }
    syncAddress(tab);
    setButtons();
    paintAi();
    shield.paint();
    const article = els.view.querySelector(".nyx-web-article");
    if (article && tab.page) {
      speech.rebind(article, readKey(tab));
      translator.rendered(tab);
    }
    if (tab.restoreReading && isSaved(tab)) {
      // back to where you were in this saved copy, once the fonts are in (they change the height of the text)
      document.fonts.ready.then(() => requestAnimationFrame(() => {
        if (tab.id !== activeId || !tab.restoreReading || !isSaved(tab)) return;
        tab.restoreReading = false;
        tab.restoring = true; // the scroll this causes is not reading
        const room = els.scroll.scrollHeight - els.scroll.clientHeight;
        els.scroll.scrollTop = tab.page.progress > 0 && room > 0 ? Math.round(tab.page.progress * room) : 0;
        requestAnimationFrame(() => {
          tab.restoring = false;
        });
      }));
      return;
    }
    requestAnimationFrame(() => {
      if (tab.id === activeId) els.scroll.scrollTop = tab.scroll || 0;
    });
  }

  function activate(id) {
    const tab = tabs.find((t) => t.id === id);
    if (!tab) return;
    const previous = active();
    if (previous && previous.id !== id) {
      if (progress.tab === previous) flushProgress();
      previous.scroll = els.scroll.scrollTop;
    }
    activeId = id;
    renderStrip();
    els.strip.querySelector(".is-active").scrollIntoView({ block: "nearest", inline: "nearest" }); // many tabs: the strip scrolls
    save();
    showTab(tab);
  }

  // -------------------------------------------------------------- loading
  async function load(tab, value, { push = true, fresh = false, reader: readerOnly = false } = {}) {
    const target = String(value || "").trim();
    if (!target || !tab) return false;
    if (progress.tab === tab) flushProgress(); // keep the reading position of the saved copy it leaves
    const seq = ++tab.seq;
    if (push) {
      tab.history = tab.history.slice(0, tab.index + 1);
      tab.history.push(target);
      if (tab.history.length > MAX_HISTORY) tab.history.shift();
      tab.index = tab.history.length - 1;
    }
    const web = !(target === HOME || INTERNAL[target] || target.startsWith(SAVED) || target.startsWith("about:"));
    if (web && !readerOnly && engine.available && (tab.mode === "live" || !tab.page || tab.page.kind !== "page" || push)) {
      tab.mode = "live";
      tab.status = "loading";
      tab.error = "";
      tab.title = target;
      renderStrip();
      save();
      if (tab.engine) {
        ensureLink().send({ t: "nav", tab: tab.engine, target });
        if (tab.id === activeId) showTab(tab);
        return true;
      }
      if (tab.id === activeId) {
        if (view) view.hide();
        els.scroll.hidden = false;
        renderLoading(tab);
        syncAddress(tab);
        setButtons();
      }
      const ok = await liveOpen(tab, target);
      if (ok === true && tab.mode === "live") {
        renderStrip();
        save();
        if (tab.id === activeId) showTab(tab);
      } else if (!ok && tab.status === "error" && tab.id === activeId) {
        renderStrip();
        showTab(tab);
      }
      return ok;
    }
    if (web) tab.mode = "reader";
    else tab.mode = tab.engine ? "reader" : tab.mode === "live" ? "reader" : tab.mode;
    if (target === HOME || INTERNAL[target]) {
      tab.page = target === HOME ? null : { kind: "internal", name: INTERNAL[target], url: "" };
      tab.status = "idle";
      tab.error = "";
      tab.title = target === HOME ? (tab.private ? "private tab" : "new tab") : INTERNAL_TITLES[INTERNAL[target]];
      renderStrip();
      save();
      if (tab.id === activeId) showTab(tab);
      return true;
    }
    tab.status = "loading";
    tab.error = "";
    tab.title = tab.page && !push ? tab.title : target;
    renderStrip();
    save();
    if (tab.id === activeId) {
      renderLoading(tab);
      syncAddress(tab);
      setButtons();
      paintAi();
    }
    let ok = false;
    const savedId = savedIdOf(target);
    try {
      if (savedId < 0) throw new Error("that reading-list address is not valid");
      const page = savedId
        ? { ...(await api(`/api/browser/reading-list/${savedId}`)), kind: "saved" }
        : await api("/api/browser/open", { method: "POST", body: { target, fresh, private: tab.private } });
      if (disposed || seq !== tab.seq) return false;
      tab.page = page;
      tab.status = "ready";
      tab.title = page.kind === "search" ? `search: ${page.query}` : page.title || page.url;
      tab.history[tab.index] = page.kind === "search" ? page.query : page.kind === "saved" ? target : page.url; // the address after redirects
      tab.scroll = 0;
      tab.restoreReading = page.kind === "saved";
      if (page.kind === "saved" && page.summary) { // the summary kept with the item shows next to it
        const entry = aiFor(tab, page.url);
        if (!entry.summary || entry.summary.status !== "running") entry.summary = { text: page.summary, status: "done", note: "", pct: 100, stream: null };
      }
      if ((page.kind === "page" || page.kind === "text") && !tab.private) remember(page);
      ok = true;
    } catch (err) {
      if (disposed || seq !== tab.seq) return false;
      tab.page = null;
      tab.status = "error";
      tab.error = err.message || String(err);
      tab.title = target;
    }
    renderStrip();
    save();
    if (tab.id === activeId) showTab(tab);
    return ok;
  }

  function step(delta) {
    const tab = active();
    if (!tab) return;
    if (isLive(tab) && tab.live && (delta < 0 ? tab.live.back : tab.live.forward)) {
      link.send({ t: delta < 0 ? "back" : "forward", tab: tab.engine });
      return;
    }
    const index = tab.index + delta;
    if (index < 0 || index >= tab.history.length) return;
    tab.index = index;
    load(tab, tab.history[index], { push: false });
  }

  function reload() {
    const tab = active();
    if (!tab || !current(tab) || current(tab) === HOME) return;
    if (isLive(tab)) {
      link.send({ t: "reload", tab: tab.engine });
      return;
    }
    if (INTERNAL[current(tab)]) {
      renderInternal(tab);
      return;
    }
    load(tab, current(tab), { push: false, fresh: true });
  }

  function goHome() {
    const tab = active();
    if (tab && current(tab) !== HOME) load(tab, HOME);
    els.address.focus();
  }

  function openInternal(address) {
    const tab = active();
    if (!tab) return;
    if (current(tab) === address) {
      reload();
      return;
    }
    load(tab, address);
  }

  // ----------------------------------------------------------------- tabs
  function newTab(value = "", { focus = true, priv = false } = {}) {
    if (tabs.length >= MAX_TABS) {
      toast(`at most ${MAX_TABS} tabs are open - close one first`, "warn");
      return Promise.resolve(null);
    }
    const tab = makeTab([], -1, "", { priv });
    const here = tabs.findIndex((t) => t.id === activeId);
    if (!value || here < 0) tabs.push(tab); // a blank new tab goes to the end
    else {
      // like browsers: links open to the right of their page, after the tabs it already opened (in order)
      let at = here + 1;
      while (at < tabs.length && tabs[at].opener === activeId) at += 1;
      tab.opener = activeId;
      tabs.splice(at, 0, tab);
    }
    if (focus) activate(tab.id);
    else {
      renderStrip();
      save();
    }
    if (!value) {
      if (focus) els.address.focus();
      return Promise.resolve(tab);
    }
    return load(tab, value).then(() => tab);
  }

  function stopStreams(tab) {
    for (const entry of tab.ai.values()) {
      for (const slot of [entry.summary, entry.answer]) if (slot && slot.stream) slot.stream.close();
    }
  }

  function closeTab(id) {
    const index = tabs.findIndex((t) => t.id === id);
    if (index < 0) return;
    const tab = tabs.splice(index, 1)[0];
    stopStreams(tab);
    if (tab.engine && link) link.send({ t: "close", tab: tab.engine });
    if (tab.history.some((entry) => entry && entry !== HOME) && !tab.private) {
      closed.push({ title: tab.title, history: tab.history, index: tab.index });
      while (closed.length > MAX_CLOSED) closed.shift();
      storage.set(CLOSED_KEY, closed);
    }
    if (!tabs.length) tabs.push(makeTab());
    if (tab.id === activeId) {
      activeId = (tabs[index] || tabs[index - 1] || tabs[0]).id;
      renderStrip();
      save();
      showTab(active());
      return;
    }
    renderStrip();
    save();
  }

  function closeOthers(keep) {
    for (const tab of tabs.filter((t) => t.id !== keep.id)) closeTab(tab.id);
  }

  function closeRight(of) {
    const index = tabs.findIndex((t) => t.id === of.id);
    for (const tab of tabs.slice(index + 1)) closeTab(tab.id);
  }

  function reopen() {
    const last = closed.pop();
    storage.set(CLOSED_KEY, closed);
    if (!last) {
      toast("no closed tabs to reopen", "info");
      return;
    }
    if (tabs.length >= MAX_TABS) {
      closed.push(last);
      toast(`at most ${MAX_TABS} tabs are open - close one first`, "warn");
      return;
    }
    const tab = makeTab(last.history, last.index, last.title);
    tabs.splice(tabs.findIndex((t) => t.id === activeId) + 1, 0, tab);
    activate(tab.id);
  }

  function duplicate(source) {
    if (tabs.length >= MAX_TABS) {
      toast(`at most ${MAX_TABS} tabs are open - close one first`, "warn");
      return;
    }
    const tab = makeTab(source.history, source.index, source.title, { priv: source.private });
    tabs.splice(tabs.findIndex((t) => t.id === source.id) + 1, 0, tab);
    activate(tab.id);
  }

  function cycle(delta) {
    if (tabs.length < 2) return;
    const index = tabs.findIndex((t) => t.id === activeId);
    activate(tabs[(index + delta + tabs.length) % tabs.length].id);
  }

  // ------------------------------------------------------------------- AI
  function followJob(jobId, slot, tab, onResult = null) {
    let frame = 0;
    const repaint = () => {
      frame = 0;
      if (!disposed && tab.id === activeId) paintAi();
    };
    const later = () => {
      if (!frame) frame = requestAnimationFrame(repaint);
    };
    return new JobStream(jobId, {
      progress: (d) => {
        slot.pct = d.pct;
        slot.note = d.note || "";
        later();
      },
      delta: (d) => {
        slot.text += d.text;
        later();
      },
      result: (r) => {
        slot.text = r.summary || r.answer || slot.text;
        if (onResult) onResult(r);
      },
      error: (d) => {
        slot.status = "error";
        slot.text = slot.text || `✗ ${(d && d.error) || "failed"}`;
        later();
      },
      end: (d) => {
        if (slot.status !== "error") slot.status = d && d.status === "succeeded" ? "done" : "error";
        slot.stream = null;
        later();
      },
    });
  }

  function paintSlot(box, slot, empty) {
    box.hidden = !slot;
    if (!slot) return;
    renderInto(box, slot.text || (slot.status === "running" ? `_${slot.note || "working"}…_` : empty));
    box.classList.toggle("nyx-cursor", slot.status === "running" && !!slot.text);
  }

  function paintAi() {
    const tab = active();
    const url = pageUrl(tab);
    const entry = url ? tab.ai.get(url) : null;
    const summary = entry ? entry.summary : null;
    const answer = entry ? entry.answer : null;
    paintSlot(els.summary, summary, "_no summary_");
    if (answer) paintSlot(els.answer, { ...answer, text: answer.text ? `**Q:** ${answer.question}\n\n${answer.text}` : "" }, "_no answer_");
    else paintSlot(els.answer, null, "");
    const running = summary && summary.status === "running";
    els.progress.hidden = !running;
    if (running) els.progress.firstChild.style.width = `${summary.pct || 3}%`;
    els.aiNote.textContent = running ? summary.note || "summarizing…" : summary && summary.status === "done" ? "summary ready" : "";
    setButtons();
  }

  function summarize(tab = active()) {
    const url = pageUrl(tab);
    if (!url) return;
    const entry = aiFor(tab, url);
    if (entry.summary && entry.summary.status === "running") return;
    entry.summary = { text: "", status: "running", note: "starting", pct: 2, stream: null };
    if (tab.id === activeId) paintAi();
    const saved = isSaved(tab); // a saved copy is summarized offline; the summary is kept with the item
    const page = tab.page;
    const liveBody = { ...(isLive(tab) ? { tab: tab.engine } : {}), ...(translator.active ? { answer_in: translator.target() } : {}) };
    api(saved ? `/api/browser/reading-list/${page.id}/summarize` : "/api/browser/summarize", { method: "POST", body: saved ? {} : { url, private: tab.private, ...liveBody } })
      .then(({ job_id: jobId }) => {
        entry.summary.stream = followJob(jobId, entry.summary, tab, (result) => {
          if (saved) page.summary = result.summary || page.summary;
          if (readingShown()) refreshReadingList();
        });
      })
      .catch((err) => {
        Object.assign(entry.summary, { status: "error", text: `✗ ${err.message}` });
        if (tab.id === activeId) paintAi();
      });
  }

  function ask(question) {
    const tab = active();
    const url = pageUrl(tab);
    const text = question.trim();
    if (!url || text.length < 2) return;
    const entry = aiFor(tab, url);
    if (entry.answer && entry.answer.stream) entry.answer.stream.close();
    entry.answer = { question: text, text: "", status: "running", note: "reading", pct: 2, stream: null };
    paintAi();
    api("/api/browser/ask", { method: "POST", body: { url, question: text, private: tab.private, ...(isSaved(tab) ? { item_id: tab.page.id } : {}), ...(isLive(tab) ? { tab: tab.engine } : {}), ...(translator.active ? { answer_in: translator.target() } : {}) } })
      .then(({ job_id: jobId }) => {
        entry.answer.stream = followJob(jobId, entry.answer, tab);
      })
      .catch((err) => {
        Object.assign(entry.answer, { status: "error", text: `✗ ${err.message}` });
        if (tab.id === activeId) paintAi();
      });
  }

  // -------------------------------------------------------- page actions
  async function saveNote(tab = active()) {
    if (!pageUrl(tab)) return;
    let page = tab && tab.page;
    try {
      page = await readerPageOf(tab); // a live page: its rendered text
    } catch (err) {
      errorToast(err, "note not saved");
      return;
    }
    const summary = summaryFor(tab, page.url);
    const body = [`Source: ${page.url}`, `Saved from the built-in browser on ${new Date().toLocaleString()}.`, "",
      summary ? `## Summary\n\n${summary}\n` : (page.description ? `> ${page.description}\n` : ""),
      "## Page", "", (page.markdown || "").slice(0, 60000)].join("\n");
    try {
      await api("/api/notes", { method: "POST", body: { title: (page.title || page.url).slice(0, 200), body } });
      toast("saved to your notes", "ok");
    } catch (err) {
      errorToast(err, "note not saved");
    }
  }

  function sendToChat(tab = active()) {
    const url = pageUrl(tab);
    if (!url) return;
    const page = isLive(tab) ? { url, title: titleOf(tab), description: "" } : tab.page;
    const about = summaryFor(tab, page.url) || page.description || "";
    const prompt = `About this page: ${page.title}\n${page.url}\n\n${about}${about ? "\n\n" : ""}`;
    follow(`/chat?prompt=${encodeURIComponent(prompt.slice(0, 6000))}`);
  }

  function openOriginal(url) {
    if (url && isWeb(url)) window.open(url, "_blank", "noopener,noreferrer");
  }

  // --------------------------------------------------------- suggestions
  function hideSuggest() {
    els.suggest.hidden = true;
    els.address.setAttribute("aria-expanded", "false");
    suggest.items = [];
    suggest.index = -1;
  }

  function paintSuggest() {
    clear(els.suggest);
    suggest.items.forEach((item, index) => {
      const li = h("li", { role: "option", class: `nyx-web-sug ${index === suggest.index ? "is-on" : ""}`, "aria-selected": String(index === suggest.index), dataset: { index: String(index) } },
        h("span", { class: "nyx-web-sug-kind" }, item.kind === "bookmark" ? "★" : "↺"),
        h("span", { class: "min-w-0 flex-1 truncate" }, item.title || item.url), h("span", { class: "nyx-web-sug-url" }, hostOf(item.url)));
      li.addEventListener("mousedown", (event) => {
        event.preventDefault(); // before the input loses focus
        hideSuggest();
        load(active(), item.url);
        els.address.blur();
      });
      els.suggest.append(li);
    });
    els.suggest.hidden = !suggest.items.length;
    els.address.setAttribute("aria-expanded", String(!!suggest.items.length));
  }

  async function updateSuggest() {
    const value = els.address.value.trim();
    const seq = ++suggest.seq;
    if (value.length < 2 || (active() && active().private)) {
      hideSuggest();
      return;
    }
    try {
      const result = await api(`/api/browser/suggest?q=${encodeURIComponent(value)}`);
      if (seq !== suggest.seq || document.activeElement !== els.address) return;
      suggest.items = result.suggestions || [];
      suggest.index = -1;
      paintSuggest();
    } catch {
      hideSuggest();
    }
  }

  els.address.addEventListener("input", () => {
    clearTimeout(suggest.timer);
    suggest.timer = setTimeout(updateSuggest, 120);
  });
  els.address.addEventListener("keydown", (event) => {
    if (els.suggest.hidden || !suggest.items.length) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const size = suggest.items.length;
      suggest.index = event.key === "ArrowDown" ? (suggest.index + 1) % size : (suggest.index - 1 + size) % size;
      paintSuggest();
    } else if (event.key === "Enter" && suggest.index >= 0) {
      event.preventDefault();
      const item = suggest.items[suggest.index];
      hideSuggest();
      load(active(), item.url);
      els.address.blur();
    } else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      hideSuggest();
    }
  });
  els.address.addEventListener("blur", () => setTimeout(hideSuggest, 120));
  // like browsers: the first click into the address bar selects the whole address (typing replaces it)
  let focusClick = false;
  els.address.addEventListener("mousedown", () => {
    focusClick = document.activeElement !== els.address;
  });
  els.address.addEventListener("mouseup", (event) => {
    if (!focusClick) return;
    focusClick = false;
    event.preventDefault();
    els.address.select();
  });

  // --------------------------------------------------------------- events
  els.form.addEventListener("submit", (event) => {
    event.preventDefault();
    const value = els.address.value.trim();
    if (!value) return;
    hideSuggest();
    els.address.blur();
    load(active(), value);
  });
  els.back.addEventListener("click", () => step(-1));
  els.forward.addEventListener("click", () => step(1));
  els.reload.addEventListener("click", reload);
  els.home.addEventListener("click", goHome);
  els.star.addEventListener("click", () => {
    const tab = active();
    if (pageUrl(tab)) editBookmark(pageUrl(tab), titleOf(tab));
  });
  els.dl.addEventListener("click", () => openInternal("about:downloads"));
  els.later.addEventListener("click", () => saveForLater());
  els.rl.addEventListener("click", () => openInternal("about:reading-list"));
  els.aa.addEventListener("click", toggleAa);
  els.scroll.addEventListener("scroll", queueProgress, { passive: true });
  els.summarize.addEventListener("click", () => summarize());
  els.askForm.addEventListener("submit", (event) => {
    event.preventDefault();
    ask(els.question.value);
    els.question.value = "";
  });
  els.note.addEventListener("click", () => saveNote());
  els.chat.addEventListener("click", () => sendToChat());
  els.original.addEventListener("click", () => openOriginal(anyUrl(active())));
  els.copy.addEventListener("click", () => copyText(pageUrl(active())).then(() => toast("link copied", "ok", 1200)));

  // links inside a page, the bookmarks bar and the lists: click = this tab; Ctrl / middle click = a new background
  // tab; Shift = a new tab. Links marked nyx-web-external (and normal app links like "open" / "show in Files") are left alone.
  function linkTarget(event) {
    const link = event.target.closest("a[href]");
    if (!link || link.classList.contains("nyx-web-external") || link.hasAttribute("download")) return null;
    const href = link.getAttribute("href") || "";
    if (link.dataset.internal !== undefined && href.startsWith("about:")) return href; // our own lists (saved copies)
    return isWeb(href) ? href : null;
  }
  for (const root of [els.view, els.bar]) {
    root.addEventListener("click", (event) => {
      const href = linkTarget(event);
      if (!href || event.defaultPrevented || event.button !== 0 || event.altKey) return;
      event.preventDefault();
      if (event.ctrlKey || event.metaKey) newTab(href, { focus: event.shiftKey, priv: !!(active() && active().private) });
      else if (event.shiftKey) newTab(href, { priv: !!(active() && active().private) });
      else load(active(), href);
    });
    root.addEventListener("mousedown", (event) => {
      if (event.button === 1 && event.target.closest("a[href]")) event.preventDefault();
    });
    root.addEventListener("auxclick", (event) => {
      const href = event.button === 1 ? linkTarget(event) : null;
      if (!href) return;
      event.preventDefault();
      newTab(href, { focus: false, priv: !!(active() && active().private) });
    });
  }

  function linkItems(href, label) {
    const picture = label.startsWith("image:");
    return [
      { header: picture ? "picture" : "link" },
      { label: "open here", icon: "forward", action: () => load(active(), href) },
      { label: "open in a new private tab", icon: "privacy", action: () => newTab(href, { priv: true }) },
      { label: "open in a new tab", icon: "plus-math", action: () => newTab(href) },
      { label: "open in a real browser tab", icon: "external-link", action: () => openOriginal(href) },
      { label: "copy link", icon: "link", action: () => copyText(href).then(() => toast("link copied", "ok", 1200)) },
      "-",
      { label: picture ? "save picture into my workspace" : "download link into my workspace", icon: "download", action: () => startDownload(href) },
      picture ? null : { label: "save link for later (reading list)", icon: "read", action: () => saveForLater(href) },
      picture ? null : { label: "summarize that page", icon: "summary-list", action: () => newTab(href).then((tab) => tab && tab.page && summarize(tab)) },
    ];
  }

  function rowItems(row) {
    const url = row.dataset.url;
    const items = [
      { label: "open", icon: "forward", action: () => load(active(), url) },
      { label: "open in a new tab", icon: "plus-math", action: () => newTab(url) },
      { label: "copy link", icon: "link", action: () => copyText(url).then(() => toast("link copied", "ok", 1200)) },
    ];
    if (row.classList.contains("nyx-web-brow")) {
      const mark = marks.rows.get(Number(row.dataset.id));
      items.push("-", { label: "edit (rename / move)", icon: "edit", action: () => editBookmark(url, row.dataset.title) },
        { label: "delete bookmark", icon: "trash", danger: true, action: () => removeBookmark(mark) });
    } else {
      items.push("-", { label: "delete from history", icon: "trash", danger: true, action: () => deleteVisit(row) });
    }
    return items;
  }

  function downloadItems(row) {
    const item = downloads.rows.get(Number(row.dataset.id));
    if (!item) return null;
    return [
      item.open_url ? { label: "open", icon: "forward", action: () => follow(item.open_url) } : null,
      item.files_url ? { label: "show in Files", icon: "opened-folder", action: () => follow(item.files_url) } : null,
      item.save_url ? { label: "save to this device", icon: "download", href: item.save_url } : null,
      { label: "copy source link", icon: "link", action: () => copyText(item.url).then(() => toast("link copied", "ok", 1200)) },
      "-",
      item.active ? { label: "cancel", icon: "delete-sign", action: () => downloadAction(item, "cancel") } : null,
      item.status === "failed" || item.status === "cancelled" ? { label: "retry", icon: "refresh", action: () => downloadAction(item, "retry") } : null,
      item.active ? null : { label: "remove from the list (the file stays)", icon: "trash", action: () => downloadAction(item, "remove") },
    ];
  }

  function pageItems(tab) {
    const url = pageUrl(tab);
    const display = { label: "reader display (size, font, theme)…", icon: "settings", hint: "shift+a", action: openAa };
    if (!url) {
      return tab && tab.page && tab.page.kind === "file"
        ? [{ label: "download into my workspace", icon: "download", action: () => startDownload(tab.page.url, "file", tab.page.filename) },
          { label: "open in a real browser tab", icon: "external-link", action: () => openOriginal(tab.page.url) }, "-", display]
        : [display];
    }
    const mark = markOf(tab);
    const saved = isSaved(tab);
    const info = savedInfo(tab);
    return [
      saved ? { label: "load the live page", icon: "refresh", action: () => load(tab, url) } : null,
      { label: saved ? "summarize the saved copy" : "summarize this page", icon: "summary-list", hint: "s", action: () => summarize() },
      { label: "ask about this page", icon: "ask-question", hint: "a", action: () => els.question.focus() },
      "-",
      { label: info ? "save for later again (refresh the copy)" : "save for later (reading list)", icon: "read", hint: "shift+s", action: () => saveForLater() },
      info ? { label: info.read ? "mark unread" : "mark read", icon: "checked", action: () => setRead(info.id, !info.read) } : null,
      info ? { label: "remove from the reading list", icon: "trash", action: () => removeItems([info.id]) } : null,
      { label: mark ? "edit bookmark" : "bookmark this page", icon: "bookmark", hint: "b", action: () => editBookmark(url, titleOf(tab)) },
      { label: "save as note", icon: "note", hint: "n", action: () => saveNote() },
      { label: "send to chat", icon: "chat-message", hint: "c", action: () => sendToChat() },
      { label: "save this page into my workspace (.md)", icon: "download", action: () => startDownload(url, "page") },
      { label: "save the original HTML (.html)", icon: "download", action: () => startDownload(url, "html") },
      "-",
      engine.available ? { label: isLive(tab) ? "reader view" : "live page", icon: "news", hint: "shift+m", action: toggleMode } : null,
      { label: "translate this page", icon: "globe", hint: "shift+i", action: () => translator.open() },
      { label: speech.active ? "pause / resume reading" : "read aloud", icon: "speaker", hint: "shift+r", action: readAloud },
      isLive(tab) ? { label: "screenshot…", icon: "camera", hint: "shift+g", action: () => shots.menu() } : { label: "screenshot of the app", icon: "camera", action: () => shots.menu() },
      isLive(tab) ? { label: "hide a component (element picker)", icon: "cancel", hint: "shift+z", action: () => picker.start("hide") } : null,
      isLive(tab) ? { label: "picture in picture", icon: "full-screen", hint: "shift+v", action: () => openPip() } : null,
      isLive(tab) ? { label: "ad blocker for this site…", icon: "shield", hint: "shift+p", action: () => shield.open() } : null,
      isLive(tab) ? { label: "always light on this site", icon: "sun", action: () => dark.siteOverride("light") } : null,
      isLive(tab) ? { label: "always dark on this site", icon: "moon-symbol", action: () => dark.siteOverride("dark") } : null,
      isLive(tab) ? { label: "this site follows the dark-mode setting", icon: "refresh", action: () => dark.siteOverride("") } : null,
      isLive(tab) ? { label: "passwords for this site", icon: "key", hint: "shift+k", action: () => keyTool.open() } : null,
      isLive(tab) ? { label: "generate a password into the focused field", icon: "key", action: () => keyTool.generate() } : null,
      "-",
      display,
      { label: "open in a real browser tab", icon: "external-link", hint: "o", action: () => openOriginal(url) },
      { label: "copy link", icon: "link", action: () => copyText(url).then(() => toast("link copied", "ok", 1200)) },
      { label: "reload", icon: "refresh", hint: "r", action: reload },
    ];
  }

  function readingItems(row) {
    const item = reading.items.find((i) => String(i.id) === row.dataset.id);
    if (!item) return null;
    return [
      { label: "open the saved copy", icon: "read", hint: "enter", action: () => load(active(), `${SAVED}${item.id}`) },
      { label: "open the live page in a new tab", icon: "plus-math", hint: "shift+enter", action: () => newTab(item.url) },
      { label: "open in a real browser tab", icon: "external-link", action: () => openOriginal(item.url) },
      "-",
      { label: item.read ? "mark unread" : "mark read", icon: "checked", hint: "m", action: () => setRead(item.id, !item.read) },
      { label: item.summary ? "summarize the saved copy again" : "summarize the saved copy", icon: "summary-list",
        action: () => newTab(`${SAVED}${item.id}`).then((tab) => tab && isSaved(tab) && summarize(tab)) },
      { label: "copy link", icon: "link", action: () => copyText(item.url).then(() => toast("link copied", "ok", 1200)) },
      "-",
      { label: "remove from the reading list", icon: "trash", hint: "delete", danger: true, action: () => removeItems([item.id]) },
    ];
  }

  onLeave(contextMenu(els.view, null, (el, event) => {
    const row = event.target.closest(".nyx-web-hrow, .nyx-web-brow");
    if (row && els.view.contains(row)) return rowItems(row);
    const drow = event.target.closest(".nyx-web-drow");
    if (drow && els.view.contains(drow)) return downloadItems(drow);
    const rrow = event.target.closest(".nyx-web-rrow");
    if (rrow && els.view.contains(rrow)) return readingItems(rrow);
    const link = event.target.closest("a[href]");
    const href = link ? link.getAttribute("href") || "" : "";
    if (link && els.view.contains(link) && isWeb(href) && !link.classList.contains("nyx-web-external")) return linkItems(href, link.textContent.trim());
    return pageItems(active());
  }, { title: () => (active() ? active().title : "") }));

  onLeave(contextMenu(els.bar, "a.nyx-web-mark", (el) => {
    const mark = marks.bar.find((m) => String(m.id) === el.dataset.id);
    if (!mark) return null;
    return [
      { label: "open", icon: "forward", action: () => load(active(), mark.url) },
      { label: "open in a new tab", icon: "plus-math", action: () => newTab(mark.url) },
      { label: "copy link", icon: "link", action: () => copyText(mark.url).then(() => toast("link copied", "ok", 1200)) },
      "-",
      { label: "edit (rename / move)", icon: "edit", action: () => editBookmark(mark.url, mark.title) },
      { label: "delete bookmark", icon: "trash", danger: true, action: () => removeBookmark(mark) },
    ];
  }, { title: (el) => el.textContent }));

  onLeave(contextMenu(els.strip, ".nyx-web-tab", (el) => {
    const tab = tabs.find((t) => t.id === Number(el.dataset.id));
    if (!tab) return null;
    const url = pageUrl(tab);
    const index = tabs.indexOf(tab);
    return [
      { label: "reload", icon: "refresh", disabled: !current(tab) || current(tab) === HOME, action: () => {
        activate(tab.id);
        reload();
      } },
      { label: "duplicate", icon: "duplicate", action: () => duplicate(tab) },
      { label: "summarize", icon: "summary-list", disabled: !url, action: () => {
        activate(tab.id);
        summarize(tab);
      } },
      { label: markOf(tab) ? "edit bookmark" : "bookmark this page", icon: "bookmark", disabled: !url, action: () => editBookmark(url, titleOf(tab)) },
      { label: "save for later (reading list)", icon: "read", disabled: !url, action: () => saveForLater(url, tab) },
      { label: "copy link", icon: "link", disabled: !url, action: () => copyText(url).then(() => toast("link copied", "ok", 1200)) },
      { label: "open in a real browser tab", icon: "external-link", disabled: !anyUrl(tab), action: () => openOriginal(anyUrl(tab)) },
      "-",
      { label: "close", icon: "delete-sign", hint: "x", action: () => closeTab(tab.id) },
      { label: "close other tabs", disabled: tabs.length < 2, action: () => closeOthers(tab) },
      { label: "close tabs to the right", disabled: index >= tabs.length - 1, action: () => closeRight(tab) },
    ];
  }, { title: (el) => (tabs.find((t) => t.id === Number(el.dataset.id)) || {}).title || "tab" }));

  const hasPage = () => !!pageUrl(active());
  onLeave(register("Web", [
    { keys: "alt+n", label: "new tab", allowInInput: true, action: () => newTab() },
    { keys: "alt+shift+n", label: "new private tab (no history)", allowInInput: true, action: () => newTab("", { priv: true }) },
    { keys: "x", label: "close this tab", action: () => closeTab(activeId) },
    { keys: ["]", "shift+arrowright"], label: "next tab", repeat: true, action: () => cycle(1) },
    { keys: ["[", "shift+arrowleft"], label: "previous tab", repeat: true, action: () => cycle(-1) },
    { keys: "shift+t", label: "reopen the last closed tab", action: reopen },
    { keys: "l", label: "focus the address bar", action: () => {
      els.address.focus();
      els.address.select();
    } },
    { keys: "mod+[", label: "back", allowInInput: true, when: () => !!active() && active().index > 0, action: () => step(-1) },
    { keys: "mod+]", label: "forward", allowInInput: true, when: () => !!active() && active().index < active().history.length - 1, action: () => step(1) },
    { keys: "r", label: "reload (skip the cache)", action: reload },
    { keys: "shift+h", label: "start page in this tab", action: goHome },
    { keys: "b", label: "bookmark / unbookmark this page", when: hasPage, action: toggleBookmark },
    { keys: "shift+b", label: "bookmarks", action: () => openInternal("about:bookmarks") },
    { keys: "h", label: "history", action: () => openInternal("about:history") },
    { keys: "shift+d", label: "downloads", action: () => openInternal("about:downloads") },
    { keys: "shift+s", label: "save this page for later (reading list)", when: hasPage, action: () => saveForLater() },
    { keys: "shift+l", label: "reading list", action: () => openInternal("about:reading-list") },
    { keys: "shift+a", label: "reader display: text size, font, theme", action: toggleAa },
    { keys: ["plus", "="], label: "bigger reader text", repeat: true, action: () => setReader({ size: reader.size + 1 }, { quiet: false }) },
    { keys: "-", label: "smaller reader text", repeat: true, action: () => setReader({ size: reader.size - 1 }, { quiet: false }) },
    { keys: "0", label: "reset the reader text size", action: () => setReader({ size: READER_DEFAULT.size }, { quiet: false }) },
    { keys: "shift+m", label: "reader view / live page", when: () => engine.available, action: toggleMode },
    { keys: "shift+p", label: "ad and tracker blocker (this page)", action: () => shield.open() },
    { keys: "d", label: "website dark mode: next mode", when: () => engine.available, action: () => dark.cycle() },
    { keys: "shift+z", label: "hide a component (element picker; Esc leaves)", when: () => isLive(active()), action: () => (picker.active ? picker.stop() : picker.start("hide")) },
    { keys: "shift+g", label: "screenshot of this page", action: () => shots.menu() },
    { keys: "shift+v", label: "picture in picture for the video", when: () => isLive(active()), action: () => openPip() },
    { keys: "shift+i", label: "translate this page (local model)", when: hasPage, action: () => translator.open() },
    { keys: "shift+r", label: "read aloud / pause", action: readAloud },
    { keys: ",", label: "read aloud: previous sentence", when: () => speech.active, action: () => speech.step(-1) },
    { keys: ".", label: "read aloud: next sentence", when: () => speech.active, action: () => speech.step(1) },
    { keys: "shift+f", label: "fill a saved password", when: () => isLive(active()), action: () => keyTool.fill() },
    { keys: "shift+k", label: "password manager", action: () => keyTool.open() },
    { keys: "s", label: "summarize this page", when: hasPage, action: () => summarize() },
    { keys: "a", label: "ask about this page", when: hasPage, action: () => els.question.focus() },
    { keys: "n", label: "save this page as a note", when: hasPage, action: () => saveNote() },
    { keys: "c", label: "send this page to chat", when: hasPage, action: () => sendToChat() },
    { keys: "o", label: "open the original in a real browser tab", when: () => !!anyUrl(active()), action: () => openOriginal(anyUrl(active())) },
    { keys: "escape", label: "leave the address bar", allowInInput: true, when: () => document.activeElement === els.address, action: () => els.address.blur() },
  ]));
  els.back.title = withHint("back", "mod+[");
  els.forward.title = withHint("forward", "mod+]");
  els.reload.title = withHint("reload", "r");
  els.home.title = withHint("start page", "shift+h");
  els.summarize.title = withHint("summarize this page", "s");
  els.dl.title = withHint("downloads", "shift+d");
  els.aa.title = withHint("reader display: text size, font, theme", "shift+a");
  els.pick.title = withHint("hide a component on this site (element picker)", "shift+z");
  els.shot.title = withHint("screenshot", "shift+g");
  els.settings.title = "browser settings: search engine, website dark mode, ad blocker, translation";
  els.translate.title = withHint("translate this page (local model)", "shift+i");
  els.speak.title = withHint("read aloud", "shift+r");

  onLeave(() => {
    flushProgress();
    closeAa({ focus: false });
    picker.stop();
    translator.stop({ restore: false });
    speech.stop({ quiet: true });
    clearInterval(videoTimer);
    if (view) view.destroy();
    if (link) link.close(); // the tabs stay open on the server (closed when idle; a picture in picture keeps its own)
    disposed = true;
    clearInterval(downloads.timer);
    for (const tab of tabs) stopStreams(tab); // the jobs keep running; a notification arrives when they finish
    for (const stream of downloads.streams.values()) stream.close();
  });

  // ---------------------------------------------------------------- start
  const kit = {
    els, active, isLive, pageUrl, link: () => ensureLink(), view: () => (ensureLink(), view), host: (t) => rawHost(pageUrl(t)), engine: () => engine,
    origin: (t) => originOf(pageUrl(t)), translateBar: () => els.trbar, readerArticle: () => els.view.querySelector(".nyx-web-article"),
    rerender: () => {
      const t = active();
      if (t && !isLive(t) && t.page) showTab(t);
    },
  };
  const shield = createShield(kit);
  const dark = createDark(kit, shield);
  const picker = createPicker(kit);
  const shots = createShots(kit, picker);
  const translator = createTranslate(kit, shield);
  const keyTool = createKey(kit);
  createSettings(kit, shield, dark);
  const speech = new ReadAloud(els.cell);
  els.mode.addEventListener("click", toggleMode);
  els.speak.addEventListener("click", readAloud);
  els.summarySpeak.addEventListener("click", () => {
    const tab = active();
    if (els.summary.hidden || !els.summary.textContent.trim()) return;
    speech.start(els.summary, `summary|${pageUrl(tab)}`);
  });
  onLeave(onThemeChange(() => {
    if (link) link.send({ t: "theme", dark: effectiveTheme() === "dark" });
  }));
  const pipBack = (event) => {
    const tab = byEngine(event.detail && event.detail.tab);
    if (!tab) return;
    event.preventDefault();
    activate(tab.id);
  };
  document.addEventListener("nyx:pip-back", pipBack);
  onLeave(() => document.removeEventListener("nyx:pip-back", pipBack));
  applyReader(els.scroll);
  buildAa();
  restore();
  await checkEngine();
  shield.loadPrefs().then(() => dark.paint());
  watchVideos();
  const engineParam = new URLSearchParams(location.search).get("engine");
  const engineOwner = engineParam ? byEngine(engineParam) : null;
  if (engineOwner) activeId = engineOwner.id;
  const start = String(data.start || "").trim();
  const owner = start && !engineOwner ? tabs.find((t) => current(t) === start) : null;
  if (owner) activeId = owner.id;
  renderStrip();
  renderBar();
  loadMarks();
  pollDownloads();
  refreshReadingCount();
  downloads.timer = setInterval(() => {
    if (downloads.running.size && !document.hidden) pollDownloads();
  }, 4000);
  if (start && !owner && !engineOwner) {
    const tab = active();
    if (!current(tab) || current(tab) === HOME) load(tab, start); // an empty tab: use it
    else newTab(start);
  } else {
    showTab(active());
  }
}
