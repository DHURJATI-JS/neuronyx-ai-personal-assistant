// Live view of a Chromium tab (the built-in browser's real engine): the /ws/browser socket, the screencast canvas and
// the mouse / keyboard / IME input forwarded to the page. Frames are drawn with createImageBitmap (no img-src, no
// innerHTML); printable text goes through a hidden textarea (input / composition events), so IMEs work; other keys
// go as key events. F6 or Ctrl+L leaves the page; Alt shortcuts stay the app's. No regex.
import { csrfToken, h } from "../core.js";

export class LiveLink {
  constructor(handlers = {}) {
    this.handlers = handlers;
    this.ws = null;
    this.queue = [];
    this.req = 0;
    this.waiting = new Map();
    this.closed = false;
    this.retry = 0;
    this.ready = false;
    this.connect();
  }

  connect() {
    const ws = new WebSocket(`${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}/ws/browser`);
    ws.binaryType = "arraybuffer";
    this.ws = ws;
    ws.addEventListener("open", () => {
      ws.send(JSON.stringify({ t: "hello", csrf: csrfToken(), dark: this.handlers.dark ? this.handlers.dark() : true }));
      this.retry = 0;
      const pending = this.queue;
      this.queue = [];
      for (const text of pending) ws.send(text);
      if (this.handlers.open) this.handlers.open();
    });
    ws.addEventListener("message", (event) => {
      if (typeof event.data !== "string") {
        const bytes = new Uint8Array(event.data);
        const size = bytes[0];
        const tab = new TextDecoder().decode(bytes.subarray(1, 1 + size));
        if (this.handlers.frame) this.handlers.frame(tab, bytes.subarray(1 + size));
        return;
      }
      let message;
      try {
        message = JSON.parse(event.data);
      } catch {
        return;
      }
      if (message.t === "ready") this.ready = true;
      const waiter = message.req ? this.waiting.get(message.req) : null;
      if (waiter && (message.t === "opened" || message.t === "error")) {
        this.waiting.delete(message.req);
        if (message.t === "opened") waiter.resolve(message);
        else waiter.reject(Object.assign(new Error(message.message || "failed"), { kind: message.kind }));
        return;
      }
      if (this.handlers.message) this.handlers.message(message);
    });
    ws.addEventListener("close", () => {
      this.ready = false;
      for (const waiter of this.waiting.values()) waiter.reject(new Error("the live view disconnected"));
      this.waiting.clear();
      if (this.closed) return;
      this.retry = Math.min(this.retry + 1, 6);
      setTimeout(() => {
        if (!this.closed) this.connect();
      }, 300 * 2 ** this.retry);
      if (this.handlers.down) this.handlers.down();
    });
  }

  send(message) {
    const text = JSON.stringify(message);
    if (this.ws && this.ws.readyState === 1) this.ws.send(text);
    else if (this.queue.length < 200) this.queue.push(text);
  }

  request(message, timeout = 90000) {
    this.req += 1;
    const req = this.req;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        if (this.waiting.delete(req)) reject(new Error("the browser engine did not answer"));
      }, timeout);
      this.waiting.set(req, { resolve: (v) => { clearTimeout(timer); resolve(v); }, reject: (e) => { clearTimeout(timer); reject(e); } });
      this.send({ ...message, req });
    });
  }

  close() {
    this.closed = true;
    if (this.ws) this.ws.close();
  }
}

const keyMods = (event) => [event.altKey && "Alt", event.ctrlKey && "Control", event.metaKey && "Meta", event.shiftKey && "Shift"].filter(Boolean);

export class LiveView {
  constructor(root, link, hooks = {}) {
    this.root = root;
    this.link = link;
    this.hooks = hooks;
    this.tab = null;
    this.size = { w: 0, h: 0, dpr: 1 };
    this.mode = null; // { move(p), down(p), up(p) } while picking an element or a region
    this.pending = null;
    this.drawing = false;
    this.down = new Set();
    this.moveFrame = 0;
    this.lastMove = null;
    this.canvas = h("canvas", { class: "nyx-live-canvas", id: "web-live-canvas", role: "img", "aria-label": "the live page: click it to use it, F6 or Ctrl+L leaves it" });
    this.input = h("textarea", { class: "nyx-live-input", id: "web-live-input", "aria-label": "keyboard input for the live page", autocomplete: "off",
      autocapitalize: "off", spellcheck: "false", rows: "1" });
    this.overlay = h("div", { class: "nyx-live-overlay", "aria-live": "polite" });
    this.banner = h("div", { class: "nyx-live-banner", role: "status", hidden: true });
    root.append(this.canvas, this.input, this.overlay, this.banner);
    this.paint = this.canvas.getContext("2d");
    this.wire();
    this.observer = new ResizeObserver(() => this.measure());
    this.observer.observe(root);
  }

  // ------------------------------------------------------------ geometry
  measure() {
    const rect = this.root.getBoundingClientRect();
    const dpr = Math.min(2, Math.max(1, Math.round((window.devicePixelRatio || 1) * 4) / 4));
    const w = Math.round(rect.width);
    const hgt = Math.round(rect.height);
    if (w < 80 || hgt < 80 || (w === this.size.w && hgt === this.size.h && dpr === this.size.dpr)) return;
    this.size = { w, h: hgt, dpr };
    this.canvas.width = Math.round(w * dpr);
    this.canvas.height = Math.round(hgt * dpr);
    clearTimeout(this.sizeTimer);
    this.sizeTimer = setTimeout(() => {
      if (this.tab) this.link.send({ t: "size", tab: this.tab, w, h: hgt });
    }, 160);
  }

  point(event) {
    const rect = this.canvas.getBoundingClientRect();
    return { x: Math.round(event.clientX - rect.left), y: Math.round(event.clientY - rect.top) };
  }

  // -------------------------------------------------------------- tabs
  show(tab) {
    if (this.tab && this.tab !== tab) this.link.send({ t: "detach", tab: this.tab });
    this.root.hidden = false;
    this.measure();
    if (this.tab !== tab) {
      this.tab = tab;
      this.paint.clearRect(0, 0, this.canvas.width, this.canvas.height);
      this.link.send({ t: "attach", tab, role: "view", w: this.size.w, h: this.size.h });
    }
  }

  hide() {
    if (this.tab) this.link.send({ t: "detach", tab: this.tab });
    this.tab = null;
    this.root.hidden = true;
    this.setMode(null);
  }

  reattach() {
    if (this.tab) this.link.send({ t: "attach", tab: this.tab, role: "view", w: this.size.w, h: this.size.h });
  }

  frame(tab, bytes) {
    if (tab !== this.tab) return;
    this.pending = bytes;
    if (!this.drawing) this.drawNext();
  }

  async drawNext() {
    this.drawing = true;
    while (this.pending) {
      const bytes = this.pending;
      this.pending = null;
      try {
        const bitmap = await createImageBitmap(new Blob([bytes], { type: "image/jpeg" }));
        this.paint.drawImage(bitmap, 0, 0, this.canvas.width, this.canvas.height);
        bitmap.close();
        this.root.dataset.frames = String(Number(this.root.dataset.frames || 0) + 1);
      } catch {
        /* a broken frame: wait for the next one */
      }
    }
    this.drawing = false;
  }

  focus() {
    this.input.focus({ preventScroll: true });
  }

  focused() {
    return document.activeElement === this.input;
  }

  setMode(mode) {
    this.mode = mode;
    this.root.classList.toggle("is-picking", !!mode);
  }

  notice(text, kind = "info") {
    this.banner.textContent = text;
    this.banner.dataset.kind = kind;
    this.banner.hidden = !text;
    clearTimeout(this.bannerTimer);
    if (text) {
      this.bannerTimer = setTimeout(() => {
        this.banner.hidden = true;
      }, 7000);
    }
  }

  // --------------------------------------------------------------- input
  wire() {
    const canvas = this.canvas;
    canvas.addEventListener("pointerdown", (event) => {
      if (!this.tab) return;
      const p = this.point(event);
      if (this.mode) {
        event.preventDefault();
        if (this.mode.down) this.mode.down(p, event);
        return;
      }
      if (event.button === 2) return; // our own menu (contextmenu)
      event.preventDefault();
      this.focus();
      canvas.setPointerCapture(event.pointerId);
      this.link.send({ t: "mouse", tab: this.tab, e: "down", ...p, b: event.button, n: Math.max(1, event.detail || 1), m: keyMods(event) });
    });
    canvas.addEventListener("pointermove", (event) => {
      if (!this.tab) return;
      this.lastMove = { p: this.point(event), event };
      if (this.moveFrame) return;
      this.moveFrame = requestAnimationFrame(() => {
        this.moveFrame = 0;
        const { p } = this.lastMove;
        if (this.mode) {
          if (this.mode.move) this.mode.move(p);
          return;
        }
        this.link.send({ t: "mouse", tab: this.tab, e: "move", ...p });
        if (this.hooks.hover) this.hooks.hover(p);
      });
    });
    canvas.addEventListener("pointerup", (event) => {
      if (!this.tab) return;
      const p = this.point(event);
      if (this.mode) {
        if (this.mode.up) this.mode.up(p, event);
        return;
      }
      if (event.button === 2) return;
      this.link.send({ t: "mouse", tab: this.tab, e: "up", ...p, b: event.button, n: Math.max(1, event.detail || 1), m: keyMods(event) });
    });
    canvas.addEventListener("wheel", (event) => {
      if (!this.tab) return;
      event.preventDefault();
      const scale = event.deltaMode === 1 ? 40 : event.deltaMode === 2 ? this.size.h : 1;
      this.link.send({ t: "mouse", tab: this.tab, e: "wheel", ...this.point(event), dx: event.deltaX * scale, dy: event.deltaY * scale });
    }, { passive: false });
    canvas.addEventListener("contextmenu", (event) => {
      event.preventDefault();
      if (this.tab && this.hooks.menu) this.hooks.menu(this.point(event), event);
    });

    const input = this.input;
    input.addEventListener("keydown", (event) => {
      if (!this.tab) return;
      if (event.key === "F6" || ((event.ctrlKey || event.metaKey) && !event.altKey && (event.key === "l" || event.key === "L"))) {
        event.preventDefault();
        event.stopPropagation();
        if (this.hooks.leave) this.hooks.leave();
        return;
      }
      if (this.mode && event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        if (this.mode.cancel) this.mode.cancel();
        return;
      }
      const altGraph = event.getModifierState && event.getModifierState("AltGraph");
      if (event.altKey && !altGraph) return; // Alt shortcuts stay the app's (new tab, pages)
      if ((event.ctrlKey || event.metaKey) && (event.key === "k" || event.key === "K")) return; // the app's switcher
      if (event.isComposing || event.key === "Process" || event.key === "Dead" || event.key === "Unidentified") return;
      const printable = event.key.length === 1 && (altGraph || (!event.ctrlKey && !event.metaKey));
      event.stopPropagation(); // the browser page's own one-key shortcuts never fire inside a live page
      if (printable) return; // it arrives as text through the input event (works with every keyboard layout and IME)
      if ((event.ctrlKey || event.metaKey) && (event.key === "v" || event.key === "V")) return; // the paste event below
      event.preventDefault();
      if ((event.ctrlKey || event.metaKey) && (event.key === "c" || event.key === "C") && this.hooks.copy) this.hooks.copy();
      this.down.add(event.key);
      this.link.send({ t: "key", tab: this.tab, e: "down", key: event.key });
    });
    input.addEventListener("keyup", (event) => {
      if (!this.tab || !this.down.has(event.key)) return;
      event.preventDefault();
      event.stopPropagation();
      this.down.delete(event.key);
      this.link.send({ t: "key", tab: this.tab, e: "up", key: event.key });
    });
    input.addEventListener("blur", () => { // never leave a key "held" in the page
      for (const key of this.down) if (this.tab) this.link.send({ t: "key", tab: this.tab, e: "up", key });
      this.down.clear();
    });
    const flush = () => {
      const text = input.value;
      input.value = "";
      if (text && this.tab) this.link.send({ t: "text", tab: this.tab, text });
    };
    input.addEventListener("input", (event) => {
      if (!event.isComposing) flush();
    });
    input.addEventListener("compositionend", flush);
    input.addEventListener("paste", (event) => {
      event.preventDefault();
      const text = event.clipboardData ? event.clipboardData.getData("text/plain") : "";
      if (text && this.tab) this.link.send({ t: "text", tab: this.tab, text: text.slice(0, 10000) });
    });
  }

  // ------------------------------------------------------- overlays
  videoButtons(videos, onPick) {
    for (const old of Array.from(this.overlay.querySelectorAll(".nyx-live-pipbtn"))) old.remove();
    for (const video of videos || []) {
      if (!video.visible) continue;
      const button = h("button", { type: "button", class: "nyx-live-pipbtn", "aria-label": "picture in picture", title: "picture in picture (Shift+V)" }, "⧉ PiP");
      button.style.left = `${Math.max(4, Math.round(video.box.x + video.box.w - 70))}px`;
      button.style.top = `${Math.max(4, Math.round(video.box.y + 6))}px`;
      button.addEventListener("click", () => onPick(video));
      this.overlay.append(button);
    }
  }

  selectRegion() {
    return new Promise((resolve) => {
      const box = h("div", { class: "nyx-live-region", hidden: true });
      const hint = h("div", { class: "nyx-live-hint" }, "drag over the part you want · Esc cancels");
      this.overlay.append(box, hint);
      let start = null;
      const finish = (result) => {
        box.remove();
        hint.remove();
        this.setMode(null);
        resolve(result);
      };
      const draw = (a, b) => {
        box.hidden = false;
        box.style.left = `${Math.min(a.x, b.x)}px`;
        box.style.top = `${Math.min(a.y, b.y)}px`;
        box.style.width = `${Math.abs(a.x - b.x)}px`;
        box.style.height = `${Math.abs(a.y - b.y)}px`;
      };
      this.focus();
      this.setMode({
        down: (p) => {
          start = p;
          draw(p, p);
        },
        move: (p) => {
          if (start) draw(start, p);
        },
        up: (p) => {
          if (!start) return;
          const r = { x: Math.min(start.x, p.x), y: Math.min(start.y, p.y), width: Math.abs(start.x - p.x), height: Math.abs(start.y - p.y) };
          finish(r.width > 3 && r.height > 3 ? r : null);
        },
        cancel: () => finish(null),
      });
    });
  }

  destroy() {
    this.observer.disconnect();
    this.hide();
  }
}
