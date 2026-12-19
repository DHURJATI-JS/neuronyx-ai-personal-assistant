// Global media player (music + video). Lives outside #app-main so playback survives navigation.
// Item contract: {id, kind: "audio"|"video", title, artist, category, moods, stream_url, duration_s}
import { api, clear, fmtDuration, h, icon, storage, toast } from "./core.js";
import { contextMenu } from "./contextmenu.js";

class Player {
  constructor() {
    this.queue = [];
    this.index = -1;
    this.root = null;
    this.media = null;
    this.expanded = false;
    this.saveTimer = null;
    this.listeners = new Set();
  }

  mount(root) {
    if (!root || this.root) return;
    this.root = root;
    this.media = h("video", { playsinline: true, preload: "metadata", class: "hidden max-h-[60vh] w-full bg-black" });
    this.media.addEventListener("timeupdate", () => this.renderTime());
    this.media.addEventListener("play", () => this.renderState());
    this.media.addEventListener("pause", () => this.renderState());
    this.media.addEventListener("ended", () => this.next(true));
    this.media.addEventListener("loadedmetadata", () => this.renderTime());
    this.media.addEventListener("error", () => {
      if (this.current) toast(`cannot play "${this.current.title}"`, "error");
    });
    this.seek = h("input", { type: "range", class: "nyx-range", min: "0", max: "1000", value: "0", "aria-label": "Seek" });
    this.seek.addEventListener("input", () => {
      if (Number.isFinite(this.media.duration)) this.media.currentTime = (Number(this.seek.value) / 1000) * this.media.duration;
    });
    this.volume = h("input", { type: "range", class: "nyx-range !w-20", min: "0", max: "100", value: String(storage.get("volume", 80)), "aria-label": "Volume" });
    this.volume.addEventListener("input", () => {
      this.media.volume = Number(this.volume.value) / 100;
      storage.set("volume", Number(this.volume.value));
    });
    this.media.volume = Number(this.volume.value) / 100;
    this.title = h("div", { class: "truncate font-bold text-fg" }, "-");
    this.sub = h("div", { class: "truncate text-[11px] text-dim" }, "");
    this.time = h("span", { class: "tabular-nums text-[11px] text-dim" }, "0:00 / 0:00");
    this.playBtn = this.button("play", "Play/pause", () => this.toggle());
    this.box = h("section", { class: "nyx-window nyx-player", hidden: true, "aria-label": "Media player" },
      h("div", { class: "nyx-titlebar" }, icon("musical-notes", { size: 13, color: "3fb2ef" }), h("span", { class: "nyx-path" }, "~/media/now-playing"),
        h("span", { class: "ml-auto flex gap-1" },
          this.button("full-screen", "Expand video", () => this.toggleExpand(), "nyx-btn-sm"),
          this.button("cancel", "Close player", () => this.close(), "nyx-btn-sm"))),
      this.media,
      h("div", { class: "flex items-center gap-2 px-3 py-2" },
        this.button("previous", "Previous", () => this.prev()), this.playBtn, this.button("next", "Next", () => this.next()),
        h("div", { class: "min-w-0 flex-1" }, this.title, this.sub),
        this.time, icon("high-volume", { size: 14, color: "8b98a8" }), this.volume),
      h("div", { class: "px-3 pb-2" }, this.seek));
    root.append(this.box);
    if ("mediaSession" in navigator) {
      navigator.mediaSession.setActionHandler("play", () => this.media.play());
      navigator.mediaSession.setActionHandler("pause", () => this.media.pause());
      navigator.mediaSession.setActionHandler("previoustrack", () => this.prev());
      navigator.mediaSession.setActionHandler("nexttrack", () => this.next());
    }
    window.addEventListener("pagehide", () => this.save());
    contextMenu(this.box, null, () => this.menuItems(), { title: () => (this.current ? this.current.title : "player") });
    this.restore();
  }

  menuItems() {
    const playing = this.current && !this.media.paused;
    return [
      { label: playing ? "pause" : "play", icon: playing ? "pause" : "play", action: () => this.toggle(), disabled: !this.current },
      { label: "next", icon: "next", action: () => this.next(), disabled: this.index >= this.queue.length - 1 },
      { label: "previous / restart", icon: "previous", action: () => this.prev(), disabled: !this.current },
      "-",
      { label: "back 10 s", icon: "rotate-left", action: () => this.seekBy(-10), disabled: !this.current },
      { label: "forward 10 s", icon: "redo", action: () => this.seekBy(10), disabled: !this.current },
      { label: this.media.muted ? "unmute" : "mute", icon: this.media.muted ? "high-volume" : "mute", action: () => this.toggleMute() },
      this.current && this.current.kind === "video" ? { label: this.expanded ? "shrink video" : "expand video", icon: "full-screen", action: () => this.toggleExpand() } : null,
      "-",
      { header: `queue · ${this.queue.length} item(s)` },
      { label: "open media library", icon: "musical-notes", href: `/media?tab=${this.current ? this.current.kind : "audio"}` },
      { label: "close player", icon: "cancel", action: () => this.close(), danger: true },
    ];
  }

  get active() {
    return !!(this.root && this.current && !this.box.hidden);
  }

  seekBy(seconds) {
    if (!this.current || !Number.isFinite(this.media.duration)) return;
    this.media.currentTime = Math.max(0, Math.min(this.media.duration - 0.25, this.media.currentTime + seconds));
  }

  toggleMute() {
    this.media.muted = !this.media.muted;
    toast(this.media.muted ? "muted" : "sound on", "info", 1000);
  }

  // insert right after the current item ("play next") or at the end ("add to queue")
  enqueue(item, { next = false } = {}) {
    if (!this.root || !item) return;
    if (!this.current) {
      this.play(item);
      return;
    }
    const existing = this.queue.findIndex((q) => q.id === item.id && q.kind === item.kind);
    if (existing === this.index) {
      toast("that is playing right now", "info", 1500);
      return;
    }
    if (existing >= 0) {
      this.queue.splice(existing, 1);
      if (existing < this.index) this.index -= 1;
    }
    if (next) this.queue.splice(this.index + 1, 0, item);
    else this.queue.push(item);
    this.save();
    this.notify();
    toast(next ? `"${item.title}" plays next` : `"${item.title}" added to the queue`, "ok", 1800);
  }

  button(name, label, fn, extra = "") {
    const btn = h("button", { class: `nyx-btn nyx-btn-ghost nyx-btn-icon ${extra}`, type: "button", "aria-label": label, title: label, onclick: fn },
      icon(name, { size: 16 }));
    return btn;
  }

  get current() {
    return this.queue[this.index] || null;
  }

  onChange(fn) {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  notify() {
    for (const fn of this.listeners) fn(this.current, !this.media.paused);
  }

  play(item, { queue = null, autoplay = true, startAt = 0 } = {}) {
    if (!this.root || !item) return;
    if (queue && queue.length) {
      this.queue = queue;
      this.index = Math.max(0, queue.findIndex((q) => q.id === item.id && q.kind === item.kind));
    } else {
      const existing = this.queue.findIndex((q) => q.id === item.id && q.kind === item.kind);
      if (existing >= 0) this.index = existing;
      else {
        this.queue.splice(this.index + 1, 0, item);
        this.index += 1;
      }
    }
    this.load(this.current, autoplay, startAt);
  }

  load(item, autoplay = true, startAt = 0) {
    this.box.hidden = false;
    document.body.classList.add("nyx-has-player"); // pages reserve room so the bar never hides their controls
    this.media.src = item.stream_url;
    this.media.classList.toggle("hidden", item.kind !== "video");
    this.box.classList.toggle("!w-[min(1100px,calc(100vw-16px))]", item.kind === "video" && this.expanded);
    this.title.textContent = item.title || "untitled";
    this.sub.textContent = [item.artist, item.category, (item.moods || []).join(", ")].filter(Boolean).join(" · ");
    if (startAt) this.media.currentTime = startAt;
    if (autoplay) {
      this.media.play().catch(() => toast("press play to start (browser autoplay rules)", "warn"));
      api(`/api/media/${item.id}/played`, { method: "POST" }).catch(() => null);
    }
    if ("mediaSession" in navigator && window.MediaMetadata) {
      navigator.mediaSession.metadata = new MediaMetadata({ title: item.title, artist: item.artist || "", album: item.category || "NEURONYX" });
    }
    this.renderState();
    this.notify();
    this.save();
  }

  toggle() {
    if (!this.current) return;
    if (this.media.paused) this.media.play();
    else this.media.pause();
  }

  pause() {
    if (this.media) this.media.pause();
  }

  next(auto = false) {
    if (this.index < this.queue.length - 1) {
      this.index += 1;
      this.load(this.current, true);
    } else if (!auto) toast("end of queue");
    else this.renderState();
  }

  prev() {
    if (this.media.currentTime > 4 || this.index <= 0) {
      this.media.currentTime = 0;
      return;
    }
    this.index -= 1;
    this.load(this.current, true);
  }

  toggleExpand() {
    this.expanded = !this.expanded;
    this.box.classList.toggle("!w-[min(1100px,calc(100vw-16px))]", this.expanded);
    this.media.classList.toggle("max-h-[60vh]", !this.expanded);
    this.media.classList.toggle("max-h-[78vh]", this.expanded);
  }

  close() {
    this.media.pause();
    this.media.removeAttribute("src");
    this.media.load();
    this.box.hidden = true;
    document.body.classList.remove("nyx-has-player");
    this.queue = [];
    this.index = -1;
    storage.remove("player");
    this.notify();
  }

  renderState() {
    if (!this.playBtn) return;
    clear(this.playBtn).append(icon(this.media.paused ? "play" : "pause", { size: 16 }));
    this.notify();
  }

  renderTime() {
    const duration = this.media.duration;
    this.time.textContent = `${fmtDuration(this.media.currentTime)} / ${fmtDuration(duration)}`;
    if (Number.isFinite(duration) && duration > 0) this.seek.value = String(Math.round((this.media.currentTime / duration) * 1000));
    clearTimeout(this.saveTimer);
    this.saveTimer = setTimeout(() => this.save(), 4000);
  }

  save() {
    if (!this.current) return;
    const from = Math.max(0, this.index - 20); // a window around the current track: queues grow past 100 as pages load
    storage.set("player", { queue: this.queue.slice(from, from + 100), index: this.index - from, time: this.media ? this.media.currentTime : 0 });
  }

  restore() {
    const saved = storage.get("player");
    if (!saved || !saved.queue || !saved.queue.length) return;
    this.queue = saved.queue;
    this.index = Math.min(saved.index || 0, this.queue.length - 1);
    this.load(this.current, false, saved.time || 0);
  }

  // Inline card for chat messages / popups that hands playback to the global player.
  card(item, { reason = "" } = {}) {
    const isVideo = item.kind === "video";
    return h("div", { class: "nyx-card flex items-center gap-3" },
      h("div", { class: "grid h-11 w-11 shrink-0 place-items-center border border-line2 bg-void" }, icon(isVideo ? "film-reel" : "musical-notes", { size: 22, color: "3fb2ef" })),
      h("div", { class: "min-w-0 flex-1" },
        h("div", { class: "truncate font-bold" }, item.title),
        h("div", { class: "truncate text-[11.5px] text-dim" }, [item.artist, item.category, (item.moods || []).join(", ")].filter(Boolean).join(" · ")),
        reason ? h("div", { class: "text-[11px] text-mute" }, reason) : null),
      h("button", { class: "nyx-btn nyx-btn-primary nyx-btn-sm", type: "button", onclick: () => this.play(item) }, icon("play", { size: 13, color: "06080c" }), isVideo ? "watch" : "play"));
  }
}

export const player = new Player();
