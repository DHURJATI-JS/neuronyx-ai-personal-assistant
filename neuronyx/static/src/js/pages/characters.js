// Characters: persona + photo + 6-10 s voice sample (recorded or uploaded, converted to WAV in the browser).
import { api, clear, confirmDialog, errorToast, h, icon, toast } from "../core.js";
import { audioBufferToMono, encodeWav } from "../live-core.js";
import { contextMenu, moreButton } from "../contextmenu.js";
import { cursorParam, pager } from "../pager.js";
import { register } from "../shortcuts.js";
import { navigate } from "../app.js";

const SAMPLE_RATE = 24000;
const MAX_RECORD_S = 10;

function trimSilence(samples, rate, threshold = 0.012) {
  const frame = Math.round(rate * 0.02);
  let first = -1;
  let last = -1;
  for (let start = 0; start + frame <= samples.length; start += frame) {
    let energy = 0;
    for (let i = start; i < start + frame; i += 1) energy += samples[i] * samples[i];
    if (Math.sqrt(energy / frame) > threshold) {
      if (first < 0) first = start;
      last = start + frame;
    }
  }
  if (first < 0) return samples.subarray(0, 0);
  const pad = Math.round(rate * 0.15);
  return samples.subarray(Math.max(0, first - pad), Math.min(samples.length, last + pad));
}

export async function init(main, data) {
  const voiceMin = Number(data.voice_min || 5.5);
  const voiceMax = Number(data.voice_max || 10.5);
  const grid = main.querySelector("#char-grid");
  const form = main.querySelector("#char-form");
  const formTitle = main.querySelector("#char-form-title");
  const photoInput = main.querySelector("#char-photo");
  const photoPreview = main.querySelector("#char-photo-preview");
  const voiceFile = main.querySelector("#char-voice-file");
  const recordBtn = main.querySelector("#char-record");
  const recTime = main.querySelector("#char-rec-time");
  const meter = main.querySelector("#char-meter");
  const voicePreview = main.querySelector("#char-voice-preview");
  const voiceStatus = main.querySelector("#char-voice-status");
  const kokoroSelect = main.querySelector("#char-kokoro");
  const rateLabel = main.querySelector("#char-rate-label");
  let characters = [];
  let activeId = null;
  let editing = null;
  let voiceBlob = null;
  let previewUrl = null;
  let photoUrl = null;
  let recorder = null;
  let recordTimer = null;
  let meterFrame = null;
  let audioCtx = null;
  let previewAudio = null;

  function ctx() {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    return audioCtx;
  }

  // ---------------------------------------------------------------- list
  const list = pager({
    after: grid,
    auto: false, // on most screens the editor sits below the cards: it must stay in reach
    label: "more characters",
    load: (cursor, signal) => api(`/api/characters?limit=50${cursorParam(cursor)}`, { signal }),
    render: (data, first) => {
      activeId = data.active_id;
      if (first) {
        characters = data.characters;
        redraw();
      } else {
        characters.push(...data.characters);
        grid.append(...data.characters.map(card));
      }
    },
  });

  function badge(text, cls = "") {
    return h("span", { class: `nyx-badge ${cls}` }, text);
  }

  function card(c) {
    const photo = h("div", { class: "nyx-char-photo" });
    if (c.photo_url) photo.append(h("img", { src: c.photo_url, alt: `${c.name} portrait`, loading: "lazy" }));
    else photo.textContent = c.name.slice(0, 3).toUpperCase();
    const voiceLabel = c.has_voice ? (c.clone_ready ? "cloned voice ✓" : "cloned voice (pending)") : `kokoro ${c.kokoro_voice}`;
    const actions = h("div", { class: "mt-auto flex flex-wrap gap-1" },
      h("a", { class: "nyx-btn nyx-btn-primary nyx-btn-sm no-underline", href: `/live?character=${c.id}` }, icon("microphone", { size: 13, color: "06080c" }), "talk"),
      h("button", { class: "nyx-btn nyx-btn-sm", type: "button", onclick: () => openChat(c) }, icon("chat-message", { size: 13 }), "chat"),
      c.id === activeId ? null : h("button", { class: "nyx-btn nyx-btn-sm", type: "button", onclick: () => activate(c) }, icon("star", { size: 13 }), "set active"),
      h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", "aria-label": `preview ${c.name}'s voice`, onclick: () => preview(c) }, icon("speaker", { size: 13 }), "hear"),
      h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", "aria-label": `edit ${c.name}`, onclick: () => edit(c) }, icon("edit", { size: 13 })),
      c.is_builtin ? null : h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", "aria-label": `delete ${c.name}`, onclick: () => remove(c) }, icon("trash", { size: 13 })),
      moreButton(() => characterItems(c), { title: c.name, label: `more options for ${c.name}`, cls: "nyx-more-inline" }));
    return h("article", { class: `nyx-char-card ${c.id === activeId ? "is-active" : ""}`, dataset: { charId: String(c.id) } },
      photo,
      h("div", { class: "flex flex-wrap items-center gap-1.5" },
        h("strong", { class: "text-[15px] text-fg" }, c.name),
        c.id === activeId ? badge("active", "nyx-badge-arch") : null,
        c.is_builtin ? badge("built-in") : null),
      h("div", { class: "flex flex-wrap gap-1" }, badge(voiceLabel, c.has_voice ? "nyx-badge-ok" : ""), badge(`${c.speech_rate}×`)),
      h("p", { class: "line-clamp-4 text-[12px] text-dim" }, c.persona || "(no persona yet)"),
      actions);
  }

  function redraw() {
    clear(grid).append(...characters.map(card));
    if (!characters.length) grid.append(h("p", { class: "text-mute" }, "no characters"));
  }

  function characterItems(c) {
    return [
      { label: `talk live with ${c.name}`, icon: "microphone", href: `/live?character=${c.id}` },
      { label: "chat", icon: "chat-message", action: () => openChat(c) },
      c.id === activeId ? { label: "active companion", icon: "star", disabled: true, checked: true } : { label: "set as active companion", icon: "star", action: () => activate(c) },
      { label: "hear the voice", icon: "speaker", action: () => preview(c) },
      "-",
      { label: "edit…", icon: "edit", action: () => edit(c) },
      c.is_builtin ? { label: "built-in characters cannot be deleted", icon: "info", disabled: true } : { label: "delete…", icon: "trash", danger: true, action: () => remove(c) },
    ];
  }
  const offMenu = contextMenu(grid, "article[data-char-id]", (el) => {
    const c = characters.find((x) => String(x.id) === el.dataset.charId);
    return c ? characterItems(c) : [];
  }, { title: (el) => (characters.find((x) => String(x.id) === el.dataset.charId) || {}).name || "character" });

  async function activate(c) {
    try {
      await api(`/api/characters/${c.id}/activate`, { method: "POST" });
      activeId = c.id;
      toast(`${c.name} is now your active companion`, "ok");
      redraw();
    } catch (err) {
      errorToast(err);
    }
  }

  async function openChat(c) {
    await activate(c);
    navigate("/chat");
  }

  async function preview(c) {
    try {
      const resp = await api("/api/tts", { method: "POST", body: { text: c.greeting || `Hi, I'm ${c.name}.`, character_id: c.id }, raw: true });
      if (resp.status === 503) {
        toast("no server voice is running - start Kokoro (docker compose --profile tts up -d)", "warn", 6000);
        return;
      }
      if (!resp.ok) throw new Error(`voice preview failed (${resp.status})`);
      const url = URL.createObjectURL(await resp.blob());
      if (previewAudio) previewAudio.pause();
      previewAudio = new Audio(url);
      previewAudio.addEventListener("ended", () => URL.revokeObjectURL(url));
      await previewAudio.play();
      toast(`voice engine: ${resp.headers.get("x-nyx-voice-engine")} (${resp.headers.get("x-nyx-voice")})`, "info", 2500);
    } catch (err) {
      errorToast(err);
    }
  }

  async function remove(c) {
    const ok = await confirmDialog({
      title: `delete ${c.name}`,
      text: `Delete ${c.name}? The photo and voice sample move to the recycle bin (you can restore or permanently delete them there). Conversations are kept.`,
      confirm: "delete",
      danger: true,
    });
    if (!ok) return;
    try {
      await api(`/api/characters/${c.id}`, { method: "DELETE" });
      toast(`${c.name} deleted`, "ok");
      if (editing && editing.id === c.id) resetForm();
      await list.refresh();
    } catch (err) {
      errorToast(err);
    }
  }

  // --------------------------------------------------------------- editor
  function setPhotoPreview(url, label) {
    clear(photoPreview);
    if (url) photoPreview.append(h("img", { src: url, alt: "" }));
    else photoPreview.textContent = (label || "?").slice(0, 3).toUpperCase();
  }

  function setVoiceStatus(text, kind = "dim") {
    voiceStatus.textContent = text;
    voiceStatus.className = `min-h-4 text-[11.5px] ${kind === "ok" ? "text-ok" : kind === "bad" ? "text-bad" : "text-dim"}`;
  }

  function resetForm() {
    editing = null;
    form.reset();
    voiceBlob = null;
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    if (photoUrl) URL.revokeObjectURL(photoUrl);
    previewUrl = null;
    photoUrl = null;
    voicePreview.classList.add("hidden");
    voicePreview.removeAttribute("src");
    setVoiceStatus("");
    setPhotoPreview(null, "?");
    formTitle.textContent = "Create a new companion.";
    rateLabel.textContent = "1.00";
    main.querySelector("#char-photo-remove-wrap").classList.add("hidden");
    main.querySelector("#char-voice-remove-wrap").classList.add("hidden");
  }

  async function edit({ id }) {
    let c;
    try {
      c = await api(`/api/characters/${id}`); // the list shortens the persona
    } catch (err) {
      errorToast(err);
      return;
    }
    resetForm();
    editing = c;
    formTitle.textContent = `Editing ${c.name}${c.is_builtin ? " (built-in)" : ""}.`;
    form.elements.name.value = c.name;
    form.elements.persona.value = c.persona;
    form.elements.greeting.value = c.greeting;
    form.elements.accent.value = c.accent || "#1793d1";
    form.elements.speech_rate.value = String(c.speech_rate);
    rateLabel.textContent = Number(c.speech_rate).toFixed(2);
    if (![...kokoroSelect.options].some((o) => o.value === c.kokoro_voice)) kokoroSelect.append(h("option", { value: c.kokoro_voice }, c.kokoro_voice));
    kokoroSelect.value = c.kokoro_voice;
    setPhotoPreview(c.photo_url, c.name);
    main.querySelector("#char-photo-remove-wrap").classList.toggle("hidden", !c.photo_url);
    main.querySelector("#char-photo-remove-wrap").classList.toggle("flex", !!c.photo_url);
    main.querySelector("#char-voice-remove-wrap").classList.toggle("hidden", !c.has_voice);
    main.querySelector("#char-voice-remove-wrap").classList.toggle("flex", !!c.has_voice);
    if (c.voice_url) {
      voicePreview.src = c.voice_url;
      voicePreview.classList.remove("hidden");
      setVoiceStatus(`current sample: ${c.voice_seconds}s${c.clone_ready ? " · registered with the voice-clone engine" : ""}`, "ok");
    }
    form.scrollIntoView({ behavior: "smooth", block: "start" });
    form.elements.name.focus();
  }

  photoInput.addEventListener("change", () => {
    const file = photoInput.files && photoInput.files[0];
    if (photoUrl) URL.revokeObjectURL(photoUrl);
    photoUrl = file ? URL.createObjectURL(file) : null;
    setPhotoPreview(photoUrl, form.elements.name.value);
  });
  form.elements.speech_rate.addEventListener("input", () => {
    rateLabel.textContent = Number(form.elements.speech_rate.value).toFixed(2);
  });

  // voice sample pipeline: any audio -> mono 24 kHz -> trim silence -> 6-10 s -> WAV
  async function processAudio(arrayBuffer, origin) {
    setVoiceStatus("processing…");
    let buffer;
    try {
      buffer = await ctx().decodeAudioData(arrayBuffer);
    } catch {
      setVoiceStatus("could not decode this audio file - try WAV, MP3, M4A or OGG", "bad");
      return;
    }
    let samples = trimSilence(await audioBufferToMono(buffer, SAMPLE_RATE), SAMPLE_RATE);
    let seconds = samples.length / SAMPLE_RATE;
    if (seconds < voiceMin) {
      voiceBlob = null;
      setVoiceStatus(`${origin}: only ${seconds.toFixed(1)}s of speech - record at least ${Math.ceil(voiceMin)} seconds`, "bad");
      return;
    }
    let note = "";
    if (seconds > voiceMax - 0.3) {
      samples = samples.subarray(0, Math.round((voiceMax - 0.6) * SAMPLE_RATE));
      note = ` (trimmed from ${seconds.toFixed(1)}s)`;
      seconds = samples.length / SAMPLE_RATE;
    }
    voiceBlob = new Blob([encodeWav(samples, SAMPLE_RATE)], { type: "audio/wav" });
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = URL.createObjectURL(voiceBlob);
    voicePreview.src = previewUrl;
    voicePreview.classList.remove("hidden");
    setVoiceStatus(`ready: ${seconds.toFixed(1)}s voice sample${note} ✓`, "ok");
  }

  voiceFile.addEventListener("change", async () => {
    const file = voiceFile.files && voiceFile.files[0];
    if (!file) return;
    if (file.size > 16 * 1024 * 1024) {
      setVoiceStatus("file too large (max 16 MB)", "bad");
      return;
    }
    await processAudio(await file.arrayBuffer(), "upload");
    voiceFile.value = "";
  });

  function stopRecording() {
    if (recorder && recorder.state !== "inactive") recorder.stop();
  }

  recordBtn.addEventListener("click", async () => {
    if (recorder && recorder.state === "recording") {
      stopRecording();
      return;
    }
    if (!navigator.mediaDevices || !window.MediaRecorder) {
      setVoiceStatus("recording is not supported here (needs HTTPS or localhost) - upload a file instead", "bad");
      return;
    }
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 } });
    } catch (err) {
      setVoiceStatus(`microphone unavailable: ${err.message}`, "bad");
      return;
    }
    const chunks = [];
    recorder = new MediaRecorder(stream);
    const analyser = ctx().createAnalyser();
    analyser.fftSize = 512;
    ctx().createMediaStreamSource(stream).connect(analyser);
    const scratch = new Float32Array(analyser.fftSize);
    const started = performance.now();
    const label = recordBtn.querySelector("span");
    const tick = () => {
      analyser.getFloatTimeDomainData(scratch);
      let sum = 0;
      for (const v of scratch) sum += v * v;
      meter.style.width = `${Math.min(100, Math.sqrt(sum / scratch.length) * 400)}%`;
      const elapsed = (performance.now() - started) / 1000;
      recTime.textContent = `${elapsed.toFixed(1)} s`;
      if (elapsed >= MAX_RECORD_S) stopRecording();
      meterFrame = requestAnimationFrame(tick);
    };
    recorder.ondataavailable = (event) => {
      if (event.data && event.data.size) chunks.push(event.data);
    };
    recorder.onstop = async () => {
      cancelAnimationFrame(meterFrame);
      clearTimeout(recordTimer);
      meter.style.width = "0%";
      stream.getTracks().forEach((track) => track.stop());
      recordBtn.classList.remove("nyx-btn-danger");
      label.textContent = "record again";
      const blob = new Blob(chunks, { type: recorder.mimeType || "audio/webm" });
      await processAudio(await blob.arrayBuffer(), "recording");
    };
    recorder.start(250);
    recordBtn.classList.add("nyx-btn-danger");
    label.textContent = "stop";
    setVoiceStatus("recording… read the sentence above naturally (auto-stops at 10 s)");
    recordTimer = setTimeout(stopRecording, (MAX_RECORD_S + 0.5) * 1000);
    tick();
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const name = form.elements.name.value.trim();
    if (!name) {
      toast("give the character a name", "warn");
      form.elements.name.focus();
      return;
    }
    const photo = photoInput.files && photoInput.files[0];
    if ((photo || voiceBlob) && !form.elements.consent.checked) {
      toast("please confirm you own (or have consent for) this photo/voice", "warn", 5000);
      return;
    }
    const fd = new FormData();
    fd.append("name", name);
    fd.append("persona", form.elements.persona.value);
    fd.append("greeting", form.elements.greeting.value);
    fd.append("kokoro_voice", kokoroSelect.value);
    fd.append("speech_rate", form.elements.speech_rate.value);
    fd.append("accent", form.elements.accent.value);
    fd.append("consent", form.elements.consent.checked ? "true" : "");
    if (photo) fd.append("photo", photo, photo.name);
    if (voiceBlob) fd.append("voice", voiceBlob, "voice.wav");
    if (editing) {
      if (form.elements.remove_photo.checked) fd.append("remove_photo", "true");
      if (form.elements.remove_voice.checked) fd.append("remove_voice", "true");
    }
    const save = main.querySelector("#char-save");
    save.disabled = true;
    try {
      const saved = await api(editing ? `/api/characters/${editing.id}` : "/api/characters", { method: editing ? "PATCH" : "POST", form: fd });
      toast(`${saved.name} saved${saved.has_voice ? " — registering the cloned voice in the background" : ""}`, "ok", 4500);
      resetForm();
      await list.refresh();
    } catch (err) {
      errorToast(err, "save failed");
    } finally {
      save.disabled = false;
    }
  });
  main.querySelector("#char-reset").addEventListener("click", resetForm);
  main.querySelector("#char-new").addEventListener("click", () => {
    resetForm();
    form.elements.name.focus();
  });

  try {
    const voices = await api("/api/tts/voices");
    clear(kokoroSelect);
    const list = voices.kokoro.length ? voices.kokoro : [voices.default];
    for (const v of list) kokoroSelect.append(h("option", { value: v, selected: v === voices.default }, v + (v === voices.default ? " (default, soft)" : "")));
    kokoroSelect.append(h("option", { value: "af_heart+af_nicole" }, "af_heart+af_nicole (blend, softer)"));
  } catch (err) {
    console.debug(err);
  }
  await list.reset();
  const offKeys = register("Characters", [
    { keys: "n", label: "new character", action: () => main.querySelector("#char-new").click() },
  ]);

  return () => {
    offKeys();
    offMenu();
    stopRecording();
    cancelAnimationFrame(meterFrame);
    if (previewAudio) previewAudio.pause();
    if (audioCtx) audioCtx.close().catch(() => null);
  };
}
