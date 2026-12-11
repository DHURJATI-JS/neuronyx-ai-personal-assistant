// Keyboard shortcuts. Page modules register a titled group of bindings and get an unbind function back
// (hand it to core.onLeave). "?" opens a sheet listing every shortcut that is active right now.
// Specs: "mod+s" (Ctrl, or Cmd on a Mac), "shift+arrowdown", "alt+enter", "?", "escape", "g c" (a sequence).
// Parsed without regex.
import { $$, h, modal } from "./core.js";

const IS_MAC = ((navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || "").toLowerCase().includes("mac");
const ALIASES = {
  esc: "escape", del: "delete", ins: "insert", space: " ", spacebar: " ", up: "arrowup", down: "arrowdown",
  left: "arrowleft", right: "arrowright", pgup: "pageup", pgdn: "pagedown", plus: "+", return: "enter",
};
const LABELS = {
  " ": "Space", escape: "Esc", delete: "Del", insert: "Ins", arrowup: "↑", arrowdown: "↓", arrowleft: "←",
  arrowright: "→", pageup: "PgUp", pagedown: "PgDn", enter: "Enter", backspace: "Backspace", tab: "Tab",
  home: "Home", end: "End",
};
const SEQUENCE_MS = 1200;

const groups = []; // [{ id, title, bindings: [{ specs, label, action, allowInInput, inModal, when, hidden }] }]
let nextId = 1;
let pending = null; // first key of a two-key sequence: { combo, at }
let installed = false;

function parseCombo(text) {
  const combo = { mod: false, ctrl: false, alt: false, shift: false, meta: false, key: "" };
  let raw = text.trim().toLowerCase();
  if (raw.length > 1 && raw.endsWith("++")) {
    combo.key = "+";
    raw = raw.slice(0, -2);
  }
  for (const part of raw.split("+")) {
    const name = part.trim();
    if (!name) continue;
    if (name === "mod") combo.mod = true;
    else if (name === "ctrl" || name === "control") combo.ctrl = true;
    else if (name === "alt" || name === "option") combo.alt = true;
    else if (name === "shift") combo.shift = true;
    else if (name === "meta" || name === "cmd") combo.meta = true;
    else combo.key = ALIASES[name] || name;
  }
  return combo;
}

// "g c" -> sequence of two combos; a lone " " key is written "space"
export function parseSpec(spec) {
  return String(spec).trim().split(" ").filter(Boolean).map(parseCombo);
}

function eventKey(event) {
  const key = (event.key || "").toLowerCase();
  return key === "spacebar" ? " " : key;
}

function isSymbol(key) {
  return key.length === 1 && key.toLowerCase() === key.toUpperCase() && key !== " ";
}

function matches(combo, event) {
  const key = eventKey(event);
  if (key !== combo.key) return false;
  const wantCtrl = combo.ctrl || (combo.mod && !IS_MAC);
  const wantMeta = combo.meta || (combo.mod && IS_MAC);
  if (event.ctrlKey !== wantCtrl || event.metaKey !== wantMeta || event.altKey !== combo.alt) return false;
  // "?" needs Shift on most layouts: for symbols the produced character already says enough
  return isSymbol(key) || event.shiftKey === combo.shift;
}

export function isTyping(el) {
  if (!el) return false;
  if (el.isContentEditable) return true;
  const tag = el.tagName;
  if (tag === "TEXTAREA" || tag === "SELECT") return true;
  if (tag !== "INPUT") return false;
  const type = (el.getAttribute("type") || "text").toLowerCase();
  return !["button", "checkbox", "radio", "range", "color", "file", "submit", "reset", "image"].includes(type);
}

function modalOpen() {
  return !!document.querySelector(".nyx-backdrop");
}

function candidates(event) {
  const typing = isTyping(event.target);
  const inModal = modalOpen();
  const out = [];
  for (let g = groups.length - 1; g >= 0; g -= 1) { // newest group (the page) wins over the global one
    for (const binding of groups[g].bindings) {
      if (typing && !binding.allowInInput) continue;
      if (inModal && !binding.inModal) continue;
      if (binding.when && !binding.when(event)) continue;
      out.push(binding);
    }
  }
  return out;
}

function fire(binding, event) {
  if (binding.preventDefault !== false) event.preventDefault();
  if (event.repeat && !binding.repeat) return; // holding a key only repeats bindings that ask for it (arrows)
  try {
    const result = binding.action(event);
    if (result && typeof result.catch === "function") result.catch((err) => console.error(err));
  } catch (err) {
    console.error(err);
  }
}

function onKeydown(event) {
  if (event.defaultPrevented || event.isComposing) return;
  const key = eventKey(event);
  if (["shift", "control", "alt", "meta", "altgraph", "capslock"].includes(key)) return;
  const list = candidates(event);
  const now = performance.now();
  if (pending && now - pending.at < SEQUENCE_MS) {
    const first = pending.event;
    pending = null;
    for (const binding of list) {
      for (const spec of binding.specs) {
        if (spec.length === 2 && matches(spec[0], first) && matches(spec[1], event)) {
          fire(binding, event);
          return;
        }
      }
    }
  }
  pending = null;
  for (const binding of list) {
    for (const spec of binding.specs) {
      if (spec.length === 1 && matches(spec[0], event)) {
        fire(binding, event);
        return;
      }
    }
  }
  for (const binding of list) {
    for (const spec of binding.specs) {
      if (spec.length === 2 && matches(spec[0], event)) {
        pending = { event: { key: event.key, ctrlKey: event.ctrlKey, metaKey: event.metaKey, altKey: event.altKey, shiftKey: event.shiftKey }, at: now };
        return;
      }
    }
  }
}

function install() {
  if (installed) return;
  installed = true;
  document.addEventListener("keydown", onKeydown);
}

// register("Slides", [{ keys: "f5", label: "Present", action }]) -> unbind()
export function register(title, bindings) {
  install();
  const id = nextId;
  nextId += 1;
  const normal = bindings.filter(Boolean).map((binding) => ({
    ...binding,
    specs: (Array.isArray(binding.keys) ? binding.keys : [binding.keys]).map(parseSpec),
  }));
  groups.push({ id, title, bindings: normal });
  return () => {
    const index = groups.findIndex((group) => group.id === id);
    if (index >= 0) groups.splice(index, 1);
  };
}

function comboLabel(combo) {
  const parts = [];
  if (combo.mod) parts.push(IS_MAC ? "⌘" : "Ctrl");
  if (combo.ctrl) parts.push("Ctrl");
  if (combo.meta) parts.push(IS_MAC ? "⌘" : "Win");
  if (combo.alt) parts.push(IS_MAC ? "⌥" : "Alt");
  if (combo.shift) parts.push("Shift");
  const key = combo.key;
  parts.push(LABELS[key] || (key.length === 1 ? key.toUpperCase() : key.charAt(0).toUpperCase() + key.slice(1)));
  return parts;
}

// plain text, e.g. for a menu hint or a title attribute: "Ctrl+S", "G then C"
export function formatKeys(spec) {
  return parseSpec(spec).map((combo) => comboLabel(combo).join("+")).join(" then ");
}

// <kbd> chips for a spec (or several alternative specs)
export function kbd(keys) {
  const wrap = h("span", { class: "nyx-kbd-group" });
  const list = Array.isArray(keys) ? keys : [keys];
  list.forEach((spec, alt) => {
    if (alt) wrap.append(h("span", { class: "text-mute" }, " / "));
    parseSpec(spec).forEach((combo, step) => {
      if (step) wrap.append(h("span", { class: "text-mute" }, " then "));
      comboLabel(combo).forEach((part, i) => {
        if (i) wrap.append(h("span", { class: "text-mute" }, "+"));
        wrap.append(h("kbd", { class: "nyx-kbd" }, part));
      });
    });
  });
  return wrap;
}

// title="Save (Ctrl+S)" for buttons
export function withHint(label, spec) {
  return `${label} (${formatKeys(spec)})`;
}

function navShortcuts() {
  const rows = [];
  for (const link of $$("[data-nav]")) {
    const keyEl = link.querySelector(".nyx-key");
    const text = keyEl ? keyEl.textContent.trim() : "";
    if (!text.startsWith("M-")) continue;
    const labelEl = Array.from(link.querySelectorAll("span")).find((span) => !span.classList.contains("nyx-key"));
    const label = labelEl ? labelEl.textContent.trim() : link.textContent.replace(text, "").trim();
    if (rows.some((row) => row.label === `go to ${label}`)) continue;
    rows.push({ keys: `alt+${text.slice(2)}`, label: `go to ${label}` });
  }
  return rows;
}

let helpOpen = false;
export async function showHelp() {
  if (helpOpen) return;
  helpOpen = true;
  const body = h("div", { class: "nyx-keys-sheet" });
  const section = (title, rows) => {
    const visible = rows.filter((row) => !row.hidden && row.label);
    if (!visible.length) return;
    body.append(h("h3", { class: "nyx-keys-title" }, title));
    const table = h("div", { class: "nyx-keys-grid" });
    for (const row of visible) table.append(h("div", { class: "nyx-keys-keys" }, kbd(row.keys)), h("div", { class: "nyx-keys-label" }, row.label));
    body.append(table);
  };
  for (let g = groups.length - 1; g >= 0; g -= 1) section(groups[g].title, groups[g].bindings);
  section("Navigation", navShortcuts());
  section("Menus", [
    { keys: ["shift+f10", "contextmenu"], label: "open the menu of the focused item" },
    { keys: ["arrowup", "arrowdown"], label: "move inside a menu" },
    { keys: "escape", label: "close a menu or dialog" },
  ]);
  body.append(h("p", { class: "mt-3 text-[11px] text-mute" }, "Tip: Shift + right-click shows the browser's own menu. Shortcuts pause while you type, except the ones that work in text fields (like Ctrl+S)."));
  try {
    await modal({ title: "keyboard shortcuts", body, width: "max-w-2xl", actions: [{ label: "close", cls: "nyx-btn-primary" }] });
  } finally {
    helpOpen = false;
  }
}
