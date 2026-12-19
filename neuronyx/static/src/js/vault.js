// Password manager - zero-knowledge. The master password never leaves this page: an AES-GCM key is derived from it
// with PBKDF2-SHA256 (600,000 iterations) and kept only in memory (non-extractable) until the vault locks (manual,
// after inactivity, or on reload). The server stores ciphertext only, so a database leak, the logs or the AI can
// never read a password. There is no recovery: forgetting the master password means resetting the vault.
// API for the built-in browser: vault.open / unlock / isUnlocked / matches / reveal / offerSave / lock.
// No innerHTML, no regex.
import { api, clear, confirmDialog, copyText, errorToast, h, promptDialog, storage, toast } from "./core.js";
import { allPages, cursorParam } from "./pager.js";

const CHECK = "neuronyx-vault-v1";
const ITERATIONS = 600000;
const AMBIGUOUS = new Set("Il1O0o|`'\"");
const COMMON = ["password", "123456", "qwerty", "letmein", "welcome", "admin", "iloveyou", "monkey", "dragon", "football", "abc123", "111111", "000000", "passw0rd"];
const encoder = new TextEncoder();
const decoder = new TextDecoder();
const state = { key: null, keyId: "", entries: [], meta: null, timer: null, ui: null, opening: null };

// ------------------------------------------------------------------ crypto
export function supported() {
  return !!(window.isSecureContext && window.crypto && crypto.subtle);
}

function b64(bytes) {
  let text = "";
  for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(text);
}

function unb64(text) {
  const raw = atob(text);
  const out = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i += 1) out[i] = raw.charCodeAt(i);
  return out;
}

async function deriveKey(password, salt, iterations) {
  const base = await crypto.subtle.importKey("raw", encoder.encode(password), "PBKDF2", false, ["deriveKey"]);
  return crypto.subtle.deriveKey({ name: "PBKDF2", hash: "SHA-256", salt, iterations }, base, { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
}

async function seal(key, value) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const data = await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key, encoder.encode(JSON.stringify(value)));
  return { iv: b64(iv), ct: b64(new Uint8Array(data)) };
}

async function unseal(key, sealed) {
  const data = await crypto.subtle.decrypt({ name: "AES-GCM", iv: unb64(sealed.iv) }, key, unb64(sealed.ct));
  return JSON.parse(decoder.decode(data));
}

// -------------------------------------------------------------- the vault
const autoLockMinutes = () => Math.max(1, Number(storage.get("vault:autolock", 15)) || 15);

function touch() {
  clearTimeout(state.timer);
  if (state.key) state.timer = setTimeout(() => lock("after inactivity"), autoLockMinutes() * 60000);
}

function announce() {
  window.dispatchEvent(new CustomEvent("nyx:vault", { detail: { locked: !state.key } }));
}

export function lock(reason = "") {
  const was = !!state.key;
  state.key = null;
  state.keyId = "";
  state.entries = [];
  clearTimeout(state.timer);
  if (was) {
    announce();
    if (reason) toast(`password vault locked ${reason}`, "info", 2200);
  }
  if (state.ui) state.ui.render();
}

// is there a vault, and its settings (the entries are of no use while it is locked, so not a page of them)
async function settings() {
  const snap = await api("/api/vault?limit=1");
  state.meta = snap.meta;
  return snap;
}

// every entry (ciphertext): the first page, then the rest. ALL of them, or an error: a vault with logins missing must
// never look complete. After a re-key on another device the next page is refused, so old and new never mix either.
async function allEntries(first) {
  try {
    return await allPages((cursor) => (cursor ? api(`/api/vault/entries?limit=200${cursorParam(cursor)}`) : first),
      (page) => page.entries, { max: Infinity });
  } catch (err) {
    throw err.status === 400 || err.status === 409 ? new Error("the vault was changed on another device meanwhile - try again") : err;
  }
}

// Every write names the key it was made with (the vault's salt, which is public). If the master password was changed in
// another tab or device since we unlocked, the server refuses: saved under the old key, nobody could open it again.
async function write(path, method, body) {
  try {
    return await api(path, { method, body, headers: { "X-Vault-Key": state.keyId } });
  } catch (err) {
    if (err.status !== 412) throw err;
    lock();
    throw new Error("not saved: the master password was changed in another tab or device. Unlock again with the new one, then save");
  }
}

async function createVault(password) {
  const salt = crypto.getRandomValues(new Uint8Array(16));
  const key = await deriveKey(password, salt, ITERATIONS);
  const check = await seal(key, { check: CHECK });
  const snap = await api("/api/vault/setup", { method: "POST", body: { iterations: ITERATIONS, salt: b64(salt), check } });
  state.meta = snap.meta;
  state.key = key;
  state.keyId = snap.meta.salt;
  state.entries = [];
  touch();
  announce();
}

async function keyFor(password, meta) {
  const key = await deriveKey(password, unb64(meta.salt), meta.iterations);
  try {
    if ((await unseal(key, meta.check)).check === CHECK) return key;
  } catch {
    /* wrong password: AES-GCM authentication fails */
  }
  throw new Error("wrong master password");
}

async function unlockWith(password) {
  const snap = await api("/api/vault");
  if (!snap.configured) throw new Error("there is no vault yet");
  const key = await keyFor(password, snap.meta);
  const entries = [];
  for (const row of await allEntries(snap)) {
    try {
      entries.push({ id: row.id, data: await unseal(key, row) });
    } catch {
      entries.push({ id: row.id, data: null }); // damaged entry: listed so it can be deleted
    }
  }
  state.meta = snap.meta;
  state.key = key;
  state.keyId = snap.meta.salt;
  state.entries = entries;
  touch();
  announce();
}

function originOf(value) {
  const text = String(value || "").trim();
  if (!text) return "";
  try {
    const url = new URL(text.includes("://") ? text : `https://${text}`);
    return url.protocol === "http:" || url.protocol === "https:" ? url.origin : "";
  } catch {
    return "";
  }
}

async function saveEntry(data, id = null) {
  if (!state.key) throw new Error("the vault is locked");
  const now = new Date().toISOString();
  const value = { ...data, origin: originOf(data.origin) || data.origin || "", created: data.created || now, updated: now };
  const sealed = await seal(state.key, value);
  if (id) {
    await write(`/api/vault/entries/${id}`, "PUT", sealed);
    const entry = state.entries.find((e) => e.id === id);
    if (entry) entry.data = value;
  } else {
    const row = await write("/api/vault/entries", "POST", sealed);
    state.entries.push({ id: row.id, data: value });
    id = row.id;
  }
  touch();
  return id;
}

async function deleteEntry(id) {
  await api(`/api/vault/entries/${id}`, { method: "DELETE" });
  state.entries = state.entries.filter((e) => e.id !== id);
  touch();
}

// ------------------------------------------------------ passwords: quality
export function generatePassword({ length = 20, lower = true, upper = true, digits = true, symbols = true, avoidAmbiguous = true } = {}) {
  const sets = [];
  if (lower) sets.push("abcdefghijklmnopqrstuvwxyz");
  if (upper) sets.push("ABCDEFGHIJKLMNOPQRSTUVWXYZ");
  if (digits) sets.push("0123456789");
  if (symbols) sets.push("!#$%&*+-=?@^_~.:,;()[]{}");
  const pools = (sets.length ? sets : ["abcdefghijklmnopqrstuvwxyz"]).map((set) => Array.from(set).filter((ch) => !avoidAmbiguous || !AMBIGUOUS.has(ch)));
  const all = pools.flat();
  const pick = (pool) => { // uniform: rejection sampling instead of a biased modulo
    const limit = Math.floor(65536 / pool.length) * pool.length;
    const buf = new Uint16Array(1);
    for (;;) {
      crypto.getRandomValues(buf);
      if (buf[0] < limit) return pool[buf[0] % pool.length];
    }
  };
  const size = Math.max(pools.length, Math.min(128, Math.round(length)));
  const out = pools.map(pick); // at least one of every chosen kind
  while (out.length < size) out.push(pick(all));
  for (let i = out.length - 1; i > 0; i -= 1) { // shuffle (Fisher-Yates with the same uniform picks)
    const j = pick(Array.from({ length: i + 1 }, (_, k) => k));
    [out[i], out[j]] = [out[j], out[i]];
  }
  return out.join("");
}

export function strength(password) {
  const text = String(password || "");
  if (!text) return { score: 0, label: "empty", bits: 0 };
  let pool = 0;
  const has = (test) => Array.from(text).some(test);
  if (has((c) => c >= "a" && c <= "z")) pool += 26;
  if (has((c) => c >= "A" && c <= "Z")) pool += 26;
  if (has((c) => c >= "0" && c <= "9")) pool += 10;
  if (has((c) => !((c >= "a" && c <= "z") || (c >= "A" && c <= "Z") || (c >= "0" && c <= "9")))) pool += 32;
  let bits = text.length * Math.log2(Math.max(pool, 2));
  const low = text.toLowerCase();
  if (COMMON.some((word) => low.includes(word))) bits = Math.min(bits, 20);
  if (new Set(text).size <= Math.max(2, text.length / 4)) bits *= 0.5; // "aaaaaaa", "abababab"
  const score = bits < 28 ? 0 : bits < 40 ? 1 : bits < 60 ? 2 : bits < 80 ? 3 : 4;
  return { score, label: ["very weak", "weak", "fair", "strong", "very strong"][score], bits: Math.round(bits) };
}

function meter(password) {
  const s = strength(password);
  return h("span", { class: `nyx-vault-meter s${s.score}`, title: `about ${s.bits} bits` }, h("i", { style: { width: `${(s.score + 1) * 20}%` } }), s.label);
}

function health() {
  const counts = new Map();
  for (const e of state.entries) if (e.data && e.data.password) counts.set(e.data.password, (counts.get(e.data.password) || 0) + 1);
  const weak = new Set(state.entries.filter((e) => e.data && strength(e.data.password).score <= 1).map((e) => e.id));
  const reused = new Set(state.entries.filter((e) => e.data && counts.get(e.data.password) > 1).map((e) => e.id));
  return { weak, reused };
}

async function copySecret(value, what) {
  await copyText(value);
  toast(`${what} copied - the clipboard is cleared in 30 s`, "ok", 2600);
  setTimeout(() => {
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText("").catch(() => null);
  }, 30000);
}

// ------------------------------------------------------------------- CSV
export function parseCsv(text) {
  const rows = [];
  let row = [];
  let field = "";
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"' && text[i + 1] === '"') {
        field += '"';
        i += 1;
      } else if (ch === '"') quoted = false;
      else field += ch;
    } else if (ch === '"') quoted = true;
    else if (ch === ",") {
      row.push(field);
      field = "";
    } else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && text[i + 1] === "\n") i += 1;
      row.push(field);
      if (row.some((cell) => cell !== "")) rows.push(row);
      row = [];
      field = "";
    } else field += ch;
  }
  row.push(field);
  if (row.some((cell) => cell !== "")) rows.push(row);
  return rows;
}

const HEADERS = {
  origin: ["url", "login_uri", "website", "origin", "site", "uri", "hostname"],
  title: ["name", "title"],
  username: ["username", "login_username", "user", "login", "email", "user name"],
  password: ["password", "login_password", "pass"],
  notes: ["note", "notes", "comment", "comments", "extra"],
};

export function entriesFromCsv(text) {
  const rows = parseCsv(String(text || "").split("﻿").join(""));
  if (rows.length < 2) return [];
  const header = rows[0].map((cell) => cell.trim().toLowerCase());
  const column = (field) => header.findIndex((name) => HEADERS[field].includes(name));
  const at = Object.fromEntries(Object.keys(HEADERS).map((field) => [field, column(field)]));
  if (at.password < 0) throw new Error("no password column (expected Chrome, Firefox, Bitwarden or a url / username / password CSV)");
  return rows.slice(1).map((row) => {
    const get = (field) => (at[field] >= 0 ? String(row[at[field]] || "").trim() : "");
    const origin = originOf(get("origin"));
    return { origin, title: get("title") || (origin ? new URL(origin).hostname : ""), username: get("username"), password: get("password"), notes: get("notes") };
  }).filter((entry) => entry.password);
}

function csvOf(entries) {
  const cell = (value) => `"${String(value || "").split('"').join('""')}"`;
  return ["name,url,username,password,note", ...entries.map((e) => [e.title, e.origin, e.username, e.password, e.notes].map(cell).join(","))].join("\r\n");
}

function download(name, text, type) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const link = h("a", { href: url, download: name, class: "hidden", "data-no-pjax": "" });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

async function importEntries(list) {
  const fresh = list.filter((item) => !state.entries.some((e) => e.data && e.data.origin === item.origin && e.data.username === item.username && e.data.password === item.password));
  for (let i = 0; i < fresh.length; i += 200) {
    const now = new Date().toISOString();
    const chunk = fresh.slice(i, i + 200).map((item) => ({ ...item, created: now, updated: now }));
    const sealed = await Promise.all(chunk.map((item) => seal(state.key, item)));
    const result = await write("/api/vault/entries/batch", "POST", { entries: sealed });
    result.entries.forEach((row, k) => state.entries.push({ id: row.id, data: chunk[k] }));
  }
  touch();
  return { added: fresh.length, skipped: list.length - fresh.length };
}

async function changeMasterPassword(current, next) {
  await keyFor(current, state.meta);
  const salt = crypto.getRandomValues(new Uint8Array(16));
  const key = await deriveKey(next, salt, ITERATIONS);
  const check = await seal(key, { check: CHECK });
  const entries = [];
  for (const entry of state.entries) if (entry.data) entries.push({ id: entry.id, ...(await seal(key, entry.data)) });
  if (entries.length !== state.entries.length) throw new Error("delete the damaged entries first");
  const snap = await write("/api/vault/rekey", "POST", { iterations: ITERATIONS, salt: b64(salt), check, entries });
  state.meta = snap.meta;
  state.key = key;
  state.keyId = snap.meta.salt;
  touch();
}

// ---------------------------------------------------------------------- UI
function passwordField(placeholder, autocomplete = "current-password") {
  const input = h("input", { class: "nyx-input", type: "password", placeholder, autocomplete, spellcheck: "false" });
  const toggle = h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm", "aria-label": "show / hide" }, "show");
  toggle.addEventListener("click", () => {
    input.type = input.type === "password" ? "text" : "password";
    toggle.textContent = input.type === "password" ? "show" : "hide";
  });
  return { input, row: h("div", { class: "flex gap-1" }, input, toggle) };
}

function manager(filter = "") {
  const body = h("div", { class: "nyx-vault-body" });
  const box = h("div", { class: "nyx-vault", role: "dialog", "aria-modal": "true", "aria-label": "password manager", tabindex: "-1" },
    h("header", { class: "nyx-vault-head" }, h("span", { class: "nyx-vault-title" }, "passwords"),
      h("span", { class: "nyx-vault-note" }, "end-to-end encrypted on this device · the server and the AI never see them"),
      h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm ml-auto", "aria-label": "close", onclick: () => close() }, "✕")),
    body);
  let query = filter;
  let editing = null; // entry id, "new" or null

  function close() {
    document.removeEventListener("keydown", onKey, true);
    box.remove();
    state.ui = null;
  }

  function onKey(event) {
    if (document.querySelector(".nyx-backdrop")) return;
    if (event.key === "Escape") {
      if (editing) {
        editing = null;
        render();
      } else close();
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }

  function unsupportedView() {
    body.append(h("p", { class: "nyx-note" }, "The password manager needs a secure connection: open NEURONYX at https://… or http://localhost. "
      + "Browsers only allow the encryption it uses (Web Crypto) on secure pages - see the README (scripts/gen_cert.py) for HTTPS on your network."));
  }

  function setupView() {
    const first = passwordField("master password (12+ characters)", "new-password");
    const again = passwordField("repeat it", "new-password");
    const gauge = h("div", {}, meter(""));
    const agree = h("input", { type: "checkbox", id: "nyx-vault-agree" });
    const error = h("p", { class: "text-bad text-[12px]" });
    const create = h("button", { type: "submit", class: "nyx-btn nyx-btn-primary" }, "create the vault");
    first.input.addEventListener("input", () => gauge.replaceChildren(meter(first.input.value)));
    const form = h("form", { class: "space-y-2" },
      h("p", { class: "text-dim" }, "Choose a master password. It encrypts every saved password on this device; NEURONYX never stores or sends it."),
      first.row, gauge, again.row,
      h("label", { class: "flex items-start gap-2 text-[12px] text-warn", for: "nyx-vault-agree" }, agree,
        "I understand there is no recovery: if I forget the master password, my saved passwords are gone."),
      error, create);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      error.textContent = "";
      if (first.input.value.length < 12) error.textContent = "use at least 12 characters";
      else if (strength(first.input.value).score < 2) error.textContent = "too easy to guess - make it longer or less predictable";
      else if (first.input.value !== again.input.value) error.textContent = "the two passwords differ";
      else if (!agree.checked) error.textContent = "please confirm that you understand there is no recovery";
      if (error.textContent) return;
      create.disabled = true;
      create.textContent = "creating…";
      try {
        await createVault(first.input.value);
        render();
      } catch (err) {
        error.textContent = err.message;
      } finally {
        create.disabled = false;
        create.textContent = "create the vault";
      }
    });
    body.append(form);
    first.input.focus();
  }

  function lockedView() {
    const field = passwordField("master password");
    const error = h("p", { class: "text-bad text-[12px]" });
    const go = h("button", { type: "submit", class: "nyx-btn nyx-btn-primary" }, "unlock");
    const form = h("form", { class: "space-y-2" }, h("p", { class: "text-dim" }, "The vault is locked."), field.row, error,
      h("div", { class: "flex items-center gap-2" }, go,
        h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm ml-auto text-bad", onclick: resetVault }, "forgot it? reset the vault")));
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      go.disabled = true;
      go.textContent = "unlocking…";
      error.textContent = "";
      try {
        await unlockWith(field.input.value);
        field.input.value = "";
        render();
      } catch (err) {
        error.textContent = err.message;
        field.input.select();
      } finally {
        go.disabled = false;
        go.textContent = "unlock";
      }
    });
    body.append(form);
    field.input.focus();
  }

  async function resetVault() {
    const typed = await promptDialog({ title: "reset the vault", label: 'This deletes EVERY saved password. Type "DELETE ALL PASSWORDS" to confirm.' });
    if (typed === null) return;
    try {
      await api("/api/vault/reset", { method: "POST", body: { confirm: typed } });
      lock();
      toast("the vault was reset", "ok");
      render();
    } catch (err) {
      errorToast(err);
    }
  }

  function editor(entry) {
    const data = entry ? { ...entry.data } : { origin: "", title: "", username: "", password: generatePassword(), notes: "" };
    const site = h("input", { class: "nyx-input", placeholder: "https://example.com", value: data.origin || "" });
    const title = h("input", { class: "nyx-input", placeholder: "title", value: data.title || "" });
    const user = h("input", { class: "nyx-input", placeholder: "username or e-mail", autocomplete: "off", value: data.username || "" });
    const pass = passwordField("password", "new-password");
    pass.input.value = data.password || "";
    const gauge = h("div", {}, meter(pass.input.value));
    const notes = h("textarea", { class: "nyx-textarea !min-h-[60px]", placeholder: "notes (encrypted too)" });
    notes.value = data.notes || "";
    const length = h("input", { type: "range", min: "8", max: "64", value: "20", "aria-label": "length" });
    const symbols = h("input", { type: "checkbox", checked: true });
    const regenerate = () => {
      pass.input.value = generatePassword({ length: Number(length.value), symbols: symbols.checked });
      pass.input.type = "text";
      gauge.replaceChildren(meter(pass.input.value));
    };
    pass.input.addEventListener("input", () => gauge.replaceChildren(meter(pass.input.value)));
    length.addEventListener("input", regenerate);
    symbols.addEventListener("change", regenerate);
    const form = h("form", { class: "nyx-vault-editor space-y-2" },
      h("div", { class: "grid gap-2 sm:grid-cols-2" }, site, title), user, pass.row, gauge,
      h("div", { class: "flex flex-wrap items-center gap-3 text-[12px] text-dim" },
        h("button", { type: "button", class: "nyx-btn nyx-btn-sm", onclick: regenerate }, "generate"),
        h("label", { class: "flex items-center gap-2" }, "length", length), h("label", { class: "flex items-center gap-1" }, symbols, "symbols")),
      notes,
      h("div", { class: "flex gap-2" }, h("button", { type: "submit", class: "nyx-btn nyx-btn-primary" }, entry ? "save" : "add"),
        h("button", { type: "button", class: "nyx-btn nyx-btn-ghost", onclick: () => {
          editing = null;
          render();
        } }, "cancel")));
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!pass.input.value) {
        toast("the password is empty", "warn");
        return;
      }
      const origin = originOf(site.value);
      try {
        await saveEntry({ ...data, origin: origin || site.value.trim(), title: title.value.trim() || (origin ? new URL(origin).hostname : "login"),
          username: user.value.trim(), password: pass.input.value, notes: notes.value }, entry ? entry.id : null);
        toast(entry ? "saved" : "added", "ok", 1400);
        editing = null;
        render();
      } catch (err) {
        errorToast(err);
      }
    });
    return form;
  }

  function row(entry, flags) {
    if (!entry.data) {
      return h("li", { class: "nyx-vault-row is-broken" }, h("span", {}, `entry #${entry.id} cannot be decrypted`),
        h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm text-bad", onclick: () => removeEntry(entry) }, "delete"));
    }
    const d = entry.data;
    const badges = [flags.weak.has(entry.id) ? h("span", { class: "nyx-badge nyx-badge-warn" }, "weak") : null,
      flags.reused.has(entry.id) ? h("span", { class: "nyx-badge nyx-badge-bad" }, "reused") : null];
    return h("li", { class: "nyx-vault-row", dataset: { id: String(entry.id) } },
      h("div", { class: "min-w-0 flex-1" }, h("div", { class: "flex items-center gap-2" }, h("strong", { class: "truncate" }, d.title || d.origin || "login"), badges),
        h("div", { class: "truncate text-[11.5px] text-dim" }, `${d.username || "(no username)"} · ${d.origin || "no site"}`)),
      h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm", onclick: () => copySecret(d.username || "", "username").catch(errorToast) }, "user"),
      h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm", onclick: () => copySecret(d.password || "", "password").catch(errorToast) }, "password"),
      d.origin ? h("a", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", href: `/browser?url=${encodeURIComponent(d.origin)}` }, "open") : null,
      h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm", onclick: () => {
        editing = entry.id;
        render();
      } }, "edit"),
      h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm text-bad", "aria-label": "delete", onclick: () => removeEntry(entry) }, "✕"));
  }

  async function removeEntry(entry) {
    const name = entry.data ? entry.data.title || entry.data.origin : `entry #${entry.id}`;
    if (!(await confirmDialog({ title: "delete password", text: `Delete the saved login for ${name}? This cannot be undone.`, confirm: "delete", danger: true }))) return;
    try {
      await deleteEntry(entry.id);
      render();
    } catch (err) {
      errorToast(err);
    }
  }

  function tools() {
    const file = h("input", { type: "file", accept: ".csv,.json,text/csv,application/json", class: "hidden" });
    file.addEventListener("change", async () => {
      const picked = file.files && file.files[0];
      file.value = "";
      if (!picked) return;
      try {
        const text = await picked.text();
        let list;
        if (picked.name.toLowerCase().endsWith(".json")) {
          const backup = JSON.parse(text);
          const secret = await promptDialog({ title: "import a NEURONYX backup", label: "the master password that backup was made with", secret: true });
          if (!secret) return;
          const key = await keyFor(secret, backup.meta);
          list = [];
          for (const item of backup.entries || []) list.push(await unseal(key, item));
        } else list = entriesFromCsv(text);
        const result = await importEntries(list);
        toast(`imported ${result.added} login(s)${result.skipped ? `, ${result.skipped} already there` : ""}`, "ok");
        render();
      } catch (err) {
        errorToast(err, "import");
      }
    });
    const exportBackup = async () => {
      const snap = await api("/api/vault");
      const entries = await allEntries(snap);
      download("neuronyx-passwords-backup.json", JSON.stringify({ format: "neuronyx-vault-backup-1", meta: snap.meta, entries }, null, 1), "application/json");
      toast("encrypted backup downloaded - it opens only with your master password", "ok", 3200);
    };
    const exportCsv = async () => {
      const secret = await promptDialog({ title: "export as plain CSV", label: "this file is NOT encrypted - anyone who opens it sees every password. Master password to continue:", secret: true });
      if (!secret) return;
      try {
        await keyFor(secret, state.meta);
      } catch (err) {
        errorToast(err);
        return;
      }
      download("neuronyx-passwords.csv", csvOf(state.entries.filter((e) => e.data).map((e) => e.data)), "text/csv");
    };
    const rekey = async () => {
      const current = await promptDialog({ title: "change the master password", label: "current master password", secret: true });
      if (!current) return;
      const next = await promptDialog({ title: "change the master password", label: "new master password (12+ characters)", secret: "new" });
      if (!next) return;
      if (next.length < 12 || strength(next).score < 2) {
        toast("the new master password is too weak", "warn");
        return;
      }
      const again = await promptDialog({ title: "change the master password", label: "repeat the new master password", secret: "new" });
      if (again !== next) {
        toast("the two new passwords differ", "warn");
        return;
      }
      try {
        await changeMasterPassword(current, next);
        toast("master password changed - every entry was re-encrypted", "ok");
      } catch (err) {
        errorToast(err);
      }
    };
    const minutes = h("select", { class: "nyx-select !w-auto !py-0.5", "aria-label": "auto-lock" },
      [1, 5, 15, 30, 60].map((m) => h("option", { value: String(m), selected: m === autoLockMinutes() }, `lock after ${m} min`)));
    minutes.addEventListener("change", () => {
      storage.set("vault:autolock", Number(minutes.value));
      touch();
    });
    return h("div", { class: "nyx-vault-tools" }, file,
      h("button", { type: "button", class: "nyx-btn nyx-btn-sm", onclick: () => file.click() }, "import (CSV / backup)"),
      h("button", { type: "button", class: "nyx-btn nyx-btn-sm", onclick: () => exportBackup().catch(errorToast) }, "encrypted backup"),
      h("button", { type: "button", class: "nyx-btn nyx-btn-sm", onclick: () => exportCsv().catch(errorToast) }, "export CSV"),
      h("button", { type: "button", class: "nyx-btn nyx-btn-sm", onclick: rekey }, "change master password"), minutes);
  }

  function mainView() {
    const flags = health();
    const search = h("input", { class: "nyx-input", type: "search", placeholder: "search sites and usernames", value: query, "aria-label": "search passwords" });
    const list = h("ul", { class: "nyx-vault-list" });
    const fill = () => {
      clear(list);
      const q = search.value.trim().toLowerCase();
      const shown = state.entries.filter((e) => !q || !e.data || [e.data.title, e.data.origin, e.data.username].some((v) => String(v || "").toLowerCase().includes(q)))
        .sort((a, b) => String((a.data && (a.data.title || a.data.origin)) || "").localeCompare(String((b.data && (b.data.title || b.data.origin)) || "")));
      for (const entry of shown) list.append(row(entry, flags));
      if (!shown.length) list.append(h("li", { class: "text-mute" }, state.entries.length ? "no match" : "no saved logins yet - add one, or import a CSV from another password manager"));
    };
    search.addEventListener("input", () => {
      query = search.value;
      fill();
    });
    body.append(...[
      h("div", { class: "flex flex-wrap items-center gap-2" }, search,
        h("button", { type: "button", class: "nyx-btn nyx-btn-primary", onclick: () => {
          editing = "new";
          render();
        } }, "+ add"),
        h("button", { type: "button", class: "nyx-btn nyx-btn-ghost", onclick: () => lock() }, "lock")),
      h("p", { class: "text-[11.5px] text-dim" }, `${state.entries.length} login(s) · ${flags.weak.size} weak · ${flags.reused.size} reused`),
      editing ? editor(editing === "new" ? null : state.entries.find((e) => e.id === editing)) : null,
      list, tools()].filter(Boolean)); // native append() would print "null"
    fill();
    if (!editing) search.focus();
  }

  async function render() {
    clear(body);
    if (!supported()) return unsupportedView();
    if (!state.key) {
      const snap = await settings().catch((err) => {
        errorToast(err);
        return { configured: true };
      });
      if (state.key) return render();
      return snap.configured ? lockedView() : setupView();
    }
    touch();
    return mainView();
  }

  document.addEventListener("keydown", onKey, true);
  document.body.append(box);
  state.ui = { render, close };
  render();
  box.focus();
  return state.ui;
}

// ------------------------------------------------------------- public API
export const vault = {
  supported,
  open(filter = "") {
    if (state.ui) state.ui.close();
    return manager(filter);
  },
  async unlock() {
    if (state.key) return true;
    if (!supported()) return false;
    const secret = await promptDialog({ title: "unlock the password vault", label: "master password", secret: true });
    if (!secret) return false;
    try {
      await unlockWith(secret);
      return true;
    } catch (err) {
      errorToast(err);
      return false;
    }
  },
  isUnlocked: () => !!state.key,
  async matches(origin) {
    const want = originOf(origin);
    if (!state.key || !want) return [];
    touch();
    return state.entries.filter((e) => e.data && originOf(e.data.origin) === want).map((e) => ({ id: e.id, title: e.data.title, username: e.data.username }));
  },
  async reveal(id) {
    if (!state.key) throw new Error("the vault is locked");
    const entry = state.entries.find((e) => e.id === id && e.data);
    if (!entry) throw new Error("no such login");
    touch();
    return { username: entry.data.username, password: entry.data.password };
  },
  async offerSave({ origin, username = "", password = "" }) {
    const site = originOf(origin);
    if (!site || !password) return null;
    if (!state.key && !(await vault.unlock())) return null;
    const existing = state.entries.find((e) => e.data && originOf(e.data.origin) === site && e.data.username === username);
    if (existing && existing.data.password === password) return existing.id;
    const ok = await confirmDialog({ title: existing ? "update this password?" : "save this password?",
      text: `${existing ? "Update" : "Save"} the login for ${username || "(no username)"} on ${new URL(site).hostname}? It is encrypted on this device.`,
      confirm: existing ? "update" : "save" });
    if (!ok) return null;
    return saveEntry(existing ? { ...existing.data, password } : { origin: site, title: new URL(site).hostname, username, password, notes: "" }, existing ? existing.id : null);
  },
  lock: () => lock(),
};

// never keep a decrypted vault in a background tab forever, nor across a reload
window.addEventListener("pagehide", () => lock());
