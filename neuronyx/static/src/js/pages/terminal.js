// nyxsh - Arch-style terminal for NEURONYX ("command line talking").
// Commands run server-side (/api/terminal/exec) and come back as structured blocks rendered with textContent / md.js.
import { JobStream, api, clear, copyText, csrfToken, errorToast, h, icon, storage, toast, tzOffsetMinutes } from "../core.js";
import { renderInto } from "../md.js";
import { watchAction } from "../actions-ui.js";
import { speak, stopSpeaking } from "../speech.js";
import { contextMenu } from "../contextmenu.js";
import { register } from "../shortcuts.js";

const TONES = { ok: "text-ok", warn: "text-warn", bad: "text-bad", arch: "text-arch2", dim: "text-mute", violet: "text-violet", cyan: "text-cyan" };
const HISTORY_MAX = 300;
const MAX_NODES = 1600;
const BANNER = [
  " _   _  _____  _   _  ____    ___   _   _ __   ____  __",
  "| \\ | || ____|| | | ||  _ \\  / _ \\ | \\ | |\\ \\ / /\\ \\/ /",
  "|  \\| ||  _|  | | | || |_) || | | ||  \\| | \\ V /  \\  /",
  "| |\\  || |___ | |_| ||  _ < | |_| || |\\  |  | |   /  \\",
  "|_| \\_||_____| \\___/ |_| \\_\\ \\___/ |_| \\_|  |_|  /_/\\_\\",
];

function bars(pct) {
  const cells = Math.round(Math.max(0, Math.min(100, pct)) / 5);
  return "[" + "\u2588".repeat(cells) + "\u2591".repeat(20 - cells) + "]";
}

function commonPrefix(items) {
  if (!items.length) return "";
  let prefix = items[0];
  for (const item of items) {
    while (prefix && !item.toLowerCase().startsWith(prefix.toLowerCase())) prefix = prefix.slice(0, -1);
  }
  return prefix;
}

// Markdown -> plain text for the voice (no regex: line + character scanning).
export function plainForSpeech(md) {
  const lines = String(md || "").split("\n");
  const out = [];
  let inCode = false;
  for (const raw of lines) {
    const line = raw.trim();
    if (line.startsWith("```")) {
      if (!inCode) out.push("I've put a code block on screen.");
      inCode = !inCode;
      continue;
    }
    if (inCode || !line) continue;
    let text = line;
    while (text.startsWith("#") || text.startsWith(">")) text = text.slice(1).trim();
    if (text.startsWith("- ") || text.startsWith("* ") || text.startsWith("+ ")) text = text.slice(2);
    let clean = "";
    let i = 0;
    while (i < text.length) {
      const ch = text[i];
      if (ch === "[") {
        const close = text.indexOf("]", i);
        if (close > i && text[close + 1] === "(") {
          const end = text.indexOf(")", close);
          if (end > close) {
            clean += text.slice(i + 1, close);
            i = end + 1;
            continue;
          }
        }
      }
      if (!"*_`~|".includes(ch)) clean += ch;
      i += 1;
    }
    out.push(clean);
  }
  return out.join(" ").split("  ").join(" ").trim();
}

function encodeWav(samples, rate) {
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);
  const tag = (offset, text) => {
    for (let i = 0; i < text.length; i += 1) view.setUint8(offset + i, text.charCodeAt(i));
  };
  tag(0, "RIFF");
  view.setUint32(4, 36 + samples.length * 2, true);
  tag(8, "WAVE");
  tag(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, rate, true);
  view.setUint32(28, rate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  tag(36, "data");
  view.setUint32(40, samples.length * 2, true);
  let offset = 44;
  for (let i = 0; i < samples.length; i += 1) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    offset += 2;
  }
  return new Blob([view], { type: "audio/wav" });
}

async function toWav16k(blob) {
  const Ctx = window.AudioContext || window.webkitAudioContext;
  const ctx = new Ctx();
  const decoded = await ctx.decodeAudioData(await blob.arrayBuffer());
  ctx.close();
  const frames = Math.max(1, Math.ceil(decoded.duration * 16000));
  const offline = new OfflineAudioContext(1, frames, 16000);
  const source = offline.createBufferSource();
  source.buffer = decoded;
  source.connect(offline.destination);
  source.start();
  const rendered = await offline.startRendering();
  return encodeWav(rendered.getChannelData(0), 16000);
}

async function transcribe(wav) {
  // contract (docs/ARCHITECTURE.md): raw 16 kHz mono WAV body -> {"text", "engine"}
  const resp = await fetch("/api/stt", {
    method: "POST",
    credentials: "same-origin",
    headers: { "X-CSRF-Token": csrfToken(), "Content-Type": "audio/wav" },
    body: wav,
  });
  if (!resp.ok) throw new Error(`speech-to-text returned ${resp.status}`);
  const data = await resp.json();
  return String(data.text || "").trim();
}

export async function init(main, data) {
  const screen = main.querySelector("#term-screen");
  const output = main.querySelector("#term-output");
  const input = main.querySelector("#term-input");
  const promptEl = main.querySelector("#term-prompt");
  const cursor = main.querySelector("#term-cursor");
  const titleEl = main.querySelector("#term-title");
  const voiceBtn = main.querySelector("#term-voice");
  const micBtn = main.querySelector("#term-mic");
  const user = data.user || "nyx";
  const state = {
    history: storage.get("term:history", []),
    index: -1,
    draft: "",
    cwd: storage.get("term:cwd", ""),
    conversation: storage.get("term:conversation", null),
    voice: storage.get("term:voice", false),
    streams: new Set(),
    activeChat: null,
    recognizer: null,
    recorder: null,
    disposed: false,
  };

  // ------------------------------------------------------------ rendering
  function scrollBottom() {
    screen.scrollTop = screen.scrollHeight;
  }

  function print(node) {
    output.append(node);
    while (output.childElementCount > MAX_NODES) output.firstElementChild.remove();
    scrollBottom();
    return node;
  }

  function line(text, tone = "") {
    return print(h("div", { class: TONES[tone] || "" }, text));
  }

  function promptNodes(cwd) {
    const path = cwd ? "~/" + cwd : "~";
    return [
      h("span", { class: "text-mute" }, "["),
      h("span", { class: "text-ok" }, user),
      h("span", { class: "text-mute" }, "@"),
      h("span", { class: "text-arch2" }, "neuronyx"),
      " ",
      h("span", { class: "text-violet" }, path),
      h("span", { class: "text-mute" }, "]"),
      h("span", { class: "text-fg" }, "$ "),
    ];
  }

  function renderPrompt() {
    clear(promptEl).append(...promptNodes(state.cwd));
    titleEl.textContent = `${user}@neuronyx: ${state.cwd ? "~/" + state.cwd : "~"}`;
  }

  function syncCursor() {
    input.style.width = `${input.value.length + 0.25}ch`;
    const atEnd = input.selectionStart === input.value.length && input.selectionEnd === input.value.length;
    const focused = document.activeElement === input;
    input.classList.toggle("is-editing", !atEnd);
    cursor.hidden = !atEnd || !focused;
  }

  function renderTable(block) {
    return h("table", { class: "nyx-term-table" },
      h("thead", {}, h("tr", {}, block.columns.map((c) => h("th", {}, c)))),
      h("tbody", {}, block.rows.map((row) => h("tr", {}, row.map((cell) => h("td", {}, cell))))));
  }

  function renderKv(block) {
    const list = h("div", { class: "min-w-0" });
    if (block.title) {
      list.append(h("div", { class: "font-bold text-arch2" }, block.title), h("div", { class: "text-mute" }, "-".repeat(block.title.length)));
    }
    for (const [k, v] of block.items) list.append(h("div", {}, h("span", { class: "font-bold text-arch2" }, `${k}: `), h("span", {}, v)));
    list.append(h("div", { class: "mt-1 flex gap-0" }, ["bg-void", "bg-bad", "bg-ok", "bg-warn", "bg-arch", "bg-violet", "bg-cyan", "bg-fg"].map((c) => h("span", { class: `inline-block h-3 w-6 ${c}` }))));
    return h("div", { class: "nyx-term-kv" }, block.logo && block.logo.length ? h("pre", { class: "nyx-glow m-0 text-arch2" }, block.logo.join("\n")) : null, list);
  }

  function renderBlock(block) {
    switch (block.type) {
      case "text": {
        const text = block.template ? String(block.text).split("{origin}").join(location.origin) : block.text;
        return h("div", { class: TONES[block.tone] || "" }, text);
      }
      case "error":
        return h("div", { class: "text-bad" }, block.text);
      case "table":
        return renderTable(block);
      case "link": {
        const href = String(block.href || "");
        if (!href.startsWith("/") || href.startsWith("//")) return h("div", {}, block.text);
        return h("div", {}, h("a", { href }, block.text));
      }
      case "markdown": {
        const box = h("div", { class: "nyx-md nyx-term-answer" });
        renderInto(box, block.text);
        return box;
      }
      case "code": {
        const box = h("div", { class: "nyx-md whitespace-normal" });
        renderInto(box, "```" + (block.lang || "text") + "\n" + block.text + "\n```");
        return box;
      }
      case "kv":
        return renderKv(block);
      case "secret":
        return h("div", { class: "nyx-term-secret" },
          icon("key", { size: 14, color: "e3b341" }), h("code", {}, block.text),
          h("button", { class: "nyx-btn nyx-btn-sm", type: "button", onclick: () => copyText(block.text).then(() => toast("API key copied", "ok", 1500)) }, "copy"),
          h("span", { class: "text-[11.5px]" }, block.note));
      default:
        return h("div", { class: "text-mute" }, JSON.stringify(block));
    }
  }

  // ------------------------------------------------------------ streaming
  function streamChat(job) {
    const meta = h("div", { class: "text-[11.5px] text-mute" }, "\u00bb thinking\u2026");
    const body = h("div", { class: "nyx-md nyx-cursor" });
    print(h("div", { class: "nyx-term-answer" }, meta, body));
    let text = "";
    let pending = false;
    const paint = () => {
      if (pending) return;
      pending = true;
      requestAnimationFrame(() => {
        pending = false;
        const stick = screen.scrollHeight - screen.scrollTop - screen.clientHeight < 120;
        renderInto(body, text);
        if (stick) scrollBottom();
      });
    };
    const stream = new JobStream(job.id, {
      provider: (d) => {
        clear(meta).append(`\u00bb ${d.provider} \u00b7 ${d.route}${d.model ? " \u00b7 " + d.model : ""}`);
      },
      fallback: (d) => meta.append(h("span", { class: "text-warn" }, `  \u2717 ${d.from} unavailable, falling back`)),
      reset: () => {
        text = "";
        paint();
      },
      delta: (d) => {
        text += d.text;
        paint();
      },
      interrupted: () => meta.append(h("span", { class: "text-warn" }, "  (connection dropped)")),
      error: (d) => line(`error: ${(d && d.error) || "generation failed"}`, "bad"),
      end: (d) => {
        body.classList.remove("nyx-cursor");
        state.streams.delete(stream);
        if (state.activeChat && state.activeChat.stream === stream) state.activeChat = null;
        renderInto(body, text);
        if (d && d.status === "cancelled") line("^C answer stopped", "dim");
        else if (d && d.status === "succeeded" && state.voice && text.trim()) speak(plainForSpeech(text)).catch(() => null);
        scrollBottom();
      },
    });
    state.streams.add(stream);
    state.activeChat = { stream, messageId: job.message_id };
  }

  function streamSelftest(jobs) {
    const started = performance.now();
    let remaining = jobs.length;
    let ok = 0;
    const seconds = jobs.length ? Number(jobs[0].seconds) || 0 : 0;
    for (const job of jobs) {
      const bar = h("span", { class: "nyx-term-bar" }, bars(0));
      const pct = h("span", { class: "text-dim" }, "   0%");
      const status = h("span", { class: "text-mute" }, "  queued");
      print(h("div", {}, h("span", { class: "text-mute" }, `${job.id.slice(0, 7)}  ${job.title.padEnd(15)} `), bar, pct, status));
      const stream = new JobStream(job.id, {
        start: (d) => {
          status.textContent = `  running (try ${d.attempt})`;
          status.className = "text-arch2";
        },
        progress: (d) => {
          bar.textContent = bars(d.pct);
          pct.textContent = String(d.pct).padStart(5) + "%";
        },
        retry: (d) => {
          status.textContent = `  retry in ${d.in_seconds}s`;
          status.className = "text-warn";
        },
        end: (d) => {
          state.streams.delete(stream);
          remaining -= 1;
          const success = d && d.status === "succeeded";
          if (success) {
            ok += 1;
            bar.textContent = bars(100);
            pct.textContent = "  100%";
          }
          status.textContent = success ? "  \u2713 done" : `  \u2717 ${d ? d.status : "?"}`;
          status.className = success ? "text-ok" : "text-bad";
          if (!remaining) {
            const wall = (performance.now() - started) / 1000;
            line(`${ok}/${jobs.length} jobs finished in ${wall.toFixed(1)}s wall-clock \u2014 sequentially they'd need \u2248${(jobs.length * seconds).toFixed(1)}s`, ok === jobs.length ? "ok" : "warn");
          }
        },
      });
      state.streams.add(stream);
    }
  }

  // -------------------------------------------------------------- running
  function remember(text) {
    if (!text.trim()) return;
    if (state.history[state.history.length - 1] !== text) state.history.push(text);
    if (state.history.length > HISTORY_MAX) state.history = state.history.slice(-HISTORY_MAX);
    storage.set("term:history", state.history);
    state.index = -1;
  }

  function printHistory() {
    const start = Math.max(0, state.history.length - 200);
    state.history.slice(start).forEach((entry, i) => line(`${String(start + i + 1).padStart(5)}  ${entry}`));
    if (!state.history.length) line("(no history yet)", "dim");
  }

  function setVoice(on) {
    state.voice = on;
    storage.set("term:voice", on);
    voiceBtn.setAttribute("aria-pressed", on ? "true" : "false");
    clear(main.querySelector("#term-voice-icon")).append(icon(on ? "high-volume" : "mute", { size: 14, color: on ? "3fb950" : "c9d1d9" }));
    main.querySelector("#term-voice-label").textContent = on ? "voice on" : "voice off";
    voiceBtn.classList.toggle("text-ok", on);
    if (!on) stopSpeaking();
  }

  function applyClient(client) {
    if (!client) return;
    if (client.clear) clear(output);
    if (client.history) printHistory();
    if (client.voice !== undefined) setVoice(client.voice === "toggle" ? !state.voice : !!client.voice);
    if (client.say) speak(client.say).catch((err) => line(`say: ${err.message}`, "bad"));
    if (client.new_conversation) {
      state.conversation = null;
      storage.remove("term:conversation");
    }
    if (client.navigate && String(client.navigate).startsWith("/") && !String(client.navigate).startsWith("//")) {
      setTimeout(() => location.assign(client.navigate), 350);
    }
  }

  async function run(text, { echo = true } = {}) {
    const raw = String(text || "");
    if (echo) {
      print(h("div", { class: "nyx-term-cmd" }, ...promptNodes(state.cwd), h("span", {}, raw)));
      remember(raw);
    }
    const trimmed = raw.trim();
    if (!trimmed) return;
    const first = trimmed.split(" ")[0].toLowerCase();
    if ((first === "clear" || first === "cls") && trimmed === first) {
      clear(output);
      return;
    }
    if (trimmed === "history") {
      printHistory();
      return;
    }
    let res;
    try {
      res = await api("/api/terminal/exec", {
        method: "POST",
        body: { line: trimmed, cwd: state.cwd, conversation_id: state.conversation, tz_offset: tzOffsetMinutes() },
      });
    } catch (err) {
      line(`nyxsh: ${err.status === 429 ? "slow down \u2014 " : ""}${err.message}`, "bad");
      return;
    }
    for (const block of res.blocks || []) print(renderBlock(block));
    applyClient(res.client);
    if (typeof res.cwd === "string") {
      state.cwd = res.cwd;
      storage.set("term:cwd", state.cwd);
      renderPrompt();
    }
    if (res.conversation_id) {
      state.conversation = res.conversation_id;
      storage.set("term:conversation", res.conversation_id);
    }
    for (const action of res.actions || []) watchAction(action);
    if (res.job) streamChat(res.job);
    if (res.jobs && res.jobs.length) streamSelftest(res.jobs);
  }

  async function stopActive() {
    stopSpeaking();
    if (state.activeChat) {
      const { messageId } = state.activeChat;
      state.activeChat = null;
      line("^C", "dim");
      await api(`/api/chat/messages/${messageId}/stop`, { method: "POST" }).catch((err) => line(`stop: ${err.message}`, "bad"));
      return;
    }
    print(h("div", { class: "nyx-term-cmd" }, ...promptNodes(state.cwd), h("span", {}, input.value), h("span", { class: "text-mute" }, "^C")));
    input.value = "";
    syncCursor();
  }

  async function complete() {
    const value = input.value;
    let res;
    try {
      res = await api(`/api/terminal/complete?line=${encodeURIComponent(value)}&cwd=${encodeURIComponent(state.cwd)}`);
    } catch {
      return;
    }
    const candidates = res.candidates || [];
    if (!candidates.length) return;
    const token = res.token || "";
    const base = value.slice(0, value.length - token.length);
    if (candidates.length === 1) {
      const pick = candidates[0];
      input.value = base + pick + (pick.endsWith("/") ? "" : " ");
    } else {
      const shared = commonPrefix(candidates);
      if (shared.length > token.length) input.value = base + shared;
      else print(h("div", { class: "text-dim" }, candidates.join("   ")));
    }
    syncCursor();
  }

  // ------------------------------------------------------------ dictation
  function setMic(on, label = "") {
    micBtn.setAttribute("aria-pressed", on ? "true" : "false");
    micBtn.classList.toggle("text-bad", on);
    main.querySelector("#term-mic-label").textContent = label || (on ? "listening\u2026" : "dictate");
  }

  async function dictate() {
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (Recognition) {
      if (state.recognizer) {
        state.recognizer.stop();
        return;
      }
      const rec = new Recognition();
      rec.lang = navigator.language || "en-US";
      rec.interimResults = true;
      rec.maxAlternatives = 1;
      state.recognizer = rec;
      setMic(true);
      rec.onresult = (event) => {
        let text = "";
        for (let i = 0; i < event.results.length; i += 1) text += event.results[i][0].transcript;
        input.value = text;
        syncCursor();
      };
      rec.onerror = (event) => {
        if (event.error !== "aborted" && event.error !== "no-speech") toast(`dictation: ${event.error}`, "warn");
      };
      rec.onend = () => {
        state.recognizer = null;
        setMic(false);
        const text = input.value.trim();
        if (text) {
          input.value = "";
          syncCursor();
          run(text);
        }
      };
      rec.start();
      return;
    }
    if (state.recorder) {
      state.recorder.stop();
      return;
    }
    if (!navigator.mediaDevices || !window.MediaRecorder) {
      toast("this browser cannot record audio \u2014 type instead", "warn");
      return;
    }
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    } catch (err) {
      toast(`microphone blocked: ${err.message}`, "warn");
      return;
    }
    const chunks = [];
    const recorder = new MediaRecorder(stream);
    state.recorder = recorder;
    const timer = setTimeout(() => recorder.state === "recording" && recorder.stop(), 15000);
    recorder.ondataavailable = (event) => event.data.size && chunks.push(event.data);
    recorder.onstop = async () => {
      clearTimeout(timer);
      stream.getTracks().forEach((track) => track.stop());
      state.recorder = null;
      setMic(false, "transcribing\u2026");
      try {
        const wav = await toWav16k(new Blob(chunks, { type: recorder.mimeType || "audio/webm" }));
        const text = await transcribe(wav);
        if (text) run(text);
        else toast("didn't catch that", "warn");
      } catch (err) {
        toast(`speech-to-text unavailable (${err.message}) \u2014 type instead`, "warn", 6000);
      } finally {
        setMic(false);
      }
    };
    recorder.start();
    setMic(true, "recording \u2014 click to stop");
  }

  // --------------------------------------------------------------- input
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      const value = input.value;
      input.value = "";
      syncCursor();
      run(value);
    } else if (event.key === "Tab") {
      event.preventDefault();
      complete();
    } else if (event.key === "ArrowUp") {
      if (!state.history.length) return;
      event.preventDefault();
      if (state.index === -1) {
        state.draft = input.value;
        state.index = state.history.length;
      }
      state.index = Math.max(0, state.index - 1);
      input.value = state.history[state.index];
      syncCursor();
    } else if (event.key === "ArrowDown") {
      if (state.index === -1) return;
      event.preventDefault();
      state.index += 1;
      if (state.index >= state.history.length) {
        state.index = -1;
        input.value = state.draft;
      } else input.value = state.history[state.index];
      syncCursor();
    } else if (event.ctrlKey && (event.key === "l" || event.key === "L")) {
      event.preventDefault();
      clear(output);
    } else if (event.ctrlKey && (event.key === "c" || event.key === "C")) {
      const selected = window.getSelection ? String(window.getSelection()) : "";
      if (selected || input.selectionStart !== input.selectionEnd) return; // let the browser copy
      event.preventDefault();
      stopActive();
    } else if (event.key === "Escape") {
      input.value = "";
      syncCursor();
    }
  });
  for (const type of ["input", "keyup", "click", "focus", "blur", "select"]) input.addEventListener(type, syncCursor);
  screen.addEventListener("mouseup", () => {
    if (!String(window.getSelection ? window.getSelection() : "")) input.focus();
  });
  voiceBtn.addEventListener("click", () => setVoice(!state.voice));
  micBtn.addEventListener("click", () => dictate().catch(errorToast));
  main.querySelector("#term-clear").addEventListener("click", () => {
    clear(output);
    input.focus();
  });
  main.querySelector("#term-new").addEventListener("click", () => run("new"));

  // right click on the screen (the input keeps the browser's copy / paste menu)
  const offMenu = contextMenu(screen, null, () => {
    const selected = window.getSelection ? String(window.getSelection()) : "";
    return [
      selected ? { label: "copy selection", icon: "copy", hint: "mod+c", action: () => copyText(selected).then(() => toast("copied", "ok", 1200)) } : null,
      { label: "paste into the prompt", icon: "import", action: async () => {
        try {
          const text = await navigator.clipboard.readText();
          input.value += text.split("\n").join(" ");
          syncCursor();
          input.focus();
        } catch {
          toast("the browser blocked clipboard access — use Ctrl+V in the prompt", "warn", 4000);
        }
      } },
      { label: "copy the whole screen", icon: "copy", action: () => copyText(output.innerText).then(() => toast("screen copied", "ok", 1200)) },
      "-",
      state.activeChat ? { label: "stop the answer", icon: "stop-squared", hint: "ctrl+c", action: () => stopActive() } : null,
      { label: "clear the screen", icon: "delete-forever", hint: "ctrl+l", action: () => {
        clear(output);
        input.focus();
      } },
      { label: "new conversation", icon: "plus-math", action: () => run("new") },
      { label: state.voice ? "voice off" : "voice on (speak answers)", icon: state.voice ? "mute" : "high-volume", action: () => setVoice(!state.voice) },
      { label: "dictate", icon: "microphone", action: () => dictate().catch(errorToast) },
    ];
  }, { title: "nyxsh" });
  // nyxsh handles these keys in its own prompt; listed here so "?" shows them
  const offKeys = register("Terminal (in the prompt)", [
    { keys: "enter", label: "run the command / ask NYX", when: () => false, action: () => null },
    { keys: "tab", label: "complete a command", when: () => false, action: () => null },
    { keys: ["arrowup", "arrowdown"], label: "command history", when: () => false, action: () => null },
    { keys: "ctrl+l", label: "clear the screen", when: () => false, action: () => null },
    { keys: "ctrl+c", label: "stop the running answer (or cancel the line)", when: () => false, action: () => null },
    { keys: "escape", label: "clear the line", when: () => false, action: () => null },
  ]);

  // ---------------------------------------------------------------- boot
  renderPrompt();
  setVoice(!!state.voice);
  print(h("pre", { class: "nyx-glow m-0 text-[11px] leading-[1.2] text-arch2" }, BANNER.join("\n")));
  line(`Welcome to NEURONYX \u2014 nyxsh 1.0 on tty1 (${new Date().toLocaleString()})`, "arch");
  line("Type 'help' for commands. Anything that isn't a command is sent to NYX; 'voice on' makes it talk back.", "dim");
  await run("neofetch", { echo: false }).catch(() => null);
  input.focus();
  syncCursor();

  return () => {
    offKeys();
    offMenu();
    state.disposed = true;
    for (const stream of state.streams) stream.close();
    state.streams.clear();
    if (state.recognizer) state.recognizer.abort();
    if (state.recorder && state.recorder.state === "recording") state.recorder.stop();
    stopSpeaking();
  };
}
