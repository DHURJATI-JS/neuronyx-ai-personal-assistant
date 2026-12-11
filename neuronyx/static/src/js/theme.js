// UI theme: dark (default) | light | system. The server renders <html data-theme> from the nyx_theme
// cookie, so the first paint is already right (no inline script). Switching here applies instantly,
// saves the choice (PUT /api/settings/theme also refreshes the cookie) and announces a "nyx:theme"
// event so canvas / SVG drawings can recolour. Elements inside [data-theme="dark"] (the VR page)
// always stay dark.
import { api, errorToast, toast } from "./core.js";
import * as shortcuts from "./shortcuts.js";

export const THEMES = ["dark", "light", "system"];
const LABELS = { dark: "dark", light: "light", system: "system (follows your OS)" };
const BAR = { dark: "#06080c", light: "#ffffff" };
const media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: light)") : null;
let localChanges = 0; // a server answer that started before a local switch must not undo it

export function currentTheme() {
  const value = document.documentElement.dataset.theme;
  return THEMES.includes(value) ? value : "dark";
}

// what is actually on screen for an element ("light" | "dark")
export function effectiveTheme(el = null) {
  if (el && el.closest) {
    const scope = el.closest("[data-theme]");
    if (scope && scope !== document.documentElement && scope.dataset.theme === "dark") return "dark";
  }
  const theme = currentTheme();
  if (theme === "system") return media && media.matches ? "light" : "dark";
  return theme;
}

export function isLight(el = null) {
  return effectiveTheme(el) === "light";
}

export function onThemeChange(fn) {
  const handler = (event) => fn(event.detail);
  document.addEventListener("nyx:theme", handler);
  return () => document.removeEventListener("nyx:theme", handler);
}

function announce() {
  document.dispatchEvent(new CustomEvent("nyx:theme", { detail: { theme: currentTheme(), effective: effectiveTheme() } }));
}

function syncHead(theme) {
  const head = document.head;
  const scheme = head.querySelector('meta[name="color-scheme"]');
  if (scheme) scheme.setAttribute("content", theme === "system" ? "light dark" : theme);
  for (const meta of Array.from(head.querySelectorAll('meta[name="theme-color"]'))) meta.remove();
  const add = (content, query) => {
    const meta = document.createElement("meta");
    meta.setAttribute("name", "theme-color");
    if (query) meta.setAttribute("media", query);
    meta.setAttribute("content", content);
    head.append(meta);
  };
  if (theme === "system") {
    add(BAR.light, "(prefers-color-scheme: light)");
    add(BAR.dark, "(prefers-color-scheme: dark)");
  } else add(BAR[theme]);
}

function syncButton(theme) {
  const button = document.getElementById("nyx-theme");
  if (!button) return;
  button.setAttribute("aria-label", `Theme: ${theme} (switch)`);
  button.title = `Theme: ${LABELS[theme]} · click to switch (${shortcuts.formatKeys("t t")})`;
}

export function applyTheme(theme) {
  const next = THEMES.includes(theme) ? theme : "dark";
  const root = document.documentElement;
  if (root.dataset.theme !== next) root.dataset.theme = next;
  syncHead(next);
  syncButton(next);
  announce();
  return next;
}

export async function setTheme(theme, { quiet = false } = {}) {
  localChanges += 1;
  const next = applyTheme(theme);
  try {
    await api("/api/settings/theme", { method: "PUT", body: { theme: next } });
    if (!quiet) toast(`theme: ${LABELS[next]}`, "ok", 1600);
  } catch (err) {
    errorToast(err, "theme not saved: ");
  }
  return next;
}

export function nextTheme(theme = currentTheme()) {
  return THEMES[(THEMES.indexOf(theme) + 1) % THEMES.length];
}

export function cycleTheme() {
  return setTheme(nextTheme());
}

// another device may have changed the saved theme: adopt it (this also refreshes the cookie)
async function syncFromServer() {
  const user = document.querySelector('meta[name="nyx-user"]');
  if (!user || !user.content) return;
  const before = localChanges;
  try {
    const data = await api("/api/settings/theme");
    if (localChanges !== before) return;
    if (data && THEMES.includes(data.theme) && data.theme !== currentTheme()) applyTheme(data.theme);
  } catch (err) {
    console.debug("theme sync skipped", err);
  }
}

let started = false;
export function initTheme() {
  if (started) return;
  started = true;
  syncButton(currentTheme());
  const button = document.getElementById("nyx-theme");
  if (button) button.addEventListener("click", () => cycleTheme());
  if (media) {
    const onChange = () => {
      if (currentTheme() === "system") announce();
    };
    if (media.addEventListener) media.addEventListener("change", onChange);
    else if (media.addListener) media.addListener(onChange);
  }
  shortcuts.register("Appearance", [
    { keys: "t t", label: "switch theme: dark → light → system", action: () => cycleTheme() },
  ]);
  syncFromServer();
}

initTheme();
