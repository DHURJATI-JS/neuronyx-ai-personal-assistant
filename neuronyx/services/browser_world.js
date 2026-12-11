// NEURONYX built-in browser: helper script for the Chromium engine. It runs in an ISOLATED world named "nyx" in every
// frame (page scripts cannot see or call it); the engine talks to it through Runtime.evaluate and it answers through
// the nyxSend binding, which exists only in this world. Cosmetic filtering uses a constructable style sheet (not
// subject to the page's CSP); nothing here changes the page's DOM except "zap" and live translation (text nodes,
// with the originals kept so "show original" restores them). No regex.
(() => {
  if (window.__nyx) return;
  const top = window === window.top;
  const send = (msg) => {
    try {
      nyxSend(JSON.stringify(msg));
    } catch (err) {
      /* the binding is gone (closing) */
    }
  };
  const state = {
    sheet: null, siteSheet: null, mark: null, picked: null, stack: [], nodes: new Map(), ids: new WeakMap(), nextId: 1,
    originals: new Map(), observer: null, words: 0, cap: 20000, pending: new Set(), timer: 0, lastLogin: "", lastAt: 0,
    pip: -1, boxTimer: 0,
  };
  const GENERIC = []; // filled in by the engine (generic element-hiding selectors)

  // ------------------------------------------------------------ cosmetic
  function sheetOf(list, rule) {
    const sheet = new CSSStyleSheet();
    for (let i = 0; i < list.length; i += 100) {
      const chunk = list.slice(i, i + 100);
      try {
        sheet.insertRule(`${chunk.join(",")}{${rule}}`, sheet.cssRules.length);
      } catch (err) {
        for (const one of chunk) {
          try {
            sheet.insertRule(`${one}{${rule}}`, sheet.cssRules.length);
          } catch (bad) {
            /* an invalid selector is skipped */
          }
        }
      }
    }
    return sheet;
  }
  function adopt() {
    const mine = [state.sheet, state.siteSheet, state.mark].filter(Boolean);
    const others = (document.adoptedStyleSheets || []).filter((s) => !s.__nyx);
    for (const s of mine) s.__nyx = true;
    document.adoptedStyleSheets = [...others, ...mine];
  }
  function setGeneric(list) {
    state.sheet = list.length ? sheetOf(list, "display:none!important") : null;
    adopt();
  }
  function setSite(list) {
    state.siteSheet = list.length ? sheetOf(list, "display:none!important") : null;
    adopt();
    return state.siteSheet ? state.siteSheet.cssRules.length : 0;
  }
  setGeneric(GENERIC);

  // ------------------------------------------------------- login detection
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    return r.width > 2 && r.height > 2 && getComputedStyle(el).visibility !== "hidden";
  };
  const TEXTISH = ["text", "email", "tel", ""];
  function usernameFor(pw) {
    const scope = pw.form || document;
    const inputs = Array.from(scope.querySelectorAll("input"));
    const at = inputs.indexOf(pw);
    for (let i = at - 1; i >= 0; i -= 1) {
      const x = inputs[i];
      if (TEXTISH.includes((x.getAttribute("type") || "").toLowerCase()) && visible(x)) return x;
    }
    return null;
  }
  function passwordField(scope) {
    return Array.from((scope || document).querySelectorAll("input[type=password]")).find((x) => visible(x)) || null;
  }
  function capture(scope) {
    if (!top) return;
    const pw = Array.from((scope || document).querySelectorAll("input[type=password]")).find((x) => x.value);
    if (!pw) return;
    const user = usernameFor(pw);
    const key = `${location.origin}|${user ? user.value : ""}|${pw.value.length}`;
    if (key === state.lastLogin && Date.now() - state.lastAt < 4000) return;
    state.lastLogin = key;
    state.lastAt = Date.now();
    send({ t: "login", origin: location.origin, username: user ? user.value : "", password: pw.value });
  }
  if (top) {
    document.addEventListener("submit", (e) => capture(e.target), true);
    document.addEventListener("click", (e) => {
      const button = e.target && e.target.closest ? e.target.closest("button, input[type=submit], [role=button]") : null;
      if (button) capture(button.form || button.closest("form") || document);
    }, true);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && e.target && e.target.type === "password") capture(e.target.form || document);
    }, true);
  }
  // Fill one login field. The page's origin is checked, the field focused, the focus confirmed and the text inserted
  // in this ONE call: no page script runs in between, so a navigation or a focus move (say into a cross-origin ad
  // frame, or by the page's own focus handler) can never send a login anywhere but this field - it is then refused.
  function typeInto(origin, kind, value) {
    if (!top || location.origin !== origin || typeof value !== "string") return false;
    const pw = passwordField(document);
    const field = kind === "password" ? pw : pw ? usernameFor(pw) : Array.from(document.querySelectorAll("input")).find((x) => TEXTISH.includes((x.getAttribute("type") || "").toLowerCase()) && visible(x));
    if (!field) return false;
    field.scrollIntoView({ block: "center" });
    field.focus();
    field.select();
    if (document.activeElement !== field || location.origin !== origin) return false;
    return document.execCommand("insertText", false, value);
  }
  function focusedEditable() {
    const el = document.activeElement;
    if (!el) return false;
    if (el.isContentEditable) return true;
    const type = (el.getAttribute("type") || "text").toLowerCase();
    return el.tagName === "TEXTAREA" || (el.tagName === "INPUT" && ["text", "password", "email", "search", "tel", "url", "number", ""].includes(type));
  }

  // ------------------------------------------------------------- picker
  const hashed = (token) => {
    let digits = 0;
    let upper = 0;
    for (const ch of token) {
      if (ch >= "0" && ch <= "9") digits += 1;
      else if (ch >= "A" && ch <= "Z") upper += 1;
    }
    const lower = token.toLowerCase();
    return digits >= 3 || (token.length >= 6 && digits >= 1 && upper >= 1) || ["css-", "sc-", "jsx-", "emotion-", "svelte-", "_"].some((p) => lower.startsWith(p));
  };
  const esc = (value) => (window.CSS && CSS.escape ? CSS.escape(value) : value);
  function count(selector) {
    try {
      return document.querySelectorAll(selector).length;
    } catch (err) {
      return -1;
    }
  }
  function step(el) {
    let part = el.tagName.toLowerCase();
    const classes = Array.from(el.classList).filter((c) => !hashed(c)).slice(0, 2);
    if (classes.length) part += classes.map((c) => `.${esc(c)}`).join("");
    const parent = el.parentElement;
    if (parent) {
      const same = Array.from(parent.children).filter((c) => c.tagName === el.tagName && (!classes.length || classes.every((x) => c.classList.contains(x))));
      if (same.length > 1) part += `:nth-of-type(${Array.from(parent.children).filter((c) => c.tagName === el.tagName).indexOf(el) + 1})`;
    }
    return part;
  }
  function selectorFor(el) {
    if (el.id && !hashed(el.id) && count(`#${esc(el.id)}`) === 1) return `#${esc(el.id)}`;
    const parts = [];
    let node = el;
    while (node && node !== document.documentElement) {
      if (node !== el && node.id && !hashed(node.id) && count(`#${esc(node.id)}`) === 1) {
        parts.unshift(`#${esc(node.id)}`);
        break;
      }
      parts.unshift(step(node));
      const candidate = parts.join(" > ");
      if (count(candidate) === 1) return candidate;
      if (node === document.body) break;
      node = node.parentElement;
    }
    return parts.join(" > ");
  }
  function describe(el) {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const selector = selectorFor(el);
    return {
      tag: el.tagName.toLowerCase(), id: el.id || "", classes: Array.from(el.classList).slice(0, 8), selector, count: count(selector),
      box: { x: r.left, y: r.top, w: r.width, h: r.height }, page: { x: r.left + scrollX, y: r.top + scrollY, w: r.width, h: r.height },
      text: (el.innerText || "").trim().slice(0, 120),
    };
  }
  function mark(selector) {
    state.mark = null;
    if (selector && count(selector) > 0) state.mark = sheetOf([selector], "outline:3px solid #e0379b!important;outline-offset:-3px!important;background-color:rgba(224,55,155,.12)!important");
    adopt();
  }
  function pickAt(x, y) {
    const el = document.elementFromPoint(x, y);
    if (!el || el === document.documentElement) return null;
    state.picked = el === document.body ? el.firstElementChild || el : el;
    state.stack = [];
    const out = describe(state.picked);
    mark(out.selector);
    return out;
  }
  function wider() {
    const parent = state.picked && state.picked.parentElement;
    if (parent && parent !== document.documentElement) {
      state.stack.push(state.picked);
      state.picked = parent;
    }
    const out = describe(state.picked);
    if (out) mark(out.selector);
    return out;
  }
  function narrower() {
    if (state.stack.length) state.picked = state.stack.pop();
    else if (state.picked && state.picked.firstElementChild) state.picked = state.picked.firstElementChild;
    const out = describe(state.picked);
    if (out) mark(out.selector);
    return out;
  }
  function zap(selector) {
    let removed = 0;
    try {
      for (const el of document.querySelectorAll(selector)) {
        el.remove();
        removed += 1;
      }
    } catch (err) {
      return -1;
    }
    mark("");
    return removed;
  }
  function box(selector) {
    let el = null;
    try {
      el = document.querySelector(selector);
    } catch (err) {
      return null;
    }
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return { x: r.left + scrollX, y: r.top + scrollY, w: r.width, h: r.height };
  }

  // -------------------------------------------------------- what is here
  function elementAt(x, y) {
    const el = document.elementFromPoint(x, y);
    if (!el) return null;
    const link = el.closest("a[href]");
    const img = el.closest("img");
    const video = el.closest("video");
    return {
      href: link ? link.href : "", text: link ? (link.innerText || "").trim().slice(0, 200) : "",
      src: img ? img.currentSrc || img.src : "", alt: img ? img.alt || "" : "",
      video: video ? Array.from(document.querySelectorAll("video")).indexOf(video) : -1,
      editable: focusedEditable() || !!el.closest("input, textarea, [contenteditable]"),
      selection: String(getSelection() || "").slice(0, 4000),
    };
  }
  function videos() {
    return Array.from(document.querySelectorAll("video")).map((v, index) => {
      const r = v.getBoundingClientRect();
      return {
        index, src: v.currentSrc || v.src || "", paused: v.paused, muted: v.muted, volume: v.volume, time: v.currentTime,
        duration: Number.isFinite(v.duration) ? v.duration : 0, rate: v.playbackRate, width: v.videoWidth, height: v.videoHeight,
        box: { x: r.left, y: r.top, w: r.width, h: r.height }, visible: r.width > 40 && r.height > 30, title: document.title,
      };
    });
  }
  function videoCmd(index, cmd, value) {
    const v = document.querySelectorAll("video")[index];
    if (!v) return false;
    if (cmd === "play") v.play().catch(() => {});
    else if (cmd === "pause") v.pause();
    else if (cmd === "mute") v.muted = !!value;
    else if (cmd === "volume") v.volume = Math.max(0, Math.min(1, Number(value) || 0));
    else if (cmd === "seek") v.currentTime = Math.max(0, Number(value) || 0);
    else if (cmd === "rate") v.playbackRate = Math.max(0.25, Math.min(4, Number(value) || 1));
    return true;
  }
  function trackVideo(index) {
    state.pip = index;
    const report = () => {
      state.boxTimer = 0;
      const v = document.querySelectorAll("video")[state.pip];
      if (!v) return;
      const r = v.getBoundingClientRect();
      send({ t: "videobox", index: state.pip, box: { x: r.left, y: r.top, w: r.width, h: r.height }, paused: v.paused, muted: v.muted, time: v.currentTime, duration: Number.isFinite(v.duration) ? v.duration : 0 });
    };
    const later = () => {
      if (!state.boxTimer) state.boxTimer = setTimeout(report, 150);
    };
    if (!state.boxBound) {
      state.boxBound = true;
      addEventListener("scroll", later, true);
      addEventListener("resize", later);
      for (const name of ["play", "pause", "volumechange", "seeked"]) document.addEventListener(name, later, true);
    }
    report();
    return true;
  }

  // ------------------------------------------------------- translation
  const SKIP = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "CODE", "PRE", "TEXTAREA", "INPUT", "SELECT", "OPTION", "SVG", "MATH", "KBD", "SAMP", "VAR", "TEMPLATE", "IFRAME"]);
  function skipNode(node) {
    for (let el = node.parentElement; el; el = el.parentElement) {
      if (SKIP.has(el.tagName) || el.isContentEditable || el.getAttribute("translate") === "no" || (el.classList && el.classList.contains("notranslate"))) return true;
    }
    return false;
  }
  function wordsOf(text) {
    return text.split(" ").filter((w) => w.trim()).length;
  }
  function collect(root, budget) {
    const items = [];
    const walker = document.createTreeWalker(root || document.body, NodeFilter.SHOW_TEXT);
    const seen = [];
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const text = node.nodeValue;
      if (!text || !text.trim() || text.trim().length < 2 || state.ids.has(node) || skipNode(node)) continue;
      const parent = node.parentElement;
      const r = parent ? parent.getBoundingClientRect() : { top: 0, bottom: 0, width: 0, height: 0 };
      if (r.width === 0 && r.height === 0) continue;
      const inView = r.bottom > 0 && r.top < innerHeight;
      seen.push({ node, inView, top: r.top });
    }
    seen.sort((a, b) => (a.inView === b.inView ? 0 : a.inView ? -1 : 1));
    for (const entry of seen) {
      const words = wordsOf(entry.node.nodeValue);
      if (state.words + words > state.cap || words > budget) break;
      budget -= words;
      state.words += words;
      const id = state.nextId++;
      state.ids.set(entry.node, id);
      state.nodes.set(id, entry.node);
      items.push({ id, text: entry.node.nodeValue.trim(), inView: entry.inView });
    }
    return items;
  }
  function collectText(budget) {
    const items = collect(document.body, budget || state.cap);
    if (!state.observer) {
      state.observer = new MutationObserver((records) => {
        for (const r of records) for (const n of r.addedNodes) state.pending.add(n);
        if (!state.timer) {
          state.timer = setTimeout(() => {
            state.timer = 0;
            const more = [];
            for (const n of state.pending) {
              if (!n.isConnected) continue;
              if (n.nodeType === 3) more.push(...collect(n.parentElement || document.body, 2000));
              else if (n.nodeType === 1) more.push(...collect(n, 2000));
              if (more.length > 400) break;
            }
            state.pending.clear();
            if (more.length) send({ t: "translate-more", items: more });
            if (state.words >= state.cap) send({ t: "translate-cap", words: state.words });
          }, 800);
        }
      });
      state.observer.observe(document.body, { childList: true, subtree: true });
    }
    return { items, words: state.words, capped: state.words >= state.cap };
  }
  function keepSpace(original, text) {
    const lead = original.length - original.trimStart().length;
    const trail = original.length - original.trimEnd().length;
    return original.slice(0, lead) + text + original.slice(original.length - trail);
  }
  function applyText(items) {
    let done = 0;
    for (const item of items) {
      const node = state.nodes.get(item.id);
      if (!node || !node.isConnected) continue;
      if (!state.originals.has(node)) state.originals.set(node, node.nodeValue);
      node.nodeValue = keepSpace(state.originals.get(node), item.text);
      done += 1;
    }
    return done;
  }
  function restoreText() {
    if (state.observer) state.observer.disconnect();
    state.observer = null;
    let done = 0;
    for (const [node, text] of state.originals) {
      if (node.isConnected) {
        node.nodeValue = text;
        done += 1;
      }
    }
    state.originals.clear();
    state.nodes.clear();
    state.ids = new WeakMap();
    state.words = 0;
    return done;
  }

  // reader snapshot: a clone of the rendered DOM without the blocked elements (the live page is not touched)
  function snapshot(selectors) {
    const clone = document.documentElement.cloneNode(true);
    for (const sel of selectors) {
      try {
        for (const el of clone.querySelectorAll(sel)) el.remove();
      } catch (err) {
        /* skip */
      }
    }
    for (const el of clone.querySelectorAll("script, style, noscript, template")) el.remove();
    return { html: `<!doctype html>${clone.outerHTML}`.slice(0, 6000000), url: location.href, title: document.title, lang: document.documentElement.lang || "" };
  }

  window.__nyx = {
    setGeneric, setSite, typeInto, focusedEditable, pickAt, wider, narrower, mark, count, zap, box, elementAt, videos, videoCmd,
    trackVideo, collectText, applyText, restoreText, snapshot, translated: () => state.originals.size,
  };
  send({ t: "hello", host: location.hostname, top });
})();
