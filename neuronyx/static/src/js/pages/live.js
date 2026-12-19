// Live talk page: Gemini-Live style hands-free voice conversation with the active character.
import { api, clear, errorToast, h, icon, storage, toast } from "../core.js";
import { DUPLEX_LABELS, DUPLEX_MODES, LiveClient, savedDuplex } from "../live-core.js";
import { Orb } from "../orb.js";
import { watchAction } from "../actions-ui.js";
import { allPages, cursorParam } from "../pager.js";
import { isTyping, register, withHint } from "../shortcuts.js";
import { cameraSnapshot, pictureTray, wireDrop, wirePaste } from "../picture-tray.js";

const STATE_TEXT = {
  idle: "press start and allow the microphone",
  connecting: "connecting to the kernel…",
  listening: "listening — just talk",
  hearing: "hearing you…",
  transcribing: "transcribing…",
  thinking: "thinking…",
  speaking: "speaking — talk over me to interrupt",
  muted: "microphone muted",
  error: "something went wrong",
};
// what "speaking" means depends on the "mic while NYX speaks" setting
const SPEAKING_TEXT = {
  smart: "speaking — talk over me to interrupt",
  ignore: "speaking — your mic is ignored until I finish (Esc stops me)",
  headphones: "speaking — just talk to interrupt",
};

export async function init(main, data) {
  const $ = (id) => main.querySelector(`#${id}`);
  const els = {
    canvas: $("live-orb"), start: $("live-start"), stop: $("live-stop"), mute: $("live-mute"), ptt: $("live-ptt"),
    state: $("live-state"), userCaption: $("live-user-caption"), aiCaption: $("live-ai-caption"), log: $("live-log"),
    character: $("live-character"), mode: $("live-mode"), voiceOut: $("live-voice-out"), form: $("live-type"),
    text: $("live-text"), conn: $("live-conn-text"), connDot: $("live-conn-dot"), stt: $("live-stt"), tts: $("live-tts"),
    model: $("live-model"), duplex: $("live-duplex"), pending: $("live-pending"), pendingSummary: $("live-pending-summary"),
    pendingSeconds: $("live-pending-seconds"), ring: $("live-ring"), pendingCancel: $("live-pending-cancel"), openChat: $("live-open-chat"),
    stage: $("live-stage"), pictures: $("live-pictures"), pictureHint: $("live-picture-hint"), ask: $("live-ask"),
    attach: $("live-attach"), camera: $("live-camera"), file: $("live-file"),
  };
  let characters = [];
  let client = null;
  let aiText = "";
  let aiItem = null;
  let countdown = null;
  const actionWait = Number(data.action_wait_s || 5);

  const orb = new Orb(els.canvas, { levels: () => (client ? client.levels() : { mic: 0, out: 0 }) });
  // pictures to show NYX: they go along with the next thing you say or type
  const tray = pictureTray(els.pictures, {
    compact: true,
    onChange: (items) => {
      els.pictureHint.hidden = items.length === 0;
    },
  });

  // ---------------------------------------------------------- characters
  try {
    let activeId = null;
    characters = await allPages((cursor) => api(`/api/characters?limit=200${cursorParam(cursor)}`), (data) => {
      activeId = data.active_id;
      return data.characters;
    });
    const wanted = Number(new URLSearchParams(location.search).get("character")) || activeId;
    for (const c of characters) els.character.append(h("option", { value: String(c.id), selected: c.id === wanted }, c.name));
    applyCharacter(characters.find((c) => c.id === wanted) || characters[0]);
  } catch (err) {
    errorToast(err, "characters");
  }

  function applyCharacter(c) {
    if (!c) return;
    orb.setCharacter({ photoUrl: c.photo_url, accent: c.accent, name: c.name });
    els.tts.textContent = c.has_voice ? `voice: ${c.name} (cloned)` : `voice: ${c.kokoro_voice}`;
  }

  els.character.addEventListener("change", () => {
    const c = characters.find((item) => String(item.id) === els.character.value);
    applyCharacter(c);
    if (client && c) client.setCharacter(c.id);
  });

  // ------------------------------------------------------------- log + UI
  function log(kind, text, pictures = []) {
    const cls = { user: "nyx-live-log-user", ai: "nyx-live-log-ai", sys: "nyx-live-log-sys" }[kind];
    const item = h("li", { class: cls }, text);
    if (pictures.length) {
      item.append(h("span", { class: "nyx-live-log-pictures" }, pictures.map((picture) => h("img", {
        src: `/api/chat/images/${picture.file_id}?w=160`, alt: picture.name || "picture", title: picture.name || "picture", loading: "lazy",
      }))));
    }
    els.log.append(item);
    els.log.scrollTop = els.log.scrollHeight;
    return item;
  }

  function setConn(online, label) {
    els.conn.textContent = label;
    els.connDot.className = "nyx-dot " + (online ? "is-ok" : "is-bad");
  }

  function showPending(msg) {
    els.pending.classList.remove("hidden");
    els.pendingSummary.textContent = msg.summary;
    const total = Number(msg.seconds || actionWait);
    const started = performance.now();
    cancelAnimationFrame(countdown);
    const circumference = 125.66;
    const tick = () => {
      const left = Math.max(0, total - (performance.now() - started) / 1000);
      els.pendingSeconds.textContent = left.toFixed(1);
      els.ring.style.strokeDashoffset = String(circumference * (1 - left / total));
      if (left > 0) countdown = requestAnimationFrame(tick);
    };
    tick();
  }

  function hidePending() {
    cancelAnimationFrame(countdown);
    els.pending.classList.add("hidden");
  }

  function setControls(live) {
    els.start.classList.toggle("is-live", live);
    clear(els.start).append(icon(live ? "stop" : "microphone", { size: 28, color: "06080c" }));
    els.start.setAttribute("aria-label", live ? "Stop live session" : "Start live session");
    els.stop.disabled = !live;
    els.mute.disabled = !live;
    els.ptt.disabled = !live || els.mode.value !== "ptt";
  }

  // ------------------------------------------------------------- events
  function onEvent(type, msg) {
    switch (type) {
      case "state":
        orb.setState(msg.state);
        els.state.textContent = msg.state === "speaking" ? SPEAKING_TEXT[els.duplex.value] || STATE_TEXT.speaking : STATE_TEXT[msg.state] || msg.state;
        if (msg.state === "connecting") setConn(false, "connecting…");
        break;
      case "ready":
        setConn(true, "live");
        els.stt.textContent = `stt: ${msg.stt === "server" ? "whisper (server)" : "browser"}`;
        els.tts.textContent = msg.tts && (msg.tts.kokoro || msg.tts.clone) ? els.tts.textContent : "voice: browser fallback";
        if (msg.conversation_id) els.openChat.href = `/chat/${msg.conversation_id}`;
        break;
      case "conversation":
        storage.set("live:conversation", msg.id);
        els.openChat.href = `/chat/${msg.id}`;
        break;
      case "character":
        applyCharacter(msg.character);
        toast(`now talking to ${msg.character.name}`, "ok", 1800);
        break;
      case "interim":
        els.userCaption.textContent = msg.text;
        break;
      case "sent":
        if (msg.source === "typed") {
          els.userCaption.textContent = msg.text;
        }
        break;
      case "transcript":
        if (msg.ignored) {
          if (msg.echo || msg.why === "echo") {
            log("sys", `ignored "${(msg.text || "").slice(0, 60)}" - that was NYX's own voice coming back through the mic`);
            els.state.textContent = "ignored NYX's own echo — carrying on";
          } else if (msg.why === "nyx_speaking") {
            log("sys", "(mic ignored while NYX was speaking)");
          } else if (msg.why === "backchannel") {
            els.state.textContent = `heard “${msg.text}” — carrying on`;
          }
        } else if (msg.text) {
          els.userCaption.textContent = msg.text;
          log("user", msg.text);
          if (msg.echo_stripped) log("sys", "(cut NYX's own words out of what you said)");
        } else if (msg.empty) els.state.textContent = "didn't catch that — try again";
        break;
      case "images_used":
        tray.forget(msg.ids);
        log("user", `showed NYX ${msg.ids.length} picture${msg.ids.length === 1 ? "" : "s"}`, msg.pictures || []);
        break;
      case "assistant_start":
        aiText = "";
        els.aiCaption.textContent = "";
        aiItem = msg.canned ? null : log("ai", "…");
        break;
      case "delta":
        aiText += msg.text;
        els.aiCaption.textContent = aiText.length > 420 ? "…" + aiText.slice(-420) : aiText;
        if (aiItem) aiItem.textContent = aiText;
        break;
      case "assistant_end":
        if (aiItem && !aiText) aiItem.remove();
        if (msg.canned && aiText) log("sys", aiText);
        aiItem = null;
        break;
      case "status":
        if (msg.provider) {
          els.model.classList.remove("hidden");
          els.model.textContent = `${msg.provider}${msg.route ? " · " + msg.route : ""}`;
        }
        if (msg.fallback) log("sys", `${msg.fallback.from} unavailable — switched model`);
        break;
      case "action_pending":
        showPending(msg);
        if (!msg.merged) log("sys", `⚙ ${msg.summary}`);
        break;
      case "action_cancelled":
        hidePending();
        log("sys", `✕ cancelled (${msg.reason || "cancelled"})`);
        break;
      case "action":
        hidePending();
        watchAction(msg.action);
        log("sys", `→ proposal ready to review: ${msg.action.title}`);
        break;
      case "barge_in":
        if (msg.soft) els.state.textContent = "you're talking over NYX — lowering its voice…";
        else els.aiCaption.textContent = "";
        break;
      case "barge_cancelled":
        if (msg.reason === "echo") log("sys", "(false alarm: that was NYX's own voice — carrying on)");
        break;
      case "echo_hint":
        log("sys", "NYX keeps hearing its own voice through your speakers. Use headphones, or set “mic while NYX speaks” to “ignore every voice” (press D).");
        toast("NYX hears itself — try headphones or the “ignore every voice” mode (D)", "warn", 7000);
        break;
      case "discarded":
        log("sys", "(ignored what you said while NYX was speaking)");
        break;
      case "duplex":
        els.duplex.value = msg.mode;
        break;
      case "interrupted":
        log("sys", "(interrupted)");
        break;
      case "error":
        if (msg.code === "stt_unavailable") log("sys", "server speech recognition offline — using the browser's");
        else toast(msg.message || "live error", "error", 5000);
        break;
      default:
        break;
    }
  }

  async function startSession() {
    const characterId = Number(els.character.value) || null;
    client = new LiveClient({
      characterId,
      conversationId: storage.get("live:conversation", null),
      mode: els.mode.value,
      onEvent,
      pictures: () => tray.ready(),
    });
    client.setDuplex(els.duplex.value);
    setControls(true);
    await client.start();
    client.setVoiceOutput(els.voiceOut.value !== "off");
  }

  function stopSession() {
    if (client) client.stop();
    client = null;
    hidePending();
    setControls(false);
    setConn(false, "offline");
    orb.setState("idle");
  }

  els.mode.value = storage.get("live:mode", "vad");
  els.voiceOut.value = storage.get("live:voice", "on");
  els.duplex.value = savedDuplex();

  function setDuplex(mode, announce = false) {
    const next = DUPLEX_MODES.includes(mode) ? mode : "smart";
    els.duplex.value = next;
    storage.set("live:duplex", next);
    if (client) client.setDuplex(next);
    if (client && client.state === "speaking") els.state.textContent = SPEAKING_TEXT[next];
    if (announce) toast(`mic while NYX speaks: ${DUPLEX_LABELS[next]}`, "info", 2600);
  }
  const cycleDuplex = () => setDuplex(DUPLEX_MODES[(DUPLEX_MODES.indexOf(els.duplex.value) + 1) % DUPLEX_MODES.length], true);
  els.duplex.addEventListener("change", () => setDuplex(els.duplex.value));
  const toggleSession = () => (client ? stopSession() : startSession().catch((err) => errorToast(err, "live")));
  const toggleMute = () => {
    if (!client) return;
    const muted = !client.muted;
    client.setMuted(muted);
    els.mute.setAttribute("aria-pressed", String(muted));
    clear(els.mute).append(icon(muted ? "microphone" : "mute", { size: 15 }), muted ? " unmute" : " mute");
  };
  const flip = (select, a, b) => {
    select.value = select.value === a ? b : a;
    select.dispatchEvent(new Event("change"));
  };
  els.start.addEventListener("click", toggleSession);
  els.stop.addEventListener("click", stopSession);
  els.mute.addEventListener("click", toggleMute);
  els.mode.addEventListener("change", () => {
    if (client) client.setMode(els.mode.value);
    storage.set("live:mode", els.mode.value);
    els.ptt.disabled = !client || els.mode.value !== "ptt";
  });
  els.voiceOut.addEventListener("change", () => {
    storage.set("live:voice", els.voiceOut.value);
    if (client) client.setVoiceOutput(els.voiceOut.value !== "off");
  });
  const pttDown = (event) => {
    event.preventDefault();
    if (client && els.mode.value === "ptt") client.pttDown();
  };
  const pttUp = () => {
    if (client && els.mode.value === "ptt") client.pttUp();
  };
  els.ptt.addEventListener("pointerdown", pttDown);
  els.ptt.addEventListener("pointerup", pttUp);
  els.ptt.addEventListener("pointerleave", pttUp);
  const onKey = (event) => {
    if (event.code !== "Space" || isTyping(event.target) || els.mode.value !== "ptt" || !client) return;
    event.preventDefault();
    if (event.type === "keydown" && !event.repeat) client.pttDown();
    if (event.type === "keyup") client.pttUp();
  };
  document.addEventListener("keydown", onKey);
  document.addEventListener("keyup", onKey);
  els.pendingCancel.addEventListener("click", () => client && client.cancelAction());
  els.form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = els.text.value.trim();
    if (!text && !tray.count()) return;
    if (!client) {
      toast("start the live session first", "warn");
      return;
    }
    if (tray.busy()) {
      toast("waiting for the picture to finish scanning…", "info", 1800);
      await tray.settle();
    }
    if (client.sendText(text)) els.text.value = "";
  });
  // ---------------------------------------------------------- pictures
  const addPictures = (files) => {
    const added = tray.add(files);
    if (added && client) toast("NYX will see it with the next thing you say", "info", 2400);
    return added;
  };
  const pickPictures = () => els.file.click();
  const snapshot = async () => {
    const file = await cameraSnapshot();
    if (file) addPictures([file]);
  };
  const askNow = async () => {
    if (!client) {
      toast("start the live session first", "warn");
      return;
    }
    await tray.settle();
    if (!client.askAboutPictures(els.text.value.trim())) toast("the picture is not ready yet", "warn");
    else els.text.value = "";
  };
  els.attach.addEventListener("click", pickPictures);
  els.camera.addEventListener("click", () => snapshot().catch((err) => errorToast(err, "camera")));
  els.file.addEventListener("change", () => {
    addPictures(els.file.files);
    els.file.value = "";
  });
  els.ask.addEventListener("click", () => askNow().catch((err) => errorToast(err)));
  const offPaste = wirePaste(document, addPictures);
  const offDrop = wireDrop(els.stage, addPictures);
  const unbindKeys = register("Live talk", [
    { keys: "s", label: "start / end the live session", action: toggleSession },
    { keys: "escape", label: "stop NYX talking", action: () => client.interrupt(), when: () => !!client, allowInInput: true },
    { keys: "m", label: "mute / unmute the microphone", action: toggleMute, when: () => !!client },
    { keys: "d", label: "mic while NYX speaks: talk over → ignore → headphones", action: cycleDuplex },
    { keys: "p", label: "hands-free / push-to-talk", action: () => flip(els.mode, "vad", "ptt") },
    { keys: "v", label: "AI voice on / captions only", action: () => flip(els.voiceOut, "on", "off") },
    { keys: "/", label: "type a message", action: () => els.text.focus() },
    { keys: "alt+a", label: "show NYX a picture (or paste / drop one)", allowInInput: true, action: pickPictures },
    { keys: "c", label: "take a camera snapshot for NYX", action: () => snapshot().catch((err) => errorToast(err, "camera")) },
    { keys: "space", label: "hold to talk (push-to-talk mode)", action: () => {}, when: () => false },
  ]);
  els.start.title = withHint("start / end live talk", "s");
  els.stop.title = withHint("end the session", "s");
  els.mute.title = withHint("mute the microphone", "m");
  els.ptt.title = "hold to talk (or hold Space)";
  els.duplex.title = withHint("what the mic does while NYX speaks", "d");
  els.attach.title = withHint("show NYX a picture — or paste / drop one", "alt+a");
  els.camera.title = withHint("take a camera snapshot for NYX", "c");
  return () => {
    unbindKeys();
    offPaste();
    offDrop();
    tray.clear();
    document.removeEventListener("keydown", onKey);
    document.removeEventListener("keyup", onKey);
    stopSession();
    orb.destroy();
  };
}
