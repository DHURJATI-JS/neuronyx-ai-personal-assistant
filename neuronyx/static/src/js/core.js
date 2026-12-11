// NEURONYX core helpers: DOM builder, API client (CSRF), toasts, dialogs, job streams.
// Project rules: no regular expressions, no innerHTML with untrusted strings (Trusted Types is enforced).

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
export const bus = new EventTarget();
export const emit = (name, detail) => bus.dispatchEvent(new CustomEvent(name, { detail }));
export const on = (name, fn) => {
  const handler = (event) => fn(event.detail);
  bus.addEventListener(name, handler);
  return () => bus.removeEventListener(name, handler);
};

const ICON_BASE = "https://img.icons8.com";
const UNTINTED = new Set(["fluency", "color", "3d-fluency", "emoji", "office", "plasticine", "nolan"]);

export function iconUrl(name, color = "c9d1d9", style = "ios", px = 50) {
  return UNTINTED.has(style) ? `${ICON_BASE}/${style}/${px}/${name}.png` : `${ICON_BASE}/${style}/${px}/${color}/${name}.png`;
}

export function icon(name, { size = 18, color = "c9d1d9", style = "ios", cls = "" } = {}) {
  const img = document.createElement("img");
  img.src = iconUrl(name, color, style, size <= 25 ? 50 : 100);
  img.width = size;
  img.height = size;
  img.alt = "";
  img.loading = "lazy";
  img.decoding = "async";
  img.referrerPolicy = "no-referrer";
  img.className = ("nyx-icon " + cls).trim();
  return img;
}

// h("div", {class: "x", onclick: fn, dataset: {id: 1}}, "text", node, [nodes])
export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") el.className = value;
    else if (key === "text") el.textContent = value;
    else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
    else if (key === "style" && typeof value === "object") Object.assign(el.style, value);
    else if (value === true) el.setAttribute(key, "");
    else el.setAttribute(key, String(value));
  }
  append(el, children);
  return el;
}

export function append(parent, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    parent.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return parent;
}

export function clear(el) {
  while (el && el.firstChild) el.removeChild(el.firstChild);
  return el;
}

export function csrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.content : "";
}

export class ApiError extends Error {
  constructor(status, detail, data) {
    super(typeof detail === "string" ? detail : JSON.stringify(detail));
    this.status = status;
    this.detail = detail;
    this.data = data;
  }
}

const UNSAFE = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export async function api(path, { method = "GET", body, form, signal, raw = false, headers = {} } = {}) {
  const init = { method, credentials: "same-origin", signal, headers: { Accept: "application/json", ...headers } };
  if (UNSAFE.has(method)) init.headers["X-CSRF-Token"] = csrfToken();
  if (form) init.body = form;
  else if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const resp = await fetch(path, init);
  if (resp.status === 401 && !path.startsWith("/api/auth/")) {
    location.assign("/login?next=" + encodeURIComponent(location.pathname));
    throw new ApiError(401, "Not signed in");
  }
  if (raw) return resp;
  const type = resp.headers.get("content-type") || "";
  const data = type.includes("application/json") ? await resp.json().catch(() => ({})) : await resp.text();
  if (!resp.ok) {
    const detail = data && data.detail ? data.detail : resp.statusText;
    throw new ApiError(resp.status, typeof detail === "string" ? detail : detail.message || JSON.stringify(detail), data);
  }
  return data;
}

// ------------------------------------------------------------------ toasts
export function toast(message, kind = "info", ms = 3800) {
  const root = document.getElementById("nyx-toasts");
  if (!root) return;
  const cls = { ok: "is-ok", error: "is-bad", bad: "is-bad", warn: "is-warn" }[kind] || "";
  const el = h("div", { class: `nyx-toast ${cls}`, role: "status" }, message);
  root.append(el);
  setTimeout(() => el.remove(), ms);
  return el;
}

export function errorToast(err, prefix = "") {
  const msg = err instanceof ApiError ? err.message : err && err.message ? err.message : String(err);
  toast((prefix ? prefix + ": " : "") + msg, "error", 6000);
}

// ----------------------------------------------------------------- dialogs
export function modal({ title = "", body = null, actions = [], width = "max-w-lg" } = {}) {
  return new Promise((resolve) => {
    const backdrop = h("div", { class: "nyx-backdrop" });
    const close = (value) => {
      backdrop.remove();
      document.removeEventListener("keydown", onKey);
      resolve(value);
    };
    const onKey = (event) => {
      // nested dialogs (e.g. the picture picker over the design dialog): Esc closes only the topmost one
      const open = document.querySelectorAll(".nyx-backdrop");
      if (event.key === "Escape" && open[open.length - 1] === backdrop) close(null);
    };
    const footer = h("div", { class: "mt-4 flex justify-end gap-2" });
    for (const action of actions) {
      footer.append(
        h("button", {
          class: `nyx-btn ${action.cls || ""}`,
          type: "button",
          onclick: () => {
            const value = action.value === undefined ? true : action.value;
            if (action.validate && !action.validate()) return;
            close(typeof value === "function" ? value() : value);
          },
        }, action.label),
      );
    }
    const win = h("section", { class: `nyx-window nyx-modal ${width}`, role: "dialog", "aria-modal": "true" },
      h("div", { class: "nyx-titlebar" }, h("span", { class: "nyx-path" }, "~/dialog"), h("span", { class: "text-mute" }, "—"), h("span", {}, title),
        h("span", { class: "nyx-dots" }, h("i"), h("i"), h("i"))),
      h("div", { class: "nyx-body" }, body, footer));
    backdrop.append(win);
    backdrop.addEventListener("mousedown", (event) => {
      if (event.target === backdrop) close(null);
    });
    document.addEventListener("keydown", onKey);
    document.body.append(backdrop);
    const focusable = win.querySelector("input, textarea, button.nyx-btn-primary, button.nyx-btn-danger");
    if (focusable) focusable.focus();
  });
}

export async function confirmDialog({ title = "Are you sure?", text = "", confirm = "Confirm", danger = false, typed = "" } = {}) {
  let input = null;
  const body = h("div", { class: "space-y-3" }, h("p", { class: "text-dim" }, text));
  if (typed) {
    input = h("input", { class: "nyx-input", placeholder: `type ${typed} to confirm`, "aria-label": "Confirmation" });
    body.append(input);
  }
  const result = await modal({
    title,
    body,
    actions: [
      { label: "cancel", cls: "nyx-btn-ghost", value: false },
      { label: confirm, cls: danger ? "nyx-btn-danger" : "nyx-btn-primary", value: true, validate: () => !typed || (input && input.value.trim() === typed) },
    ],
  });
  return result === true;
}

// secret: a masked password field ("new" for a password being chosen) that the
// browser never remembers in form history and never sends to a spellchecker
export async function promptDialog({ title = "", label = "", value = "", placeholder = "", multiline = false, secret = false } = {}) {
  const field = multiline && !secret
    ? h("textarea", { class: "nyx-textarea", placeholder })
    : secret
      ? h("input", { class: "nyx-input", type: "password", placeholder, spellcheck: "false", autocapitalize: "off",
        autocomplete: secret === "new" ? "new-password" : "current-password" })
      : h("input", { class: "nyx-input", placeholder });
  field.value = value;
  // Enter submits a one-line prompt (Ctrl/Cmd+Enter a multi-line one)
  field.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.isComposing || (multiline && !(event.ctrlKey || event.metaKey))) return;
    const ok = field.closest(".nyx-modal") && field.closest(".nyx-modal").querySelector(".nyx-btn-primary");
    if (ok) {
      event.preventDefault();
      ok.click();
    }
  });
  const result = await modal({
    title,
    body: h("label", { class: "block" }, h("span", { class: "nyx-label" }, label), field),
    actions: [
      { label: "cancel", cls: "nyx-btn-ghost", value: null },
      { label: "ok", cls: "nyx-btn-primary", value: () => field.value },
    ],
  });
  return result;
}

// -------------------------------------------------------------- formatting
export function fmtBytes(n) {
  if (!Number.isFinite(n)) return "-";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i += 1;
  }
  return `${n.toFixed(i ? 1 : 0)} ${units[i]}`;
}

export function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

export function fmtRelative(iso) {
  if (!iso) return "";
  const diff = (Date.now() - new Date(iso).getTime()) / 1000;
  const abs = Math.abs(diff);
  const sign = diff >= 0 ? " ago" : "";
  const pre = diff < 0 ? "in " : "";
  if (abs < 45) return diff >= 0 ? "just now" : "in a moment";
  if (abs < 3600) return `${pre}${Math.round(abs / 60)}m${sign}`;
  if (abs < 86400) return `${pre}${Math.round(abs / 3600)}h${sign}`;
  return `${pre}${Math.round(abs / 86400)}d${sign}`;
}

export function fmtDuration(seconds) {
  if (!Number.isFinite(seconds)) return "--:--";
  const s = Math.max(0, Math.floor(seconds));
  const m = Math.floor(s / 60);
  const hrs = Math.floor(m / 60);
  const pad = (v) => String(v).padStart(2, "0");
  return hrs ? `${hrs}:${pad(m % 60)}:${pad(s % 60)}` : `${m}:${pad(s % 60)}`;
}

export function debounce(fn, ms = 250) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), ms);
  };
}

export const storage = {
  get(key, fallback = null) {
    try {
      const raw = localStorage.getItem("nyx:" + key);
      return raw === null ? fallback : JSON.parse(raw);
    } catch {
      return fallback;
    }
  },
  set(key, value) {
    try {
      localStorage.setItem("nyx:" + key, JSON.stringify(value));
    } catch {
      /* storage full or disabled */
    }
  },
  remove(key) {
    try {
      localStorage.removeItem("nyx:" + key);
    } catch {
      /* ignore */
    }
  },
};

export function pageData() {
  const el = document.getElementById("page-data");
  if (!el) return {};
  try {
    return JSON.parse(el.textContent || "{}");
  } catch {
    return {};
  }
}

// ------------------------------------------------------------ job streams
const JOB_EVENTS = ["snapshot", "queued", "start", "provider", "delta", "progress", "fallback", "reset", "retry",
  "requeued", "interrupted", "action", "result", "error", "end", "image", "image_error"];

// Follows /api/jobs/{id}/events. EventSource reconnects by itself and resumes via Last-Event-ID.
export class JobStream {
  constructor(jobId, handlers = {}, { from = "0" } = {}) {
    this.jobId = jobId;
    this.handlers = handlers;
    this.closed = false;
    this.source = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/events?from=${encodeURIComponent(from)}`);
    for (const type of JOB_EVENTS) {
      this.source.addEventListener(type, (event) => {
        let data = null;
        try {
          data = JSON.parse(event.data);
        } catch {
          data = event.data;
        }
        if (this.handlers[type]) this.handlers[type](data, event);
        if (this.handlers.any) this.handlers.any(type, data, event);
        if (type === "end") this.close();
      });
    }
    this.source.onerror = () => {
      if (this.handlers.disconnect) this.handlers.disconnect();
    };
  }
  close() {
    if (this.closed) return;
    this.closed = true;
    this.source.close();
    if (this.handlers.closed) this.handlers.closed();
  }
}

export function waitForJob(jobId, onProgress) {
  return new Promise((resolve, reject) => {
    let result = null;
    new JobStream(jobId, {
      progress: (data) => onProgress && onProgress(data),
      result: (data) => {
        result = data;
      },
      error: (data) => reject(new Error((data && data.error) || "job failed")),
      end: (data) => (data && data.status === "succeeded" ? resolve(result) : data && data.status === "cancelled" ? reject(new Error("cancelled")) : null),
    });
  });
}

// ------------------------------------------------------------- lifecycle
const cleanups = [];
export function onLeave(fn) {
  cleanups.push(fn);
}
export function runLeave() {
  while (cleanups.length) {
    const fn = cleanups.pop();
    try {
      fn();
    } catch (err) {
      console.error(err);
    }
  }
}

export function every(ms, fn, { immediate = true, whenHidden = false } = {}) {
  let stopped = false;
  const tick = async () => {
    if (stopped) return;
    if (whenHidden || !document.hidden) {
      try {
        await fn();
      } catch (err) {
        console.debug("poll failed", err);
      }
    }
    if (!stopped) timer = setTimeout(tick, ms);
  };
  let timer = setTimeout(tick, immediate ? 0 : ms);
  return () => {
    stopped = true;
    clearTimeout(timer);
  };
}

export function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
  const area = h("textarea", { class: "fixed -left-[9999px]" });
  area.value = text;
  document.body.append(area);
  area.select();
  document.execCommand("copy");
  area.remove();
  return Promise.resolve();
}

// Trusted Types policy for HTML that comes from our own server (PJAX page swaps only).
let policy = null;
export function trustedHTML(html) {
  if (window.trustedTypes && window.trustedTypes.createPolicy) {
    if (!policy) policy = window.trustedTypes.createPolicy("nyx", { createHTML: (s) => s });
    return policy.createHTML(html);
  }
  return html;
}

export function tzOffsetMinutes() {
  return -new Date().getTimezoneOffset();
}

// Start a same-origin download (the server sends Content-Disposition: attachment) without leaving the page.
export function download(url, filename = "") {
  const link = h("a", { href: url, download: filename || "", "data-no-pjax": "", class: "hidden" });
  document.body.append(link);
  link.click();
  link.remove();
}
