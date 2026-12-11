// Pictures to show the AI - shared by chat and live talk. Attach, paste, drop or take a camera snapshot;
// every picture goes through POST /api/chat/images (malware-scanned, metadata stripped, stored in
// workspace/chat-images) before it can be sent. No innerHTML, no regex.
import { api, clear, h, toast } from "./core.js";

let visionPromise = null;

// Which models can see right now (cached for the page): { available, models, max_images, max_mb }
export function visionStatus(force = false) {
  if (!visionPromise || force) {
    visionPromise = api("/api/chat/vision").catch(() => ({ available: true, max_images: 6, max_mb: 20, models: {} }));
  }
  return visionPromise;
}

export function pictureTray(trayEl, { onChange = () => {}, compact = false } = {}) {
  let items = []; // { key, file, preview, status: uploading | ready | error, id, name, error, promise }
  const limits = { max: 6, maxMb: 20, available: true };
  visionStatus().then((info) => {
    limits.max = info.max_images || limits.max;
    limits.maxMb = info.max_mb || limits.maxMb;
    limits.available = info.available !== false;
  });

  function render() {
    clear(trayEl);
    trayEl.hidden = items.length === 0;
    for (const item of items) {
      const status = item.status === "uploading" ? h("span", { class: "nyx-attach-status" }, h("span", { class: "nyx-spinner" }), "scanning")
        : item.status === "error" ? h("span", { class: "nyx-attach-status is-bad", title: item.error }, "✗ ", item.error) : null;
      trayEl.append(h("div", { class: `nyx-attach ${compact ? "is-compact" : ""} ${item.status === "error" ? "is-error" : ""}`, title: item.name },
        h("img", { src: item.preview, alt: item.name }),
        status,
        h("button", { type: "button", class: "nyx-attach-remove", "aria-label": `remove ${item.name}`, onclick: () => remove(item.key) }, "✕")));
    }
    onChange(items);
  }

  async function upload(item) {
    const form = new FormData();
    form.append("files", item.file, item.file.name || "picture.png");
    try {
      const result = await api("/api/chat/images", { method: "POST", form }).catch((err) => (err.data && err.data.results ? err.data : Promise.reject(err)));
      const outcome = (result.results || [])[0];
      if (!outcome || outcome.status !== "stored") throw new Error((outcome && outcome.message) || "the picture was refused");
      Object.assign(item, { status: "ready", id: outcome.file_id, name: outcome.name, width: outcome.width, height: outcome.height });
    } catch (err) {
      Object.assign(item, { status: "error", error: err.message || String(err) });
    }
    if (items.includes(item)) render();
  }

  function add(list) {
    const files = Array.from(list || []).filter((file) => file && file.type && file.type.startsWith("image/"));
    if (!files.length) return 0;
    const room = limits.max - items.length;
    if (room <= 0) {
      toast(`at most ${limits.max} pictures at a time`, "warn");
      return 0;
    }
    if (files.length > room) toast(`only the first ${room} picture(s) were added (max ${limits.max})`, "warn");
    if (!limits.available) toast("no model that can see pictures is reachable right now - the reply will tell you why", "warn", 6000);
    for (const file of files.slice(0, room)) {
      const item = { key: `${Date.now()}-${Math.random()}`, file, preview: URL.createObjectURL(file), status: "uploading", name: file.name || "picture" };
      if (file.size > limits.maxMb * 1024 * 1024) Object.assign(item, { status: "error", error: `larger than ${limits.maxMb} MB` });
      else item.promise = upload(item);
      items.push(item);
    }
    render();
    return Math.min(files.length, room);
  }

  const release = (item) => {
    if (item && item.preview.startsWith("blob:")) URL.revokeObjectURL(item.preview);
  };

  // a picture that is already scanned + stored (e.g. a screenshot sent to chat): straight to "ready"
  function addReady(picture) {
    if (!picture || !picture.file_id || items.length >= limits.max || items.some((item) => item.id === picture.file_id)) return false;
    items.push({ key: `ready-${picture.file_id}`, file: null, preview: `/api/chat/images/${picture.file_id}?w=360`, status: "ready",
      id: picture.file_id, name: picture.name || "picture", width: picture.width, height: picture.height });
    render();
    return true;
  }

  function remove(key) {
    const item = items.find((entry) => entry.key === key);
    release(item);
    items = items.filter((entry) => entry.key !== key);
    render();
  }

  function clearAll() {
    for (const item of items) release(item);
    items = [];
    render();
  }

  // the server used these ids (e.g. live talk sent them with what you said): take them off the tray
  function forget(ids) {
    const used = new Set((ids || []).map(Number));
    for (const item of items) if (used.has(item.id)) release(item);
    items = items.filter((item) => !used.has(item.id));
    render();
  }

  async function settle() {
    const pending = items.filter((item) => item.status === "uploading").map((item) => item.promise);
    if (pending.length) await Promise.all(pending);
    return items.filter((item) => item.status === "ready").map((item) => item.id);
  }

  return {
    add, addReady, remove, forget, settle, clear: clearAll, limits,
    ready: () => items.filter((item) => item.status === "ready").map((item) => item.id),
    busy: () => items.some((item) => item.status === "uploading"),
    failed: () => items.some((item) => item.status === "error"),
    count: () => items.length,
  };
}

// Drag & drop pictures onto an element (with a highlight while dragging). Returns an unbind function.
export function wireDrop(zone, onFiles) {
  let depth = 0;
  const hasFiles = (event) => event.dataTransfer && Array.from(event.dataTransfer.types || []).includes("Files");
  const enter = (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    depth += 1;
    zone.classList.add("is-over");
  };
  const over = (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  };
  const leave = () => {
    depth = Math.max(0, depth - 1);
    if (!depth) zone.classList.remove("is-over");
  };
  const drop = (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    depth = 0;
    zone.classList.remove("is-over");
    onFiles(event.dataTransfer.files);
  };
  zone.addEventListener("dragenter", enter);
  zone.addEventListener("dragover", over);
  zone.addEventListener("dragleave", leave);
  zone.addEventListener("drop", drop);
  return () => {
    zone.removeEventListener("dragenter", enter);
    zone.removeEventListener("dragover", over);
    zone.removeEventListener("dragleave", leave);
    zone.removeEventListener("drop", drop);
  };
}

// Pasted pictures (Ctrl+V of a screenshot). The text part of a paste, if any, still goes into the field.
export function wirePaste(target, onFiles) {
  const handler = (event) => {
    const files = event.clipboardData ? Array.from(event.clipboardData.files || []) : [];
    if (files.some((file) => file.type.startsWith("image/"))) onFiles(files);
  };
  target.addEventListener("paste", handler);
  return () => target.removeEventListener("paste", handler);
}

// Camera snapshot: a live preview with capture / switch camera / cancel. Resolves a JPEG File or null.
export function cameraSnapshot() {
  return new Promise((resolve) => {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      toast("this browser cannot use the camera here (it needs HTTPS or localhost)", "warn");
      resolve(null);
      return;
    }
    let stream = null;
    let facing = "environment";
    let done = false;
    const video = h("video", { class: "nyx-camera-video", autoplay: true, playsinline: true, muted: true });
    video.muted = true; // the property (not just the attribute) is what lets autoplay start
    const note = h("p", { class: "nyx-camera-note" }, "starting the camera…");
    const capture = h("button", { type: "button", class: "nyx-btn nyx-btn-primary", disabled: true }, "capture");
    const flip = h("button", { type: "button", class: "nyx-btn" }, "switch camera");
    const cancel = h("button", { type: "button", class: "nyx-btn nyx-btn-ghost" }, "cancel");
    const box = h("div", { class: "nyx-camera", role: "dialog", "aria-modal": "true", "aria-label": "camera" },
      h("div", { class: "nyx-camera-frame" }, video, note),
      h("div", { class: "nyx-camera-bar" }, cancel, flip, capture),
      h("p", { class: "nyx-camera-hint" }, "Space or Enter takes the picture · Esc cancels · the picture is scanned and its metadata removed before NYX sees it"));
    function stop() {
      if (stream) for (const track of stream.getTracks()) track.stop();
      stream = null;
    }
    function finish(file) {
      if (done) return;
      done = true;
      stop();
      document.removeEventListener("keydown", onKey, true);
      box.remove();
      resolve(file);
    }
    async function start() {
      stop();
      capture.disabled = true;
      try {
        stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: facing, width: { ideal: 1920 }, height: { ideal: 1080 } }, audio: false });
        if (done) {
          stop();
          return;
        }
        video.srcObject = stream;
        // only offer "capture" once a real frame is on screen (a click right after start would grab black)
        video.addEventListener("playing", () => requestAnimationFrame(() => {
          if (stream && video.videoWidth) {
            note.hidden = true;
            capture.disabled = false;
          }
        }), { once: true });
      } catch (err) {
        note.hidden = false;
        note.textContent = err && err.name === "NotAllowedError" ? "camera permission was denied" : `camera unavailable: ${err.message || err}`;
      }
    }
    function snap() {
      if (!stream || !video.videoWidth || video.readyState < 2 || capture.disabled) return;
      const canvas = h("canvas", { width: String(video.videoWidth), height: String(video.videoHeight) });
      canvas.getContext("2d").drawImage(video, 0, 0);
      canvas.toBlob((blob) => {
        if (!blob) return;
        const stamp = new Date().toISOString().slice(0, 19).split(":").join("-");
        finish(new File([blob], `camera-${stamp}.jpg`, { type: "image/jpeg" }));
      }, "image/jpeg", 0.92);
    }
    function onKey(event) {
      if (event.key === "Escape") finish(null);
      else if (event.key === " " || event.key === "Enter") snap();
      else return;
      event.preventDefault();
      event.stopImmediatePropagation();
    }
    capture.addEventListener("click", snap);
    cancel.addEventListener("click", () => finish(null));
    flip.addEventListener("click", () => {
      facing = facing === "environment" ? "user" : "environment";
      start();
    });
    box.addEventListener("click", (event) => {
      if (event.target === box) finish(null);
    });
    document.addEventListener("keydown", onKey, true);
    document.body.append(box);
    capture.focus();
    start();
  });
}
