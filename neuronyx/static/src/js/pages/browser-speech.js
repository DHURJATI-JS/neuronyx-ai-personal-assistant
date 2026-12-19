// Read aloud for the built-in browser: the reader text (a page, a saved copy, a translation or the AI summary) is
// spoken sentence by sentence with the server voices (/api/tts: Kokoro's default voice or a character's cloned voice),
// synthesised a little ahead of playback. The sentence being read is highlighted with the CSS Custom Highlight API
// (no change to the page's DOM) and kept in view. The global player pauses while reading. Reading keeps going when
// you switch tabs; the highlight comes back when that page is on screen again. No innerHTML, no regex.
import { api, clear, h, storage, toast } from "../core.js";
import { allPages, cursorParam } from "../pager.js";
import { player } from "../player.js";

const KEY = "browser:speech";
const AHEAD = 2;
const RATES = [0.75, 1, 1.25, 1.5];
const ENDS = new Set([".", "!", "?", "…", "。", "！", "？", ";"]);
const BLOCKS = new Set(["P", "LI", "H1", "H2", "H3", "H4", "H5", "H6", "BLOCKQUOTE", "TD", "TH", "DT", "DD", "FIGCAPTION", "DIV", "ARTICLE"]);
const SKIP = new Set(["PRE", "CODE", "SCRIPT", "STYLE", "BUTTON", "NAV"]);

function blockOf(node, root) {
  for (let el = node.parentElement; el && el !== root; el = el.parentElement) {
    if (BLOCKS.has(el.tagName)) return el;
  }
  return root;
}

function skipped(node, root) {
  for (let el = node.parentElement; el && el !== root; el = el.parentElement) if (SKIP.has(el.tagName)) return true;
  return false;
}

// sentences with their DOM ranges: [{ text, range }]
export function sentencesOf(root) {
  const out = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let block = null;
  let pieces = []; // [{ node, start, end }] of the current sentence
  let text = "";
  const finish = () => {
    const clean = text.split("\n").join(" ").trim();
    if (clean && pieces.length) {
      const range = document.createRange();
      range.setStart(pieces[0].node, pieces[0].start);
      const last = pieces[pieces.length - 1];
      range.setEnd(last.node, last.end);
      if (clean.length < 14 && out.length && out[out.length - 1].block === block) { // tiny fragments ride along
        const prev = out[out.length - 1];
        prev.text = `${prev.text} ${clean}`;
        prev.range.setEnd(last.node, last.end);
      } else out.push({ text: clean, range, block });
    }
    pieces = [];
    text = "";
  };
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (!node.nodeValue || skipped(node, root)) continue;
    const owner = blockOf(node, root);
    if (owner !== block) {
      finish();
      block = owner;
    }
    const value = node.nodeValue;
    let from = 0;
    for (let i = 0; i < value.length; i += 1) {
      const ch = value[i];
      if (ENDS.has(ch) && (i + 1 >= value.length || value[i + 1] === " " || value[i + 1] === "\n" || ch === "。" || ch === "！" || ch === "？")) {
        pieces.push({ node, start: from, end: i + 1 });
        text += value.slice(from, i + 1);
        finish();
        from = i + 1;
        while (from < value.length && (value[from] === " " || value[from] === "\n")) from += 1;
        i = from - 1;
      }
    }
    if (from < value.length) {
      pieces.push({ node, start: from, end: value.length });
      text += value.slice(from);
    }
  }
  finish();
  return out.filter((s) => s.text.length > 1);
}

export class ReadAloud {
  constructor(host, { onChange } = {}) {
    this.onChange = onChange || (() => {});
    const saved = storage.get(KEY, {}) || {};
    this.rate = RATES.includes(saved.rate) ? saved.rate : 1;
    this.voice = saved.voice || "";
    this.items = [];
    this.index = 0;
    this.key = "";
    this.state = "idle"; // idle | playing | paused
    this.audio = null;
    this.cache = new Map(); // index -> Promise<url>
    this.queue = Promise.resolve(); // one speech request at a time, in reading order
    this.seq = 0;
    this.status = h("span", { class: "min-w-0 flex-1 truncate", id: "web-speech-status" }, "");
    const button = (label, aria, fn, id) => {
      const b = h("button", { type: "button", class: "nyx-btn nyx-btn-sm nyx-btn-ghost !px-2", "aria-label": aria, title: aria, id }, label);
      b.addEventListener("click", fn);
      return b;
    };
    this.playButton = button("⏸", "pause (Shift+R)", () => this.toggle(), "web-speech-play");
    this.rateSelect = h("select", { class: "nyx-input !w-auto !py-0.5 text-[11.5px]", "aria-label": "reading speed", id: "web-speech-rate" },
      RATES.map((r) => h("option", { value: String(r) }, `${r}×`)));
    this.rateSelect.value = String(this.rate);
    this.rateSelect.addEventListener("change", () => this.setRate(Number(this.rateSelect.value)));
    this.voiceSelect = h("select", { class: "nyx-input !w-auto !py-0.5 text-[11.5px]", "aria-label": "voice", id: "web-speech-voice" },
      h("option", { value: "" }, "default voice"));
    this.voiceSelect.addEventListener("change", () => {
      this.voice = this.voiceSelect.value;
      this.persist();
      for (const job of this.cache.values()) job.then((url) => URL.revokeObjectURL(url)).catch(() => {});
      this.cache.clear(); // the next sentences in the new voice
      this.restartCurrent();
    });
    this.note = h("span", { class: "text-[11px] text-warn", id: "web-speech-note", hidden: true });
    this.bar = h("div", { class: "nyx-web-speech", id: "web-speech", role: "region", "aria-label": "read aloud", hidden: true },
      button("⏮", "previous sentence (,)", () => this.step(-1), "web-speech-prev"), this.playButton,
      button("⏭", "next sentence (.)", () => this.step(1), "web-speech-next"), button("⏹", "stop reading", () => this.stop(), "web-speech-stop"),
      this.status, this.note, this.rateSelect, this.voiceSelect);
    host.append(this.bar);
    this.loadVoices();
  }

  async loadVoices() {
    try {
      const characters = await allPages((cursor) => api(`/api/characters?limit=200${cursorParam(cursor)}`), (page) => page.characters || []);
      for (const c of characters) this.voiceSelect.append(h("option", { value: String(c.id) }, `${c.name}'s voice`));
      this.voiceSelect.value = this.voice;
      if (this.voiceSelect.value !== this.voice) this.voice = "";
    } catch (err) {
      console.debug(err);
    }
  }

  persist() {
    storage.set(KEY, { rate: this.rate, voice: this.voice });
  }

  get active() {
    return this.state !== "idle";
  }

  // read the text under ``root``; key identifies the page so the highlight can come back after a re-render
  start(root, key, { label = "", note = "" } = {}) {
    this.stop({ quiet: true });
    const items = sentencesOf(root);
    if (!items.length) {
      toast("there is no text to read here", "info");
      return false;
    }
    this.items = items;
    this.key = key;
    this.index = 0;
    this.label = label;
    this.seq += 1;
    this.state = "playing";
    this.bar.hidden = false;
    this.note.textContent = note;
    this.note.hidden = !note;
    if (player.active) player.pause(); // one thing speaks at a time
    this.play();
    this.onChange(this);
    return true;
  }

  // the same page was rendered again (tab switch): map the sentences onto the new DOM, keep the position
  rebind(root, key) {
    if (!this.active || key !== this.key) return;
    const fresh = sentencesOf(root);
    if (fresh.length === this.items.length) {
      fresh.forEach((s, i) => {
        this.items[i].range = s.range;
      });
      this.highlight();
    }
  }

  synth(index) {
    if (this.cache.has(index)) return this.cache.get(index);
    const text = this.items[index].text.slice(0, 4000);
    const voice = this.voice ? Number(this.voice) : null;
    const run = () => api("/api/tts", { method: "POST", body: { text, character_id: voice }, raw: true })
      .then(async (resp) => {
        if (!resp.ok) throw new Error(resp.status === 503 ? "no server voice is running" : `speech failed (${resp.status})`);
        return URL.createObjectURL(await resp.blob());
      });
    const job = this.queue.then(run, run);
    this.queue = job.catch(() => {});
    job.catch(() => {});
    this.cache.set(index, job);
    return job;
  }

  async play() {
    const seq = this.seq;
    const index = this.index;
    if (index >= this.items.length) {
      this.stop();
      toast("finished reading", "ok", 1400);
      return;
    }
    this.highlight();
    const now = this.synth(index); // the sentence to read first, then a little ahead
    for (let i = index + 1; i <= Math.min(this.items.length - 1, index + AHEAD); i += 1) this.synth(i);
    let url;
    try {
      url = await now;
    } catch (err) {
      if (seq === this.seq) {
        toast(err.message || String(err), "warn");
        this.stop();
      }
      return;
    }
    if (seq !== this.seq || this.state === "idle") return;
    const audio = new Audio(url);
    audio.playbackRate = this.rate;
    audio.preservesPitch = true;
    this.audio = audio;
    audio.addEventListener("ended", () => {
      if (seq !== this.seq || this.audio !== audio) return;
      this.index += 1;
      this.play();
    });
    if (this.state === "playing") {
      try {
        await audio.play();
      } catch (err) {
        console.debug(err);
      }
    }
    this.paint();
  }

  highlight() {
    const item = this.items[this.index];
    if (!item || !window.CSS || !CSS.highlights || typeof Highlight === "undefined") return;
    if (!item.range.startContainer.isConnected) {
      CSS.highlights.delete("nyx-reading");
      return;
    }
    CSS.highlights.set("nyx-reading", new Highlight(item.range));
    const box = item.range.getBoundingClientRect();
    if (box.height && (box.top < 80 || box.bottom > window.innerHeight - 90)) {
      const target = item.range.startContainer.parentElement;
      if (target) target.scrollIntoView({ block: "center", behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    }
  }

  paint() {
    const item = this.items[this.index];
    this.status.textContent = item ? `${this.index + 1} / ${this.items.length} · ${item.text}` : "";
    this.playButton.textContent = this.state === "playing" ? "⏸" : "▶";
    this.playButton.setAttribute("aria-label", this.state === "playing" ? "pause (Shift+R)" : "resume (Shift+R)");
    this.bar.dataset.state = this.state;
    this.bar.dataset.index = String(this.index);
    this.onChange(this);
  }

  toggle() {
    if (this.state === "playing") {
      this.state = "paused";
      if (this.audio) this.audio.pause();
    } else if (this.state === "paused") {
      this.state = "playing";
      if (player.active) player.pause();
      if (this.audio) this.audio.play().catch(() => {});
      else this.play();
    }
    this.paint();
  }

  step(delta) {
    if (!this.active) return;
    this.index = Math.max(0, Math.min(this.items.length - 1, this.index + delta));
    this.restartCurrent();
  }

  restartCurrent() {
    if (!this.active) return;
    if (this.audio) this.audio.pause();
    this.audio = null;
    this.seq += 1;
    for (const [i, job] of this.cache) {
      if (i < this.index || i > this.index + AHEAD) {
        job.then((url) => URL.revokeObjectURL(url)).catch(() => {});
        this.cache.delete(i);
      }
    }
    if (this.state === "playing") this.play();
    else {
      this.highlight();
      this.paint();
    }
  }

  setRate(rate) {
    this.rate = RATES.includes(rate) ? rate : 1;
    this.rateSelect.value = String(this.rate);
    if (this.audio) this.audio.playbackRate = this.rate;
    this.persist();
  }

  stop({ quiet = false } = {}) {
    this.seq += 1;
    if (this.audio) this.audio.pause();
    this.audio = null;
    for (const job of this.cache.values()) job.then((url) => URL.revokeObjectURL(url)).catch(() => {});
    this.cache.clear();
    this.items = [];
    this.state = "idle";
    this.key = "";
    if (window.CSS && CSS.highlights) CSS.highlights.delete("nyx-reading");
    this.bar.hidden = true;
    clear(this.status);
    if (!quiet) this.onChange(this);
  }
}
