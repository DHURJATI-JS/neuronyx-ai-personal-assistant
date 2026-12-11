// Ctrl+K quick switcher: jump to a page, a recent session or a common action by typing a few letters.
// ↑/↓ move · Enter opens · Ctrl+Enter opens in a new tab · Esc closes. No innerHTML, no regex.
import { $$, api, fmtRelative, h, icon } from "./core.js";
import { showHelp } from "./shortcuts.js";

const ACTIONS = [
  { label: "new chat session", sub: "chat", icon: "plus-math", href: "/chat" },
  { label: "talk live", sub: "voice", icon: "microphone", href: "/live" },
  { label: "new note / to-do", sub: "tasks", icon: "sticky-notes", href: "/tasks#notes" },
  { label: "upload files", sub: "workspace", icon: "upload", href: "/files" },
  { label: "recycle bin", sub: "files", icon: "recycle-bin", href: "/files?tab=recycle" },
  { label: "new plan (trip, business, code…)", sub: "planner", icon: "route", href: "/planner" },
  { label: "keyboard shortcuts", sub: "help", icon: "info", run: () => showHelp() },
  { label: "password manager", sub: "Alt+Shift+P", icon: "key", run: () => import("./vault.js").then((m) => m.vault.open()) },
  { label: "take a screenshot", sub: "Alt+Shift+S", icon: "camera", run: () => import("./screenshot.js").then((m) => m.startAppScreenshot()) },
];

let openState = null;

function pages() {
  const out = [];
  const seen = new Set();
  for (const link of $$("#nyx-sidebar a[data-nav]")) {
    const href = link.getAttribute("href");
    if (!href || seen.has(href)) continue;
    seen.add(href);
    const label = Array.from(link.querySelectorAll("span")).find((span) => !span.classList.contains("nyx-key"));
    out.push({ label: label ? label.textContent.trim() : href, sub: `page ${href}`, icon: "opened-folder", href });
  }
  return out;
}

function matches(item, terms) {
  const hay = `${item.label} ${item.sub || ""}`.toLowerCase();
  return terms.every((term) => hay.includes(term));
}

function score(item, terms) {
  const label = item.label.toLowerCase();
  if (!terms.length) return 0;
  if (label.startsWith(terms[0])) return 0;
  if (label.includes(terms[0])) return 1;
  return 2;
}

export function closeSwitcher() {
  if (!openState) return;
  const { backdrop, previous, onKey } = openState;
  openState = null;
  backdrop.remove();
  document.removeEventListener("keydown", onKey, true);
  if (previous && previous.isConnected && typeof previous.focus === "function") previous.focus({ preventScroll: true });
}

export function openSwitcher({ go = (href) => location.assign(href) } = {}) {
  if (openState) {
    openState.input.focus();
    return;
  }
  const groups = { actions: ACTIONS, pages: pages(), sessions: [] };
  const input = h("input", { class: "nyx-input", type: "text", placeholder: "jump to a page, session or action…", "aria-label": "Jump to",
    autocomplete: "off", spellcheck: "false", role: "combobox", "aria-expanded": "true", "aria-controls": "nyx-switch-list" });
  const list = h("ul", { class: "nyx-switch-list", id: "nyx-switch-list", role: "listbox", "aria-label": "Results" });
  const backdrop = h("div", { class: "nyx-backdrop" });
  const win = h("section", { class: "nyx-window nyx-modal nyx-switcher max-w-xl", role: "dialog", "aria-modal": "true", "aria-label": "Jump to" },
    h("div", { class: "nyx-titlebar" }, h("span", { class: "nyx-path" }, "~/jump"), h("span", { class: "text-mute" }, "—"), h("span", {}, "go anywhere"),
      h("span", { class: "nyx-dots" }, h("i"), h("i"), h("i"))),
    h("div", { class: "nyx-body" }, input, list,
      h("p", { class: "mt-2 text-[10.5px] text-mute" }, "↑ ↓ move · Enter open · Ctrl+Enter new tab · Esc close")));
  backdrop.append(win);
  let visible = [];
  let selected = 0;

  function choose(item, newTab = false) {
    if (!item) return;
    closeSwitcher();
    if (item.run) item.run();
    else if (newTab) window.open(item.href, "_blank", "noopener");
    else go(item.href);
  }

  function paintSelection() {
    Array.from(list.children).forEach((li, index) => {
      const on = index === selected;
      li.setAttribute("aria-selected", on ? "true" : "false");
      li.classList.toggle("is-selected", on);
      if (on) {
        input.setAttribute("aria-activedescendant", li.id);
        li.scrollIntoView({ block: "nearest" });
      }
    });
  }

  function render() {
    const terms = input.value.toLowerCase().split(" ").filter(Boolean);
    const pick = (items) => items.filter((item) => matches(item, terms)).sort((a, b) => score(a, terms) - score(b, terms));
    const sections = terms.length
      ? [["pages", pick(groups.pages)], ["sessions", pick(groups.sessions)], ["actions", pick(groups.actions)]]
      : [["actions", groups.actions], ["sessions", groups.sessions.slice(0, 8)], ["pages", groups.pages]];
    while (list.firstChild) list.firstChild.remove();
    visible = [];
    for (const [name, items] of sections) {
      for (const item of items.slice(0, 25)) {
        const index = visible.length;
        visible.push(item);
        list.append(h("li", {
          id: `nyx-switch-${index}`,
          role: "option",
          class: "nyx-switch-item",
          onmousemove: () => {
            if (selected !== index) {
              selected = index;
              paintSelection();
            }
          },
          onclick: (event) => choose(item, event.ctrlKey || event.metaKey),
        }, icon(item.icon || "opened-folder", { size: 15 }), h("span", { class: "min-w-0 flex-1 truncate text-fg" }, item.label),
        h("span", { class: "shrink-0 text-[10.5px] text-mute" }, item.sub ? `${name} · ${item.sub}` : name)));
      }
    }
    if (!visible.length) list.append(h("li", { class: "px-2 py-3 text-center text-mute" }, "nothing matches"));
    selected = Math.min(selected, Math.max(0, visible.length - 1));
    paintSelection();
  }

  input.addEventListener("input", () => {
    selected = 0;
    render();
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!visible.length) return;
      selected = (selected + (event.key === "ArrowDown" ? 1 : -1) + visible.length) % visible.length;
      paintSelection();
    } else if (event.key === "Enter") {
      event.preventDefault();
      choose(visible[selected], event.ctrlKey || event.metaKey);
    }
  });
  const onKey = (event) => {
    if (event.key !== "Escape") return;
    event.preventDefault();
    event.stopImmediatePropagation();
    closeSwitcher();
  };
  document.addEventListener("keydown", onKey, true);
  backdrop.addEventListener("mousedown", (event) => {
    if (event.target === backdrop) closeSwitcher();
  });
  openState = { backdrop, input, previous: document.activeElement, onKey };
  document.body.append(backdrop);
  render();
  input.focus();
  api("/api/conversations?limit=40").then((data) => {
    if (!openState || openState.input !== input) return;
    groups.sessions = (data.conversations || []).map((c) => ({
      label: c.title || `session #${c.id}`,
      sub: `${c.mode}${c.last_message_at ? " · " + fmtRelative(c.last_message_at) : ""}`,
      icon: c.mode === "live" ? "microphone" : c.mode === "terminal" ? "console" : "chat-message",
      href: `/chat/${c.id}`,
    }));
    render();
  }).catch(() => null);
}

export function switcherOpen() {
  return !!openState;
}
