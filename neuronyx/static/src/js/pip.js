// Picture in picture for the built-in browser's videos, owned by the app SHELL so it stays visible on every page
// (chat, office, ...) and survives PJAX navigation, like the global player. It keeps its own subscription to the
// browser tab (the server keeps a tab alive while a PiP watches it).
//   Tier 1 - a direct video file (http(s) .mp4 / .webm / ...): played here in a native <video> through the same-origin
//            media proxy (/api/browser/media: Range for seeking, the same address rules as every page). Sound plays
//            on this device; the page's own copy is paused.
//   Tier 2 - anything else (MediaSource / blob: streams, canvas, DRM): the tab's screencast cropped to the video's
//            box; play / pause / mute / seek are forwarded to the real element. Its sound plays on the computer that
//            runs NEURONYX (NYX_BROWSER_AUDIO=local), not on this device.
// Draggable, snaps to corners, three sizes, remembers where it was, keyboard accessible, collapses to a pill on small
// screens. "Pop out" uses Document Picture-in-Picture (or the video's own PiP) for an always-on-top window.
// No innerHTML, no regex.
import { h, storage, toast } from "./core.js";
import { LiveLink } from "./pages/browser-live.js";

const KEY = "pip";
const SIZES = { s: [280, 158], m: [400, 225], l: [560, 315] };
const CORNERS = ["br", "bl", "tr", "tl"];

class Pip {
  constructor() {
    this.root = null;
    this.state = null; // { tab, index, title, site, url, tier, box }
    this.link = null;
    this.prefs = { corner: "br", size: "m", ...(storage.get(KEY, {}) || {}) };
  }

  mount(root) {
    this.root = root;
  }

  get open() {
    return !!this.state;
  }

  show(info) {
    if (!this.root) return;
    if (this.state) {
      toast("picture in picture moved to the new video", "info", 1800);
      this.close({ quiet: true });
    }
    const direct = typeof info.video.src === "string" && (info.video.src.startsWith("https://") || info.video.src.startsWith("http://"));
    this.state = { ...info, tier: direct ? 1 : 2, box: info.video.box };
    this.build();
    this.connect();
  }

  // ---------------------------------------------------------------- UI
  build() {
    const s = this.state;
    const title = h("div", { class: "nyx-pip-title" }, h("strong", { class: "truncate" }, s.title || "video"), h("span", { class: "nyx-pip-site" }, s.site || ""));
    const btn = (label, aria, fn, id) => {
      const b = h("button", { type: "button", class: "nyx-pip-btn", "aria-label": aria, title: aria, id }, label);
      b.addEventListener("click", fn);
      return b;
    };
    this.play = btn("⏸", "play / pause (Space)", () => this.command("toggle"), "nyx-pip-play");
    this.mute = btn("🔊", "mute / unmute (M)", () => this.command("mute"), "nyx-pip-mute");
    this.seek = h("input", { type: "range", class: "nyx-pip-seek", min: "0", max: "1000", value: "0", "aria-label": "position", id: "nyx-pip-seek" });
    this.seek.addEventListener("change", () => this.command("seek", Number(this.seek.value) / 1000));
    const size = btn("⤢", "size: small / medium / large", () => this.resize(), "nyx-pip-size");
    const back = btn("↩", "back to the tab", () => this.back(), "nyx-pip-back");
    const pop = btn("⧉", "pop out of the app (always on top)", () => this.popOut(), "nyx-pip-pop");
    const close = btn("×", "close picture in picture (the tab stays)", () => this.close(), "nyx-pip-close");
    if (s.tier === 1) {
      this.media = h("video", { class: "nyx-pip-media", id: "nyx-pip-video", playsinline: true, preload: "auto" });
      this.media.src = `/api/browser/media?url=${encodeURIComponent(s.video.src)}`;
      this.media.addEventListener("loadedmetadata", () => {
        if (s.video.time) this.media.currentTime = s.video.time; // pick up where the page was
        this.media.play().catch(() => {});
      });
      for (const name of ["play", "pause", "volumechange", "timeupdate"]) this.media.addEventListener(name, () => this.paint());
    } else {
      this.media = h("canvas", { class: "nyx-pip-media", id: "nyx-pip-canvas", width: "640", height: "360", role: "img", "aria-label": `video: ${s.title || ""}` });
      this.paintCtx = this.media.getContext("2d");
    }
    const tierNote = h("div", { class: "nyx-pip-note" }, s.tier === 1 ? "playing here, sound on this device" : "streamed from the tab · its sound plays on the computer running NEURONYX");
    this.box = h("section", { class: `nyx-pip is-${this.prefs.corner} size-${this.prefs.size}`, id: "nyx-pip", role: "dialog", "aria-label": "picture in picture", tabindex: "-1" },
      h("div", { class: "nyx-pip-head" }, title, close), this.media,
      h("div", { class: "nyx-pip-bar" }, this.play, this.mute, this.seek, size, pop, back), tierNote);
    this.box.dataset.tier = String(s.tier);
    this.root.replaceChildren(this.box);
    this.drag();
    this.box.addEventListener("keydown", (event) => {
      if (event.target === this.seek) return;
      if (event.key === " " || event.key === "k") this.command("toggle");
      else if (event.key === "m") this.command("mute");
      else if (event.key === "Escape") this.close();
      else return;
      event.preventDefault();
      event.stopPropagation();
    });
    this.paint();
  }

  drag() {
    const head = this.box.querySelector(".nyx-pip-head");
    let start = null;
    head.addEventListener("pointerdown", (event) => {
      if (event.target.closest("button")) return;
      const rect = this.box.getBoundingClientRect();
      start = { x: event.clientX, y: event.clientY, left: rect.left, top: rect.top };
      head.setPointerCapture(event.pointerId);
      this.box.classList.add("is-dragging");
    });
    head.addEventListener("pointermove", (event) => {
      if (!start) return;
      this.box.style.left = `${start.left + event.clientX - start.x}px`;
      this.box.style.top = `${start.top + event.clientY - start.y}px`;
      this.box.style.right = "auto";
      this.box.style.bottom = "auto";
    });
    head.addEventListener("pointerup", (event) => {
      if (!start) return;
      start = null;
      this.box.classList.remove("is-dragging");
      const x = event.clientX < window.innerWidth / 2 ? "l" : "r";
      const y = event.clientY < window.innerHeight / 2 ? "t" : "b";
      this.snap(`${y}${x}`);
    });
  }

  snap(corner) {
    this.prefs.corner = CORNERS.includes(corner) ? corner : "br";
    storage.set(KEY, this.prefs);
    for (const c of CORNERS) this.box.classList.toggle(`is-${c}`, c === this.prefs.corner);
    for (const side of ["left", "top", "right", "bottom"]) this.box.style.removeProperty(side);
  }

  resize() {
    const order = ["s", "m", "l"];
    this.prefs.size = order[(order.indexOf(this.prefs.size) + 1) % order.length];
    storage.set(KEY, this.prefs);
    for (const k of order) this.box.classList.toggle(`size-${k}`, k === this.prefs.size);
  }

  paint() {
    const s = this.state;
    if (!s || !this.play) return;
    const paused = s.tier === 1 ? this.media.paused : !!s.video.paused;
    const muted = s.tier === 1 ? this.media.muted : !!s.video.muted;
    this.play.textContent = paused ? "▶" : "⏸";
    this.mute.textContent = muted ? "🔇" : "🔊";
    const duration = s.tier === 1 ? this.media.duration : s.video.duration;
    const time = s.tier === 1 ? this.media.currentTime : s.video.time;
    this.seek.disabled = !(duration > 0 && Number.isFinite(duration));
    if (!this.seek.disabled && document.activeElement !== this.seek) this.seek.value = String(Math.round((time / duration) * 1000));
    this.box.dataset.paused = String(paused);
  }

  // ------------------------------------------------------------ socket
  connect() {
    const s = this.state;
    this.link = new LiveLink({
      dark: () => document.documentElement.dataset.theme !== "light",
      open: () => {
        this.link.send({ t: "attach", tab: s.tab, role: "pip" });
        if (s.tier === 2) this.link.send({ t: "track", tab: s.tab, index: s.index });
        else this.link.send({ t: "video", tab: s.tab, index: s.index, cmd: "pause" }); // one copy plays: this one
      },
      frame: (tab, bytes) => {
        if (s.tier === 2 && tab === s.tab) this.frame(bytes);
      },
      message: (m) => {
        if (m.tab !== s.tab) return;
        if (m.t === "videobox" && m.index === s.index) {
          s.box = m.box;
          Object.assign(s.video, { paused: m.paused, muted: m.muted, time: m.time, duration: m.duration });
          this.paint();
        } else if (m.t === "closed" || m.t === "gone") {
          toast("the tab of the picture-in-picture video was closed", "info");
          this.close({ quiet: true });
        } else if (m.t === "state") {
          s.title = m.title || s.title;
          if (m.w && m.h) s.viewport = { w: m.w, h: m.h };
        }
      },
    });
  }

  async frame(bytes) {
    if (this.drawing) {
      this.next = bytes;
      return;
    }
    this.drawing = true;
    try {
      const bitmap = await createImageBitmap(new Blob([bytes], { type: "image/jpeg" }));
      const box = this.state && this.state.box;
      if (box && box.w > 4 && box.h > 4 && this.paintCtx) { // crop the screencast to the video's box
        const view = this.state.viewport || { w: bitmap.width, h: bitmap.height };
        const sx = bitmap.width / (view.w || bitmap.width);
        this.paintCtx.drawImage(bitmap, box.x * sx, box.y * sx, box.w * sx, box.h * sx, 0, 0, this.media.width, this.media.height);
      }
      bitmap.close();
      this.box.dataset.frames = String(Number(this.box.dataset.frames || 0) + 1);
    } catch {
      /* skip */
    }
    this.drawing = false;
    if (this.next) {
      const queued = this.next;
      this.next = null;
      this.frame(queued);
    }
  }

  command(cmd, value) {
    const s = this.state;
    if (!s) return;
    if (s.tier === 1) {
      const v = this.media;
      if (cmd === "toggle") (v.paused ? v.play() : Promise.resolve(v.pause())).catch(() => {});
      else if (cmd === "mute") v.muted = !v.muted;
      else if (cmd === "seek" && Number.isFinite(v.duration)) v.currentTime = value * v.duration;
      this.paint();
      return;
    }
    if (cmd === "toggle") this.link.send({ t: "video", tab: s.tab, index: s.index, cmd: s.video.paused ? "play" : "pause" });
    else if (cmd === "mute") this.link.send({ t: "video", tab: s.tab, index: s.index, cmd: "mute", value: !s.video.muted });
    else if (cmd === "seek" && s.video.duration) this.link.send({ t: "video", tab: s.tab, index: s.index, cmd: "seek", value: value * s.video.duration });
  }

  back() {
    const s = this.state;
    if (!s) return;
    const event = new CustomEvent("nyx:pip-back", { detail: { tab: s.tab }, cancelable: true });
    if (!document.dispatchEvent(event)) return; // the browser page is open: it switched to that tab
    const go = (tries) => { // open the browser page on that tab (the shell ignores a click while a page is still starting)
      if (location.pathname === "/browser") return;
      const link = h("a", { href: `/browser?engine=${encodeURIComponent(s.tab)}`, class: "hidden" });
      document.body.append(link);
      link.click();
      link.remove();
      if (tries > 0) setTimeout(() => go(tries - 1), 500);
    };
    go(10);
  }

  async popOut() {
    const s = this.state;
    if (!s) return;
    try {
      if (window.documentPictureInPicture) {
        const win = await window.documentPictureInPicture.requestWindow({ width: SIZES[this.prefs.size][0], height: SIZES[this.prefs.size][1] + 70 });
        for (const sheet of document.querySelectorAll("link[rel=stylesheet]")) win.document.head.append(sheet.cloneNode(true));
        win.document.documentElement.dataset.theme = document.documentElement.dataset.theme || "dark";
        win.document.body.append(this.box);
        this.box.classList.add("is-popped");
        win.addEventListener("pagehide", () => {
          this.box.classList.remove("is-popped");
          if (this.root && this.state) this.root.replaceChildren(this.box);
        });
        return;
      }
      if (s.tier === 1 && this.media.requestPictureInPicture) {
        await this.media.requestPictureInPicture();
        return;
      }
      if (s.tier === 2 && this.media.captureStream) {
        const video = h("video", { muted: true, playsinline: true, class: "hidden" });
        video.srcObject = this.media.captureStream(15);
        document.body.append(video);
        await video.play();
        await video.requestPictureInPicture();
        video.addEventListener("leavepictureinpicture", () => video.remove());
        return;
      }
      toast("this browser cannot pop windows out", "info");
    } catch (err) {
      toast(`could not pop out: ${err.message || err}`, "warn");
    }
  }

  close({ quiet = false } = {}) {
    if (!this.state) return;
    const s = this.state;
    if (this.link) this.link.send({ t: "detach", tab: s.tab });
    if (s.tier === 1 && this.media) this.media.pause();
    this.state = null;
    this.media = null;
    this.paintCtx = null;
    const link = this.link;
    this.link = null;
    if (link) setTimeout(() => link.close(), 80);
    if (this.root) this.root.replaceChildren();
    if (!quiet) toast("picture in picture closed (the tab stays open)", "info", 1400);
  }
}

export const pip = new Pip();
