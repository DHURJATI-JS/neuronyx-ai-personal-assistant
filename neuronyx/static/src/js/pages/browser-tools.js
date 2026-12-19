// Built-in browser tools on top of the live engine and reader mode: the ad-blocker shield, website dark mode, the
// element picker (component blocker), screenshots, page translation (local model) and the password-manager key.
// browser.js hands in a small "kit" of accessors (active tab, live link / view, reload, reader rendering). No
// innerHTML, no regex.
import { JobStream, api, clear, confirmDialog, errorToast, h, storage, toast } from "../core.js";
import { renderInto } from "../md.js";
import { cursorParam, pager } from "../pager.js";
import { openScreenshotEditor, startAppScreenshot } from "../screenshot.js";
import { generatePassword, vault } from "../vault.js";
import { withHint } from "../shortcuts.js";

const DARK = [["app", "follow the app"], ["off", "off: sites as they are"], ["prefer", "prefer dark (sites' own dark themes)"], ["force", "force dark (every page)"]];
const LANGS = [["en", "English"], ["fr", "French"], ["de", "German"], ["es", "Spanish"], ["it", "Italian"], ["pt", "Portuguese"], ["nl", "Dutch"],
  ["pl", "Polish"], ["tr", "Turkish"], ["ru", "Russian"], ["uk", "Ukrainian"], ["ar", "Arabic"], ["hi", "Hindi"], ["zh", "Chinese"], ["ja", "Japanese"],
  ["ko", "Korean"], ["sv", "Swedish"], ["el", "Greek"], ["he", "Hebrew"], ["vi", "Vietnamese"], ["id", "Indonesian"]];
const LANG_NAMES = Object.fromEntries(LANGS);
const KOKORO = new Set(["en", "es", "fr", "hi", "it", "ja", "pt", "zh"]);

// --------------------------------------------------------------- popover
export function popover(button, title, build, { id = "" } = {}) {
  const box = h("div", { class: "nyx-web-pop", role: "dialog", "aria-label": title, id });
  const head = h("div", { class: "flex items-baseline gap-2" }, h("strong", { class: "flex-1 text-[12.5px] text-fg" }, title));
  const close = h("button", { type: "button", class: "nyx-btn nyx-btn-sm nyx-btn-ghost !px-1.5", "aria-label": "close" }, "×");
  head.append(close);
  box.append(head);
  const body = h("div", { class: "space-y-2.5" });
  box.append(body);
  const outside = (event) => {
    if (!box.contains(event.target) && !button.contains(event.target)) done(false);
  };
  const done = (focus = true) => {
    box.remove();
    document.removeEventListener("pointerdown", outside, true);
    button.setAttribute("aria-expanded", "false");
    if (focus) button.focus();
  };
  close.addEventListener("click", () => done());
  box.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      done();
    }
    event.stopPropagation();
  });
  const rect = button.getBoundingClientRect();
  box.style.top = `${Math.round(rect.bottom + 6)}px`;
  box.style.right = `${Math.max(8, Math.round(window.innerWidth - rect.right))}px`;
  document.body.append(box);
  document.addEventListener("pointerdown", outside, true);
  button.setAttribute("aria-expanded", "true");
  build(body, done);
  const first = box.querySelector("button:not([disabled]), input, select");
  if (first) first.focus();
  return { box, done };
}

const row = (...kids) => h("div", { class: "flex flex-wrap items-center gap-1.5" }, ...kids);
const button = (label, onClick, cls = "", attrs = {}) => {
  const b = h("button", { type: "button", class: `nyx-btn nyx-btn-sm ${cls}`, ...attrs }, label);
  b.addEventListener("click", onClick);
  return b;
};

// ---------------------------------------------------------------- shield
export function createShield(kit) {
  const prefs = { adblock: true };
  async function loadPrefs() {
    try {
      Object.assign(prefs, await api("/api/browser/prefs"));
    } catch (err) {
      console.debug(err);
    }
    paint();
    return prefs;
  }
  function paint() {
    const tab = kit.active();
    const count = kit.isLive(tab) && tab.live ? tab.live.blocked || 0 : 0;
    kit.els.shieldCount.hidden = !count || !prefs.adblock;
    kit.els.shieldCount.textContent = count > 999 ? "999+" : String(count);
    kit.els.shield.classList.toggle("is-off", !prefs.adblock);
    kit.els.shield.title = withHint(prefs.adblock ? `ad blocker on${count ? ` · ${count} blocked here` : ""}` : "ad blocker off", "shift+p");
  }
  async function open() {
    const tab = kit.active();
    const host = kit.host(tab);
    let site = null;
    let blocked = { count: 0, hosts: [], refused: [] };
    try {
      [site, blocked] = await Promise.all([host ? api(`/api/browser/sites/${encodeURIComponent(host)}`) : null,
        kit.isLive(tab) ? api(`/api/browser/engine/tabs/${tab.engine}/blocked`) : blocked]);
    } catch (err) {
      console.debug(err);
    }
    popover(kit.els.shield, "ad and tracker blocker", (body, done) => {
      const toggle = h("input", { type: "checkbox", id: "web-adblock-on" });
      toggle.checked = !!prefs.adblock;
      toggle.addEventListener("change", async () => {
        await setPrefs({ adblock: toggle.checked });
        toast(toggle.checked ? "ad blocker on - reloading" : "ad blocker off - reloading", "ok", 1600);
        done(false);
      });
      body.append(h("label", { class: "flex items-center gap-2 text-fg" }, toggle, "block ads and trackers (every site)"));
      if (site) {
        const allow = h("input", { type: "checkbox", id: "web-adblock-site" });
        allow.checked = !!site.allow_ads;
        allow.addEventListener("change", async () => {
          try {
            await api(`/api/browser/sites/${encodeURIComponent(host)}`, { method: "PATCH", body: { allow_ads: allow.checked } });
            toast(allow.checked ? `ads allowed on ${site.site} - reloading` : `ads blocked on ${site.site} again`, "ok", 1800);
          } catch (err) {
            errorToast(err);
          }
          done(false);
        });
        body.append(h("label", { class: "flex items-center gap-2 text-fg" }, allow, `allow ads on ${site.site}`));
      }
      body.append(h("div", { class: "nyx-label" }, `blocked on this page: ${blocked.count || 0}`));
      const list = h("ul", { class: "max-h-40 space-y-0.5 overflow-y-auto text-[11.5px] text-dim", id: "web-blocked-hosts" });
      for (const item of blocked.hosts || []) list.append(h("li", { class: "flex gap-2" }, h("span", { class: "min-w-0 flex-1 truncate" }, item.host), h("span", { class: "text-mute" }, `×${item.count}`)));
      if (!(blocked.hosts || []).length) list.append(h("li", { class: "text-mute" }, kit.isLive(tab) ? "nothing blocked yet" : "reader mode never loads ads"));
      body.append(list);
      if ((blocked.refused || []).length) {
        body.append(h("div", { class: "nyx-label" }, "refused for your safety"),
          h("ul", { class: "max-h-24 space-y-0.5 overflow-y-auto text-[11px] text-warn" }, blocked.refused.slice(-8).map((r) => h("li", { class: "truncate" }, `${r.host}: ${r.reason}`))));
      }
      if (site && site.components && site.components.length) {
        body.append(h("div", { class: "nyx-label" }, `hidden components on ${site.site}`));
        const comps = h("ul", { class: "space-y-1 text-[11.5px]", id: "web-components" });
        const base = `/api/browser/sites/${encodeURIComponent(host)}/components`;
        const fill = (page) => {
          for (const c of page.components) {
            comps.append(h("li", { class: "flex items-center gap-2" }, h("code", { class: "min-w-0 flex-1 truncate" }, c.selector),
              button("remove", async () => {
                await api(`${base}/${c.id}`, { method: "DELETE" }).catch(errorToast);
                done(false);
              }, "nyx-btn-ghost")));
          }
        };
        body.append(comps, row(button("remove all for this site", async () => {
          if (!(await confirmDialog({ title: "remove hidden components", text: `Show every component you hid on ${site.site} again?`, confirm: "remove all" }))) return;
          await api(base, { method: "DELETE" }).catch(errorToast);
          done(false);
        }, "nyx-btn-ghost")));
        if (!site.next_cursor) fill(site);
        else pager({ after: comps, render: fill, load: (cursor, signal) => (cursor ? api(`${base}?limit=50${cursorParam(cursor)}`, { signal }) : site) }).reset();
      }
      const lists = h("ul", { class: "space-y-1 text-[11.5px]", id: "web-filter-lists" });
      for (const l of prefs.lists || []) {
        const on = h("input", { type: "checkbox", disabled: l.id === "builtin" });
        on.checked = !!l.enabled;
        on.addEventListener("change", async () => {
          const wanted = Object.fromEntries((prefs.lists || []).filter((x) => x.id !== "builtin").map((x) => [x.id, x.id === l.id ? on.checked : !!x.enabled]));
          await setPrefs({ lists: wanted });
          if (on.checked && !l.fetched_at) updateLists([l.id]);
        });
        const info = l.id === "builtin" ? "built in, works offline" : l.fetched_at
          ? `${l.rules.toLocaleString()} rules · ${l.version || "?"} · updated ${new Date(l.fetched_at).toLocaleDateString()}` : l.error || "not downloaded yet";
        lists.append(h("li", {}, h("label", { class: "flex items-center gap-2 text-fg" }, on, l.title), h("div", { class: "pl-6 text-mute" }, `${info} · ${l.license}`)));
      }
      body.append(h("div", { class: "nyx-label" }, "filter lists"), lists,
        row(button("update filter lists", () => updateLists(["easylist", "easyprivacy"]), "nyx-btn-ghost", { id: "web-filters-update" }),
          h("a", { href: "/api/browser/blocker/export", class: "nyx-btn nyx-btn-sm nyx-btn-ghost", download: "", "data-no-pjax": "" }, "export settings")),
        h("p", { class: "text-[10.5px] text-mute" }, "EasyList and EasyPrivacy by the EasyList authors (GPLv3 / CC BY-SA 3.0), downloaded on demand into your DATA folder. The blocker only ever blocks more: it never lets a page reach this computer or your network."));
    }, { id: "web-shield-pop" });
  }
  async function updateLists(names) {
    try {
      const { job_id: jobId } = await api("/api/browser/filters/update", { method: "POST", body: { lists: names } });
      toast("downloading the filter lists…", "info", 1800);
      new JobStream(jobId, { end: () => loadPrefs().then(() => toast("filter lists updated", "ok", 1600)) });
    } catch (err) {
      errorToast(err);
    }
  }
  async function setPrefs(changes) {
    try {
      Object.assign(prefs, await api("/api/browser/prefs", { method: "PATCH", body: changes }));
    } catch (err) {
      errorToast(err);
    }
    paint();
  }
  kit.els.shield.addEventListener("click", open);
  return { prefs, loadPrefs, paint, open, setPrefs };
}

// ------------------------------------------------------- website dark mode
export function createDark(kit, shield) {
  function paint() {
    const mode = shield.prefs.dark_mode || "app";
    const label = (DARK.find(([k]) => k === mode) || DARK[0])[1];
    kit.els.dark.dataset.mode = mode;
    kit.els.dark.title = withHint(`website dark mode: ${label} · right-click for this site`, "d");
    kit.els.dark.setAttribute("aria-label", `website dark mode: ${label}`);
  }
  async function cycle() {
    const order = DARK.map(([k]) => k);
    const next = order[(order.indexOf(shield.prefs.dark_mode || "app") + 1) % order.length];
    await shield.setPrefs({ dark_mode: next });
    paint();
    toast(`website dark mode: ${(DARK.find(([k]) => k === next) || DARK[0])[1]}`, "info", 1400);
  }
  async function siteOverride(value) {
    const host = kit.host(kit.active());
    if (!host) return;
    try {
      const site = await api(`/api/browser/sites/${encodeURIComponent(host)}`, { method: "PATCH", body: { dark: value } });
      toast(value ? `${site.site}: always ${value}` : `${site.site}: follows the global mode`, "ok", 1600);
    } catch (err) {
      errorToast(err);
    }
  }
  kit.els.dark.addEventListener("click", cycle);
  kit.els.dark.addEventListener("contextmenu", (event) => { // one click to fix a site that force-dark makes unreadable
    event.preventDefault();
    const host = kit.host(kit.active());
    if (!host) return;
    popover(kit.els.dark, `dark mode on ${host}`, (body, done) => {
      for (const [value, label] of [["light", "always light on this site"], ["dark", "always dark on this site"], ["", "follow the global mode"]]) {
        body.append(button(label, () => {
          done(false);
          siteOverride(value);
        }, "w-full justify-start", { "data-dark": value || "follow" }));
      }
    }, { id: "web-dark-pop" });
  });
  return { paint, cycle, siteOverride };
}

// --------------------------------------------------------- browser settings
export function createSettings(kit, shield, dark) {
  async function open() {
    await shield.loadPrefs();
    const prefs = shield.prefs;
    popover(kit.els.settings, "browser settings", (body) => {
      const engineSel = h("select", { class: "nyx-input", id: "web-set-search", "aria-label": "search engine" },
        (prefs.search_engines || []).map((e) => h("option", { value: e.id }, e.title)));
      engineSel.value = prefs.search_engine || "duckduckgo";
      const template = h("input", { class: "nyx-input", id: "web-set-template", maxlength: "500", placeholder: "https://search.example/?q={q}",
        "aria-label": "custom search address", hidden: engineSel.value !== "custom" });
      template.value = prefs.search_template || "";
      engineSel.addEventListener("change", async () => {
        template.hidden = engineSel.value !== "custom";
        if (engineSel.value !== "custom" || template.value.includes("{q}")) await shield.setPrefs({ search_engine: engineSel.value });
      });
      template.addEventListener("change", () => shield.setPrefs({ search_engine: "custom", search_template: template.value.trim() }));
      const darkSel = h("select", { class: "nyx-input", id: "web-set-dark", "aria-label": "website dark mode" }, DARK.map(([k, label]) => h("option", { value: k }, label)));
      darkSel.value = prefs.dark_mode || "app";
      darkSel.addEventListener("change", async () => {
        await shield.setPrefs({ dark_mode: darkSel.value });
        dark.paint();
      });
      const ads = h("input", { type: "checkbox", id: "web-set-adblock" });
      ads.checked = !!prefs.adblock;
      ads.addEventListener("change", () => shield.setPrefs({ adblock: ads.checked }));
      const lang = h("select", { class: "nyx-input", id: "web-set-translate", "aria-label": "translate into" }, LANGS.map(([code, name]) => h("option", { value: code }, name)));
      lang.value = LANG_NAMES[prefs.translate_to] ? prefs.translate_to : "en";
      lang.addEventListener("change", () => shield.setPrefs({ translate_to: lang.value }));
      const rules = h("ul", { class: "space-y-1 text-[11.5px]", id: "web-set-auto" });
      const paintRules = () => {
        clear(rules);
        for (const code of shield.prefs.auto_translate || []) {
          rules.append(h("li", { class: "flex items-center gap-2" }, h("span", { class: "flex-1" }, `always translate ${LANG_NAMES[code] || code} pages`),
            button("×", async () => {
              await shield.setPrefs({ auto_translate: (shield.prefs.auto_translate || []).filter((x) => x !== code) });
              paintRules();
            }, "nyx-btn-ghost !px-1.5", { "aria-label": `stop translating ${LANG_NAMES[code] || code} pages automatically` })));
        }
        if (!rules.firstChild) rules.append(h("li", { class: "text-mute" }, "no automatic translations"));
      };
      paintRules();
      body.append(
        h("label", { class: "block" }, h("span", { class: "nyx-label" }, "search with"), engineSel, template),
        h("label", { class: "block" }, h("span", { class: "nyx-label" }, "website dark mode"), darkSel),
        h("label", { class: "flex items-center gap-2 text-fg" }, ads, "block ads and trackers"),
        h("label", { class: "block" }, h("span", { class: "nyx-label" }, "translate pages into"), lang), rules,
        h("p", { class: "text-[10.5px] text-mute" }, kit.engine().available
          ? "Live pages run in Chromium on your NEURONYX server (one private session per tab)."
          : `Reader mode only: ${kit.engine().reason || "the Chromium engine is not available"}.`));
    }, { id: "web-settings-pop" });
  }
  kit.els.settings.addEventListener("click", open);
  return { open };
}

// ---------------------------------------------------------- element picker
export function createPicker(kit) {
  let session = null;
  function stop() {
    if (!session) return;
    const view = kit.view();
    if (view) view.setMode(null);
    if (session.panel) session.panel.remove();
    helper("mark", "").catch(() => {});
    const done = session.done;
    session = null;
    kit.els.pick.setAttribute("aria-pressed", "false");
    if (done) done(null);
  }
  const helper = (name, ...args) => {
    const tab = kit.active();
    return api(`/api/browser/engine/tabs/${tab.engine}/helper/${name}`, { method: "POST", body: { args } }).then((r) => r.result);
  };
  function paint(info) {
    if (!session) return;
    session.info = info;
    clear(session.meta);
    if (!info) {
      session.meta.append("point at something on the page");
      return;
    }
    session.meta.append(h("code", { class: "text-fg" }, `${info.tag}${info.id ? `#${info.id}` : ""}${info.classes.length ? `.${info.classes.join(".")}` : ""}`),
      ` · ${Math.round(info.box.w)}×${Math.round(info.box.h)}`);
    if (document.activeElement !== session.input) session.input.value = info.selector;
    session.count.textContent = info.count < 0 ? "not a valid selector" : `${info.count} element(s) on this page`;
  }
  async function check() {
    const selector = session.input.value.trim();
    try {
      const n = await helper("count", selector);
      session.count.textContent = n < 0 ? "not a valid selector" : `${n} element(s) on this page`;
      await helper("mark", n > 0 ? selector : "");
      return n;
    } catch (err) {
      session.count.textContent = err.message || "not allowed";
      return -1;
    }
  }
  // mode "hide" (component blocker) or "shot" (screenshot of one element); resolves the chosen selector
  function start(mode = "hide") {
    const tab = kit.active();
    if (!kit.isLive(tab)) {
      toast("the element picker works on live pages (switch reader mode off)", "info");
      return Promise.resolve(null);
    }
    stop();
    return new Promise((resolve) => {
      const input = h("input", { class: "nyx-input font-mono text-[11.5px]", id: "web-pick-selector", maxlength: "300", "aria-label": "CSS selector", spellcheck: "false" });
      const meta = h("div", { class: "text-[11.5px] text-dim", id: "web-pick-meta" }, "point at something on the page, click to choose it");
      const count = h("div", { class: "text-[11.5px] text-mute", id: "web-pick-count" });
      let timer = 0;
      input.addEventListener("input", () => {
        clearTimeout(timer);
        timer = setTimeout(check, 250);
      });
      const act = h("div", { class: "flex flex-wrap gap-1.5" });
      const panel = h("div", { class: "nyx-web-picker", id: "web-picker", role: "dialog", "aria-label": mode === "shot" ? "pick an element to capture" : "hide a component" },
        h("strong", { class: "text-[12.5px] text-fg" }, mode === "shot" ? "screenshot: pick an element" : "component blocker"), meta, input, count,
        row(button("wider", async () => paint(await helper("wider")), "nyx-btn-ghost", { id: "web-pick-wider" }),
          button("narrower", async () => paint(await helper("narrower")), "nyx-btn-ghost", { id: "web-pick-narrower" }),
          button("pick again", () => { session.frozen = false; }, "nyx-btn-ghost")), act);
      session = { panel, input, meta, count, frozen: false, info: null, done: resolve, mode };
      if (mode === "shot") {
        act.append(button("capture this element", async () => {
          const selector = input.value.trim();
          if ((await check()) < 1) return;
          session.done = null;
          stop();
          resolve(selector);
        }, "nyx-btn-primary", { id: "web-pick-capture" }));
      } else {
        act.append(button("hide on this site", async () => {
          const selector = input.value.trim();
          if ((await check()) < 1) return;
          try {
            await api(`/api/browser/sites/${encodeURIComponent(kit.host(kit.active()))}/components`, { method: "POST", body: { selector } });
            toast("hidden on every page of this site (manage it in the shield panel)", "ok", 2400);
          } catch (err) {
            errorToast(err);
            return;
          }
          session.done = null;
          stop();
          resolve(selector);
        }, "nyx-btn-primary", { id: "web-pick-hide" }), button("zap once", async () => {
          const selector = input.value.trim();
          const removed = await helper("zap", selector).catch(() => -1);
          toast(removed > 0 ? `removed ${removed} element(s) from this page only` : "nothing removed", "info", 1600);
          stop();
        }, "", { id: "web-pick-zap" }));
      }
      act.append(button("cancel (Esc)", stop, "nyx-btn-ghost"));
      panel.addEventListener("keydown", (event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          stop();
        }
        event.stopPropagation();
      });
      kit.els.live.append(panel);
      kit.els.pick.setAttribute("aria-pressed", "true");
      let busy = false;
      kit.view().setMode({
        move: async (p) => {
          if (!session || session.frozen || busy) return;
          busy = true;
          try {
            paint(await helper("pickAt", p.x, p.y));
          } catch (err) {
            console.debug(err);
          }
          busy = false;
        },
        down: async (p) => {
          if (!session) return;
          session.frozen = true;
          paint(await helper("pickAt", p.x, p.y));
          input.focus();
        },
        cancel: stop,
      });
      kit.view().focus();
    });
  }
  kit.els.pick.addEventListener("click", () => (session ? stop() : start("hide")));
  return { start, stop, get active() { return !!session; } };
}

// ------------------------------------------------------------- screenshots
export function createShots(kit, picker) {
  async function take(mode) {
    const tab = kit.active();
    if (!kit.isLive(tab)) {
      startAppScreenshot(); // reader mode: the app's own capture
      return;
    }
    const body = { mode };
    if (mode === "region") {
      const region = await kit.view().selectRegion();
      if (!region) return;
      Object.assign(body, region);
    } else if (mode === "element") {
      const selector = await picker.start("shot");
      if (!selector) return;
      body.selector = selector;
    }
    try {
      const resp = await api(`/api/browser/engine/tabs/${tab.engine}/screenshot`, { method: "POST", body, raw: true });
      if (!resp.ok) throw new Error((await resp.json().catch(() => ({}))).detail || `screenshot failed (${resp.status})`);
      const blob = await resp.blob();
      await openScreenshotEditor(blob, { title: (tab.live && tab.live.title) || tab.title || "web page", origin: `web: ${kit.host(tab)}` });
    } catch (err) {
      errorToast(err, "no screenshot");
    }
  }
  function menu() {
    const tab = kit.active();
    if (!kit.isLive(tab)) {
      startAppScreenshot();
      return;
    }
    popover(kit.els.shot, "screenshot", (body, done) => {
      for (const [mode, label] of [["visible", "visible area"], ["full", "full page"], ["region", "a region (drag)"], ["element", "one element (pick it)"]]) {
        body.append(button(label, () => {
          done(false);
          take(mode);
        }, "w-full justify-start", { "data-shot": mode }));
      }
    }, { id: "web-shot-pop" });
  }
  kit.els.shot.addEventListener("click", menu);
  return { take, menu };
}

// ------------------------------------------------------------- translation
export function createTranslate(kit, shield) {
  const state = { job: null, tabKey: "", blocks: [], original: [], to: "", from: "", side: false, live: null };
  const target = () => shield.prefs.translate_to || storage.get("browser:translate-to", "en") || "en";

  function source(tab) {
    if (kit.isLive(tab)) return { tab: tab.engine, private: tab.private };
    if (tab.page && tab.page.kind === "saved") return { item_id: tab.page.id };
    return { url: kit.pageUrl(tab), private: tab.private };
  }

  async function detect(tab) {
    try {
      return await api("/api/browser/translate/detect", { method: "POST", body: { to: target(), ...source(tab) } });
    } catch (err) {
      console.debug(err);
      return null;
    }
  }

  async function open() {
    const tab = kit.active();
    if (!kit.pageUrl(tab)) {
      toast("open a page first", "info");
      return;
    }
    const found = await detect(tab);
    popover(kit.els.translate, "translate this page", (body, done) => {
      const select = h("select", { class: "nyx-input", id: "web-translate-to", "aria-label": "translate into" },
        LANGS.map(([code, name]) => h("option", { value: code }, name)), h("option", { value: "__other" }, "another language…"));
      const other = h("input", { class: "nyx-input", placeholder: "type a language, e.g. Swahili", maxlength: "40", hidden: true, "aria-label": "language" });
      const current = target();
      if (LANG_NAMES[current]) select.value = current;
      else {
        select.value = "__other";
        other.hidden = false;
        other.value = current;
      }
      select.addEventListener("change", () => {
        other.hidden = select.value !== "__other";
      });
      const picked = () => (select.value === "__other" ? other.value.trim() : select.value) || "en";
      const info = found ? (found.same ? `this page is already in ${found.to_name}` : `this page looks ${found.name || "unknown"}${found.sure ? "" : " (not sure)"}`) : "";
      const go = button("translate", async () => {
        const to = picked();
        storage.set("browser:translate-to", to);
        await shield.setPrefs({ translate_to: to });
        done(false);
        run(to, found);
      }, "nyx-btn-primary", { id: "web-translate-go" });
      if (found && found.same && found.to === picked()) go.disabled = true;
      select.addEventListener("change", () => {
        go.disabled = !!(found && found.same && found.to === picked());
      });
      body.append(h("label", { class: "block" }, h("span", { class: "nyx-label" }, "into"), select, other),
        h("p", { class: "text-[11.5px] text-dim", id: "web-translate-info" }, info), row(go));
      if (found && found.language && !found.same) {
        const auto = h("input", { type: "checkbox", id: "web-translate-auto" });
        auto.checked = (shield.prefs.auto_translate || []).includes(found.language);
        auto.addEventListener("change", async () => {
          const rules = new Set(shield.prefs.auto_translate || []);
          if (auto.checked) rules.add(found.language);
          else rules.delete(found.language);
          await shield.setPrefs({ auto_translate: Array.from(rules) });
        });
        body.append(h("label", { class: "flex items-center gap-2 text-fg" }, auto, `always translate ${found.name} pages`));
      }
      body.append(h("p", { class: "text-[10.5px] text-mute" }, "Translated on this computer by the local model - nothing leaves it. It can make mistakes; code, links and numbers are kept."));
    }, { id: "web-translate-pop" });
  }

  function banner(text, actions) {
    const bar = kit.translateBar();
    clear(bar);
    bar.hidden = !text;
    if (!text) return;
    bar.append(h("span", { class: "min-w-0 flex-1" }, text), ...actions);
  }

  function stop({ restore = true } = {}) {
    if (state.job) state.job.close();
    state.job = null;
    const tab = kit.active();
    if (state.live && tab && tab.engine === state.live && restore) {
      api(`/api/browser/engine/tabs/${state.live}/translate`, { method: "DELETE" }).catch(() => {});
    }
    state.live = null;
    if (restore && state.tabKey) {
      state.tabKey = "";
      state.blocks = [];
      kit.rerender();
    }
    banner("", []);
  }

  function paintReader() {
    const article = kit.readerArticle();
    if (!article || !state.blocks.length) return;
    clear(article);
    if (state.side) {
      article.classList.add("is-side");
      state.original.forEach((b, i) => {
        const left = h("div", { class: "nyx-web-side-orig" });
        const right = h("div", { class: "nyx-web-side-tr" });
        renderInto(left, b.md);
        renderInto(right, state.blocks[i] == null ? b.md : state.blocks[i]);
        article.append(h("div", { class: "nyx-web-side-row" }, left, right));
      });
      return;
    }
    article.classList.remove("is-side");
    renderInto(article, state.original.map((b, i) => (state.blocks[i] == null ? b.md : state.blocks[i])).join("\n\n"));
  }

  function readerBanner(done) {
    const from = state.from ? (LANG_NAMES[state.from] || state.from) : "the page's language";
    const to = LANG_NAMES[state.to] || state.to;
    banner(`${done ? "translated" : "translating"} from ${from} to ${to} by the local model - may contain mistakes`, [
      button("show original", () => stop(), "nyx-btn-ghost", { id: "web-translate-original" }),
      button(state.side ? "translation only" : "side by side", () => {
        state.side = !state.side;
        paintReader();
        readerBanner(done);
      }, "nyx-btn-ghost", { id: "web-translate-side" }),
      done ? null : button("stop", () => {
        if (state.job) state.job.close();
        state.job = null;
        readerBanner(true);
      }, "nyx-btn-ghost", { id: "web-translate-stop" }),
    ].filter(Boolean));
    if (!KOKORO.has(state.to)) kit.translateBar().append(h("span", { class: "text-[11px] text-warn" }, "the default voice does not speak this language well"));
  }

  async function run(to, found = null) {
    const tab = kit.active();
    stop({ restore: false });
    state.to = to;
    state.from = found ? found.language : "";
    if (kit.isLive(tab)) {
      state.live = tab.engine;
      banner("translating the live page with the local model…", [button("show original", () => stop(), "nyx-btn-ghost", { id: "web-translate-original" })]);
      try {
        await api(`/api/browser/engine/tabs/${tab.engine}/translate`, { method: "POST", body: { to } });
      } catch (err) {
        errorToast(err);
        stop();
      }
      return;
    }
    const page = tab.page;
    state.tabKey = `${tab.id}|${page.url}|${page.kind === "saved" ? page.id : ""}`;
    state.original = splitBlocks(page.markdown || "");
    state.blocks = state.original.map(() => null);
    state.side = false;
    readerBanner(false);
    try {
      const { job_id: jobId } = await api("/api/browser/translate", { method: "POST", body: { to, ...source(tab) } });
      state.job = new JobStream(jobId, {
        progress: (d) => {
          for (const b of (d && d.blocks) || []) if (b.i < state.blocks.length) state.blocks[b.i] = b.md;
          if (kit.active() === tab) paintReader();
        },
        end: () => {
          state.job = null;
          if (state.tabKey) readerBanner(true);
          if (kit.onTranslated) kit.onTranslated(tab);
        },
      });
    } catch (err) {
      errorToast(err, "not translated");
      stop();
    }
  }

  function onLive(message) {
    if (message.state === "failed") toast(`translation failed: ${message.error}`, "warn");
    else if (message.state === "capped" || (message.state === "done" && message.capped)) toast("this page is very long: the translation covers its first 20,000 words", "info", 3600);
    if (message.state === "done" && state.live === message.tab) {
      banner(`translated by the local model into ${LANG_NAMES[state.to] || state.to} - may contain mistakes`, [button("show original", () => stop(), "nyx-btn-ghost", { id: "web-translate-original" })]);
    }
  }

  // reader re-render of the same page (tab switch): keep showing the translation
  function rendered(tab) {
    if (!state.tabKey || !tab.page) return;
    if (state.tabKey === `${tab.id}|${tab.page.url}|${tab.page.kind === "saved" ? tab.page.id : ""}`) paintReader();
    else stop({ restore: false });
  }

  async function auto(tab) {
    const rules = shield.prefs.auto_translate || [];
    if (!rules.length || state.tabKey || state.live) return;
    const found = await detect(tab);
    if (found && !found.same && rules.includes(found.language) && kit.active() === tab) run(target(), found);
  }

  kit.els.translate.addEventListener("click", open);
  return { open, run, stop, onLive, rendered, auto, target: () => state.to || target(), get active() { return !!(state.tabKey || state.live); } };
}

// same blocks as the server's split (blank lines; fenced code stays whole)
export function splitBlocks(markdown) {
  const blocks = [];
  let current = [];
  let fence = false;
  const flush = (code = false) => {
    const text = current.join("\n");
    if (text.trim()) blocks.push({ md: text, code });
    current = [];
  };
  for (const line of markdown.split("\n")) {
    if (line.trimStart().startsWith("```")) {
      if (fence) {
        current.push(line);
        flush(true);
        fence = false;
      } else {
        flush();
        current.push(line);
        fence = true;
      }
    } else if (fence) current.push(line);
    else if (!line.trim()) flush();
    else current.push(line);
  }
  flush(fence);
  return blocks;
}

// ------------------------------------------------------- password manager
export function createKey(kit) {
  let matches = [];
  let hasLogin = false;
  async function refresh() {
    const tab = kit.active();
    const origin = kit.origin(tab);
    matches = [];
    hasLogin = false;
    if (kit.isLive(tab) && origin) {
      try {
        hasLogin = !!(await api(`/api/browser/engine/tabs/${tab.engine}/helper/count`, { method: "POST", body: { args: ["input[type=password]"] } })).result;
      } catch {
        hasLogin = false;
      }
      if (vault.isUnlocked()) matches = await vault.matches(origin).catch(() => []);
    }
    paint();
  }
  function paint() {
    const locked = !vault.isUnlocked();
    const show = kit.isLive(kit.active()) && (matches.length > 0 || (hasLogin && locked));
    kit.els.key.hidden = !show;
    kit.els.key.classList.toggle("is-locked", locked);
    kit.els.key.title = withHint(locked ? "unlock the vault to fill this login" : `fill a saved login (${matches.length})`, "shift+f");
  }
  async function fill() {
    const tab = kit.active();
    const origin = kit.origin(tab);
    if (!kit.isLive(tab) || !origin) return;
    if (!vault.isUnlocked() && !(await vault.unlock())) return;
    matches = await vault.matches(origin).catch(() => []);
    paint();
    if (!matches.length) {
      toast(`no saved login for ${origin}`, "info");
      return;
    }
    const use = async (entry) => {
      let secret = await vault.reveal(entry.id);
      kit.link().send({ t: "fill", tab: tab.engine, origin, username: secret.username, password: secret.password });
      secret = null; // dropped right away
      toast(`filled the login for ${entry.username || entry.title}`, "ok", 1400);
    };
    if (matches.length === 1) {
      use(matches[0]);
      return;
    }
    popover(kit.els.key, `logins for ${new URL(origin).hostname}`, (body, done) => {
      for (const entry of matches) body.append(button(entry.username || entry.title, () => {
        done(false);
        use(entry);
      }, "w-full justify-start"));
    });
  }
  async function generate() {
    const tab = kit.active();
    const origin = kit.origin(tab);
    if (!kit.isLive(tab)) return;
    let password = generatePassword({ length: 20 });
    kit.link().send({ t: "type", tab: tab.engine, text: password });
    await vault.offerSave({ origin, username: "", password });
    password = null;
  }
  let hinted = false;
  async function offer(message) { // a login form was submitted in the live page
    let { origin, username, password } = message;
    message.password = "";
    if (!vault.isUnlocked()) {
      const snap = await api("/api/vault?limit=1").catch(() => null);
      if (!snap || !snap.configured) { // no vault yet: never ask for a master password that does not exist
        password = null;
        if (!hinted) toast("set up the password manager (Alt+Shift+P) to save logins like this one", "info", 3600);
        hinted = true;
        return;
      }
    }
    await vault.offerSave({ origin, username, password });
    password = null;
    refresh();
  }
  window.addEventListener("nyx:vault", () => refresh());
  kit.els.key.addEventListener("click", fill);
  return { refresh, fill, generate, offer, open: () => vault.open(kit.origin(kit.active()) || "") };
}
