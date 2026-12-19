// NEURONYX shell: PJAX navigation (keeps the media player alive), status bar, notifications, hotkeys.
import * as core from "./core.js";
import { startAmbient } from "./ambient.js";
import { player } from "./player.js";
import { pip } from "./pip.js";
import { showAction, watchAction } from "./actions-ui.js";
import { closeMenu, contextMenu } from "./contextmenu.js";
import { cursorParam, pager } from "./pager.js";
import * as shortcuts from "./shortcuts.js";
import { startAppScreenshot } from "./screenshot.js";
import { vault } from "./vault.js";
import "./theme.js";
import { closeSwitcher, openSwitcher } from "./switcher.js";

const { $, $$, api, h, toast } = core;

const PAGES = new Set(["dashboard", "chat", "live", "immersive", "terminal", "office", "word", "excel", "slides",
  "media", "mail", "files", "tasks", "planner", "search", "characters", "jobs", "settings", "login", "legal", "browser"]);

let navigating = false;

async function initPage() {
  const main = document.getElementById("app-main");
  if (!main) return;
  const name = main.dataset.page;
  const title = main.dataset.title || "";
  const titleEl = document.getElementById("nyx-window-title");
  if (titleEl) titleEl.textContent = title ? `nyx: ~/${title}` : "";
  markNav(location.pathname);
  if (!name || !PAGES.has(name)) return;
  try {
    const mod = await import(`./pages/${name}.js`);
    const cleanup = await mod.init(main, core.pageData());
    if (typeof cleanup === "function") core.onLeave(cleanup);
  } catch (err) {
    console.error(err);
    toast(`page module failed: ${err.message || err}`, "error", 7000);
  }
}

function markNav(path) {
  for (const link of $$("[data-nav]")) {
    const target = link.dataset.nav;
    const active = target === path || (target !== "/" && path.startsWith(target));
    link.classList.toggle("is-active", active);
  }
}

export async function navigate(url, { push = true } = {}) {
  if (navigating) return;
  navigating = true;
  try {
    const resp = await fetch(url, { credentials: "same-origin", headers: { Accept: "text/html", "X-Requested-With": "pjax" } });
    const finalPath = new URL(resp.url).pathname;
    const type = resp.headers.get("content-type") || "";
    if (finalPath.startsWith("/login") || finalPath.startsWith("/legal/accept") || !type.includes("text/html")) {
      location.assign(resp.url);
      return;
    }
    const html = await resp.text();
    const doc = new DOMParser().parseFromString(core.trustedHTML(html), "text/html");
    const fresh = doc.getElementById("app-main");
    const current = document.getElementById("app-main");
    if (!fresh || !current || !doc.getElementById("nyx-bar") || !document.getElementById("nyx-bar")) {
      location.assign(url);
      return;
    }
    closeMenu(false);
    closeSwitcher();
    core.runLeave();
    current.replaceWith(document.importNode(fresh, true));
    document.title = doc.title;
    const token = doc.querySelector('meta[name="csrf-token"]');
    if (token) $('meta[name="csrf-token"]').content = token.content;
    if (push) history.pushState({ pjax: true }, "", url);
    if (!new URL(url, location.href).hash) window.scrollTo(0, 0);
    $("#nyx-sidebar")?.classList.remove("is-open");
    await initPage();
  } catch (err) {
    console.error(err);
    location.assign(url);
  } finally {
    navigating = false;
  }
}

function interceptLinks() {
  document.addEventListener("click", (event) => {
    const back = event.target.closest("[data-action='back']");
    if (back) {
      history.back();
      return;
    }
    const link = event.target.closest("a");
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if ((link.target && link.target !== "_self") || link.hasAttribute("download") || "noPjax" in link.dataset) return;
    const url = new URL(link.href, location.href);
    if (url.origin !== location.origin) return;
    if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/static/") || url.pathname.startsWith("/v1/") || url.pathname === "/logout") return;
    if (url.pathname === location.pathname && url.search === location.search && url.hash) return;
    event.preventDefault();
    navigate(url.pathname + url.search + url.hash);
  });
  window.addEventListener("popstate", () => navigate(location.pathname + location.search, { push: false }));
}

// ----------------------------------------------------------------- tray
function startClock() {
  const el = $("#nyx-clock");
  if (!el) return;
  const tick = () => {
    el.textContent = new Date().toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  };
  tick();
  setInterval(tick, 15000);
}

const LIGHTS = [
  ["gemma", "gemma"], ["qwen", "qwen"], ["claude", "claude"], ["openai", "openai"], ["gemini", "gemini"],
];
const SERVICE_LIGHTS = [["embeddings", "embed"], ["kokoro", "tts"], ["voice_clone", "clone"], ["stt", "stt"], ["clamav", "av"]];

function renderLights(status) {
  const root = $("#nyx-lights");
  if (!root) return;
  core.clear(root);
  const providers = Object.fromEntries((status.providers || []).map((p) => [p.name, p]));
  for (const [name, label] of LIGHTS) {
    const p = providers[name];
    if (!p || !p.configured) continue;
    const cls = p.circuit_open ? "is-warn" : p.online ? "is-ok" : "is-bad";
    root.append(h("span", { class: "flex items-center gap-1 text-dim", title: `${p.label}: ${p.online ? "online" : "offline"} (${p.model})` }, h("span", { class: `nyx-dot ${cls}` }), label));
  }
  for (const [key, label] of SERVICE_LIGHTS) {
    const ok = status.services && status.services[key];
    root.append(h("span", { class: "flex items-center gap-1 text-mute", title: `${key}: ${ok ? "online" : "offline"}` }, h("span", { class: `nyx-dot ${ok ? "is-ok" : ""}` }), label));
  }
  const active = status.workers ? status.workers.active : 0;
  $("#nyx-jobs-count").textContent = String(active);
  $("#nyx-jobs-dot").className = "nyx-dot " + (active ? "is-busy" : "is-ok");
  core.emit("status", status);
}

async function pollStatus() {
  if (!$("#nyx-lights")) return;
  try {
    renderLights(await api("/api/system/status"));
  } catch (err) {
    console.debug(err);
  }
}

const TOASTS = 8; // at once: a longer column would cover the page
let lastNotification = core.storage.get("lastNotification", 0);
async function pollNotifications() {
  if (!$("#nyx-bell")) return;
  const data = await api(`/api/notifications?after=${lastNotification}&limit=${TOASTS}`);
  const badge = $("#nyx-bell-count");
  badge.textContent = String(data.unread);
  badge.classList.toggle("hidden", !data.unread);
  const fresh = data.items.filter((item) => !item.read).reverse(); // read: already seen in the list or in another tab
  for (const item of fresh) {
    const kind = item.kind === "error" ? "error" : item.kind === "success" ? "ok" : item.kind === "reminder" ? "warn" : "info";
    toast(`${item.title}${item.body ? " — " + item.body.slice(0, 140) : ""}`, kind, 7000);
    if (document.hidden && "Notification" in window && Notification.permission === "granted") {
      new Notification(item.title, { body: item.body.slice(0, 200), icon: "/static/img/logo.svg", tag: "nyx-" + item.id });
    }
  }
  const others = data.unread - fresh.length;
  if (data.next_cursor && others > 0) { // more came in than fit here: say so, the list has every one of them
    const more = toast(`${others} more unread notification(s) - click to see them`, "info", 9000);
    if (more) {
      more.classList.add("cursor-pointer");
      more.addEventListener("click", () => {
        more.remove();
        openNotifications();
      });
    }
  }
  if (!data.items.length) return;
  lastNotification = Math.max(lastNotification, data.items[0].id);
  core.storage.set("lastNotification", lastNotification);
}

// upTo: the newest one on screen - what arrives in the meantime stays unread
async function markAllRead(upTo) {
  await api("/api/notifications/read", { method: "POST", body: { all: true, up_to: upTo } });
  $("#nyx-bell-count").classList.add("hidden");
}

async function openNotifications() {
  const list = h("ul", { class: "space-y-1.5" }, h("li", { class: "text-mute" }, "loading…"));
  const body = h("div", { class: "max-h-[60vh] overflow-y-auto" }, list);
  const close = () => body.closest(".nyx-backdrop")?.querySelector(".nyx-btn-primary")?.click();
  const byId = new Map();
  let unseen = 0; // opening the list marks all of them as read: how many on the pages still to come were new
  const feed = pager({
    after: list,
    load: (cursor, signal) => api(`/api/notifications?limit=40${cursorParam(cursor)}`, { signal }),
    render: (data, first) => {
      if (first) {
        core.clear(list);
        unseen = data.unread;
        if (!data.items.length) list.append(h("li", { class: "text-mute" }, "no notifications"));
        else if (data.unread) markAllRead(data.items[0].id).catch(console.debug);
      }
      for (const item of data.items) {
        const isNew = first ? !item.read : unseen > 0;
        if (isNew) unseen -= 1;
        byId.set(String(item.id), item);
        list.append(h("li", { class: `border-l-2 ${isNew ? "border-arch" : "border-line2 text-dim"} pl-2`, dataset: { noteId: String(item.id) } },
          h("div", { class: "flex justify-between gap-2" }, h("strong", {}, item.title), h("span", { class: "text-[11px] text-mute" }, core.fmtRelative(item.created_at))),
          item.body ? h("div", { class: "text-[12px] text-dim" }, item.body) : null,
          item.link ? h("a", { href: item.link, class: "text-[11.5px]" }, "open →") : null));
      }
    },
  });
  contextMenu(list, "li[data-note-id]", (li) => {
    const item = byId.get(li.dataset.noteId);
    if (!item) return [];
    return [
      item.link ? { label: "open", icon: "opened-folder", action: () => navigate(item.link) } : null,
      item.link ? { label: "open in new tab", icon: "expand", href: item.link, newTab: true } : null,
      { label: "copy text", icon: "copy", action: () => core.copyText(`${item.title}${item.body ? "\n" + item.body : ""}`).then(() => toast("copied", "ok", 1200)) },
    ];
  });
  if ("Notification" in window && Notification.permission === "default") {
    body.prepend(h("button", { class: "nyx-btn nyx-btn-sm mb-1.5", type: "button", onclick: () => Notification.requestPermission() }, "enable desktop notifications"));
  }
  const closed = core.modal({ title: "notifications", body, actions: [{ label: "close", cls: "nyx-btn-primary" }] });
  core.onLeave(close); // a link in the list leads to another page: the list goes with the old one
  feed.reset();
  await closed;
  feed.destroy();
}

function hotkeys() {
  document.addEventListener("keydown", (event) => {
    if (!event.altKey || event.ctrlKey || event.metaKey) return;
    const target = event.target;
    if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA")) return;
    const link = $$("[data-nav]").find((el) => el.querySelector(".nyx-key") && el.querySelector(".nyx-key").textContent === `M-${event.key}`);
    if (link) {
      event.preventDefault();
      navigate(link.getAttribute("href"));
    }
  });
}

// Lists of proposals have only titles and states: load the whole proposal when it is opened.
export async function reviewAction(id) {
  const action = await api(`/api/actions/${id}`);
  if (action.status === "preparing") watchAction(action);
  else showAction(action);
}

async function pendingActions() {
  if (!$("#nyx-bar")) return;
  try {
    const data = await api("/api/actions/pending");
    const proposed = data.actions.filter((a) => a.status === "proposed");
    for (const action of data.actions.filter((a) => a.status === "preparing")) watchAction(action);
    if (proposed.length && document.getElementById("app-main")?.dataset.page !== "dashboard") {
      const t = toast(`${proposed.length}${data.next_cursor ? "+" : ""} AI proposal(s) waiting for your decision`, "warn", 9000);
      if (t) {
        t.classList.add("cursor-pointer");
        t.addEventListener("click", async () => {
          t.remove();
          for (const action of proposed) await reviewAction(action.id).catch(core.errorToast);
        });
      }
    }
  } catch (err) {
    console.debug(err);
  }
}

function shell() {
  $("#nyx-logout")?.addEventListener("click", async () => {
    await api("/api/auth/logout", { method: "POST" }).catch(() => null);
    location.assign("/login");
  });
  $("#nyx-bell")?.addEventListener("click", () => openNotifications());
  $("#nyx-shot")?.addEventListener("click", () => startAppScreenshot());
  $("#nyx-menu")?.addEventListener("click", () => $("#nyx-sidebar")?.classList.toggle("is-open"));
  startClock();
  if ($("#nyx-bar")) {
    core.every(20000, pollStatus);
    core.every(12000, pollNotifications);
    pendingActions();
  }
  hotkeys();
  shortcuts.register("Go to (press g, then the key)", GO.map(([key, path, label]) => ({ keys: `g ${key}`, label, action: () => navigate(path) })));
  shortcuts.register("Everywhere", [
    { keys: "?", label: "show keyboard shortcuts", action: () => shortcuts.showHelp() },
    { keys: "alt+shift+s", label: "take a screenshot of the app (annotate, save, copy, send to chat)", allowInInput: true, action: startAppScreenshot },
    { keys: "alt+shift+p", label: "password manager (encrypted on this device)", allowInInput: true, action: () => vault.open() },
    { keys: "mod+k", label: "jump to a page, session or action", allowInInput: true, action: () => openSwitcher({ go: navigate }) },
    { keys: "/", label: "search on this page (or open search)", action: focusSearch },
  ]);
  $("#nyx-keys")?.addEventListener("click", () => shortcuts.showHelp());
  shellMenus();
}

const GO = [
  ["d", "/", "dashboard"], ["c", "/chat", "chat"], ["l", "/live", "live talk"], ["v", "/immersive", "VR / immersive"],
  ["t", "/terminal", "terminal"], ["o", "/office", "office"], ["m", "/media", "media"], ["e", "/mail", "mail"],
  ["f", "/files", "files"], ["n", "/tasks", "tasks & notes"], ["p", "/planner", "planner"], ["s", "/search", "search"],
  ["h", "/characters", "characters"], ["j", "/jobs", "background jobs"], ["w", "/browser", "web browser"], [",", "/settings", "settings"],
];

function focusSearch() {
  const main = document.getElementById("app-main");
  const field = main && (main.querySelector("[data-page-search]") || main.querySelector("input[type='search']"));
  if (field && field.offsetParent !== null) {
    field.focus();
    if (typeof field.select === "function") field.select();
    return;
  }
  navigate("/search");
}

function linkLabel(link) {
  const span = Array.from(link.querySelectorAll("span")).find((el) => !el.classList.contains("nyx-key"));
  const text = span ? span.textContent : link.textContent;
  return text.trim().split(":").pop().trim() || link.getAttribute("href");
}

function navItems(link) {
  const href = link.getAttribute("href");
  const url = new URL(href, location.href).href;
  const keyEl = link.querySelector(".nyx-key");
  const hotkey = keyEl ? keyEl.textContent.trim().slice(2) : link.classList.contains("nyx-ws") ? link.textContent.trim().split(":")[0] : "";
  const here = href === location.pathname;
  return [
    { label: here ? "reload this page" : "open", icon: here ? "refresh" : "opened-folder", hint: hotkey ? `alt+${hotkey}` : "",
      action: () => navigate(href, { push: !here }) },
    { label: "open in new tab", icon: "expand", href, newTab: true },
    { label: "copy link", icon: "copy", action: () => core.copyText(url).then(() => toast("link copied", "ok", 1200)) },
  ];
}

// right-click menus on the shell itself: sidebar, workspace tabs, bell, jobs indicator
function shellMenus() {
  const bar = $("#nyx-bar");
  const sidebar = $("#nyx-sidebar");
  if (sidebar) contextMenu(sidebar, "a[data-nav]", navItems, { title: linkLabel });
  if (!bar) return;
  contextMenu(bar, "a.nyx-ws", navItems, { title: linkLabel });
  contextMenu(bar, "#nyx-bell", () => [
    { label: "show notifications", icon: "bell", action: () => openNotifications() },
    { label: "mark all as read", icon: "checked", action: async () => {
      await markAllRead();
      toast("all caught up", "ok", 1200);
    } },
    { label: "clear read notifications", icon: "delete-forever", action: async () => {
      await api("/api/notifications", { method: "DELETE" });
      toast("cleared", "ok", 1200);
    } },
  ], { title: "notifications" });
  contextMenu(bar, "#nyx-jobs", () => [
    { label: "open background jobs", icon: "activity-history", hint: "g j", action: () => navigate("/jobs") },
    { label: "open in new tab", icon: "expand", href: "/jobs", newTab: true },
  ], { title: "background jobs" });
}

function boot() {
  interceptLinks();
  shell();
  startAmbient(document.getElementById("nyx-ambient"));
  if ($("#nyx-bar")) player.mount(document.getElementById("nyx-player-root"));
  if ($("#nyx-bar")) pip.mount(document.getElementById("nyx-pip-root")); // the browser's picture in picture, on every page
  initPage();
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
else boot();
