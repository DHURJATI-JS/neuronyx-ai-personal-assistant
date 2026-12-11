// Screenshots: capture the app (the browser's own screen-capture prompt, this tab preselected) or receive a picture
// from elsewhere (the built-in browser's server-side captures), pick a region, annotate - crop, rectangle, arrow,
// pen, text, highlight, pixelate-to-redact - then save into the workspace (malware-scanned like any upload), copy,
// download, send to chat or ask the AI. Every annotation is a vector op re-rendered over the picture, so undo / redo
// are cheap; the export flattens everything and pixelated areas no longer contain the original pixels.
// No innerHTML, no regex.
import { api, confirmDialog, errorToast, h, promptDialog, toast } from "./core.js";

const TOOLS = [
  { id: "rect", glyph: "▭", name: "rectangle", key: "r" },
  { id: "arrow", glyph: "↗", name: "arrow", key: "a" },
  { id: "pen", glyph: "✎", name: "pen", key: "p" },
  { id: "text", glyph: "T", name: "text", key: "t" },
  { id: "highlight", glyph: "▬", name: "highlight", key: "h" },
  { id: "blur", glyph: "▦", name: "pixelate (redact)", key: "b" },
  { id: "crop", glyph: "⌗", name: "crop", key: "c" },
];
const COLORS = ["#f85149", "#e3b341", "#3fb950", "#3fb2ef", "#ffffff", "#111111"];
const WIDTHS = [2, 4, 8];
let busy = false;

function stamp() {
  return new Date().toISOString().slice(0, 19).split(":").join("-").split("T").join("_");
}

const fileName = () => `screenshot-${stamp()}.png`;

function canvasOf(width, height) {
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(width));
  canvas.height = Math.max(1, Math.round(height));
  return canvas;
}

async function toCanvas(source) {
  if (source instanceof HTMLCanvasElement) return source;
  let bitmap = source;
  if (typeof source === "string") source = await (await fetch(source, { credentials: "same-origin" })).blob();
  if (source instanceof Blob) bitmap = await createImageBitmap(source);
  const canvas = canvasOf(bitmap.width, bitmap.height);
  canvas.getContext("2d").drawImage(bitmap, 0, 0);
  if (bitmap.close) bitmap.close();
  return canvas;
}

// ---------------------------------------------------------------- capture
export async function captureApp() {
  if (!navigator.mediaDevices || !navigator.mediaDevices.getDisplayMedia) {
    throw new Error("this browser cannot capture the screen here (it needs HTTPS or localhost)");
  }
  const stream = await navigator.mediaDevices.getDisplayMedia({
    video: { displaySurface: "browser", frameRate: 5 },
    audio: false,
    preferCurrentTab: true,
    selfBrowserSurface: "include",
    surfaceSwitching: "exclude",
    monitorTypeSurfaces: "exclude",
  });
  try {
    const video = h("video", { muted: true, playsinline: true });
    video.muted = true;
    video.srcObject = stream;
    await video.play();
    await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
    const canvas = canvasOf(video.videoWidth, video.videoHeight);
    canvas.getContext("2d").drawImage(video, 0, 0);
    return canvas;
  } finally {
    for (const track of stream.getTracks()) track.stop();
  }
}

// --------------------------------------------------------- region picker
export function selectRegion(canvas) {
  return new Promise((resolve) => {
    const fit = Math.min((window.innerWidth * 0.96) / canvas.width, (window.innerHeight * 0.84) / canvas.height, 1);
    const view = canvasOf(canvas.width * fit, canvas.height * fit);
    view.getContext("2d").drawImage(canvas, 0, 0, view.width, view.height);
    const box = h("div", { class: "nyx-shot-box", hidden: true });
    const frame = h("div", { class: "nyx-shot-frame" }, view, box);
    const whole = h("button", { type: "button", class: "nyx-btn nyx-btn-primary" }, "use the whole screen");
    const cancel = h("button", { type: "button", class: "nyx-btn nyx-btn-ghost" }, "cancel");
    const overlay = h("div", { class: "nyx-shot-overlay", role: "dialog", "aria-modal": "true", "aria-label": "select an area" },
      h("p", { class: "nyx-shot-hint" }, "drag to select an area · Enter = the whole screen · Esc cancels"), frame,
      h("div", { class: "nyx-shot-bar" }, cancel, whole));
    let start = null;
    let done = false;
    function finish(result) {
      if (done) return;
      done = true;
      document.removeEventListener("keydown", onKey, true);
      overlay.remove();
      resolve(result);
    }
    function crop(x0, y0, x1, y1) {
      const left = Math.min(x0, x1) / fit;
      const top = Math.min(y0, y1) / fit;
      const out = canvasOf(Math.abs(x1 - x0) / fit, Math.abs(y1 - y0) / fit);
      out.getContext("2d").drawImage(canvas, left, top, out.width, out.height, 0, 0, out.width, out.height);
      return out;
    }
    function point(event) {
      const rect = view.getBoundingClientRect();
      return [Math.max(0, Math.min(view.width, event.clientX - rect.left)), Math.max(0, Math.min(view.height, event.clientY - rect.top))];
    }
    function onKey(event) {
      if (event.key === "Escape") finish(null);
      else if (event.key === "Enter") finish(canvas);
      else return;
      event.preventDefault();
      event.stopImmediatePropagation();
    }
    view.addEventListener("pointerdown", (event) => {
      start = point(event);
      view.setPointerCapture(event.pointerId);
    });
    view.addEventListener("pointermove", (event) => {
      if (!start) return;
      const [x, y] = point(event);
      Object.assign(box.style, { left: `${Math.min(x, start[0])}px`, top: `${Math.min(y, start[1])}px`, width: `${Math.abs(x - start[0])}px`, height: `${Math.abs(y - start[1])}px` });
      box.hidden = false;
    });
    view.addEventListener("pointerup", (event) => {
      if (!start) return;
      const [x, y] = point(event);
      const [x0, y0] = start;
      start = null;
      if (Math.abs(x - x0) < 8 || Math.abs(y - y0) < 8) {
        box.hidden = true;
        return;
      }
      finish(crop(x0, y0, x, y));
    });
    whole.addEventListener("click", () => finish(canvas));
    cancel.addEventListener("click", () => finish(null));
    document.addEventListener("keydown", onKey, true);
    document.body.append(overlay);
    whole.focus();
  });
}

// --------------------------------------------------------------- drawing
function norm(op) {
  return { x: Math.min(op.x0, op.x1), y: Math.min(op.y0, op.y1), w: Math.abs(op.x1 - op.x0), h: Math.abs(op.y1 - op.y0) };
}

function pixelate(ctx, op) {
  const r = norm(op);
  if (r.w < 2 || r.h < 2) return;
  const block = Math.max(10, Math.round(Math.max(r.w, r.h) / 16));
  const small = canvasOf(Math.max(1, r.w / block), Math.max(1, r.h / block));
  const sctx = small.getContext("2d");
  sctx.imageSmoothingEnabled = false;
  sctx.drawImage(ctx.canvas, r.x, r.y, r.w, r.h, 0, 0, small.width, small.height);
  ctx.save();
  ctx.imageSmoothingEnabled = false;
  ctx.drawImage(small, 0, 0, small.width, small.height, r.x, r.y, r.w, r.h);
  ctx.restore();
}

function drawOp(ctx, op) {
  ctx.save();
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  ctx.strokeStyle = op.color;
  ctx.fillStyle = op.color;
  ctx.lineWidth = op.width;
  if (op.type === "rect") {
    const r = norm(op);
    ctx.strokeRect(r.x, r.y, r.w, r.h);
  } else if (op.type === "highlight") {
    const r = norm(op);
    ctx.globalAlpha = 0.35;
    ctx.fillRect(r.x, r.y, r.w, r.h);
  } else if (op.type === "arrow") {
    const angle = Math.atan2(op.y1 - op.y0, op.x1 - op.x0);
    const head = op.width * 4 + 10;
    ctx.beginPath();
    ctx.moveTo(op.x0, op.y0);
    ctx.lineTo(op.x1, op.y1);
    ctx.lineTo(op.x1 - head * Math.cos(angle - 0.45), op.y1 - head * Math.sin(angle - 0.45));
    ctx.moveTo(op.x1, op.y1);
    ctx.lineTo(op.x1 - head * Math.cos(angle + 0.45), op.y1 - head * Math.sin(angle + 0.45));
    ctx.stroke();
  } else if (op.type === "pen" && op.points.length > 1) {
    ctx.beginPath();
    ctx.moveTo(op.points[0][0], op.points[0][1]);
    for (const [x, y] of op.points.slice(1)) ctx.lineTo(x, y);
    ctx.stroke();
  } else if (op.type === "text") {
    ctx.font = `bold ${op.size}px "JetBrains Mono", Consolas, ui-monospace, monospace`;
    ctx.textBaseline = "top";
    ctx.lineWidth = Math.max(3, op.size / 6);
    ctx.strokeStyle = op.color === "#111111" ? "#ffffff" : "#000000";
    ctx.strokeText(op.text, op.x, op.y);
    ctx.fillText(op.text, op.x, op.y);
  } else if (op.type === "blur") {
    pixelate(ctx, op);
  }
  ctx.restore();
}

function cropOf(ops) {
  const last = [...ops].reverse().find((op) => op.type === "crop");
  return last ? norm(last) : null;
}

// the final picture: every op flattened, then cropped
export function flatten(base, ops) {
  const work = canvasOf(base.width, base.height);
  const ctx = work.getContext("2d");
  ctx.drawImage(base, 0, 0);
  for (const op of ops) if (op.type !== "crop") drawOp(ctx, op);
  const crop = cropOf(ops);
  if (!crop || crop.w < 4 || crop.h < 4) return work;
  const out = canvasOf(crop.w, crop.h);
  out.getContext("2d").drawImage(work, crop.x, crop.y, crop.w, crop.h, 0, 0, crop.w, crop.h);
  return out;
}

const pngOf = (canvas) => new Promise((resolve, reject) => canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("could not encode the picture"))), "image/png"));

// --------------------------------------------------------------- actions
function go(url) {
  const link = h("a", { href: url, class: "hidden" });
  document.body.append(link);
  link.click();
  link.remove();
}

async function upload(endpoint, blob, folder = "") {
  if (folder) await api("/api/files/mkdir", { method: "POST", body: { path: folder } }).catch(() => null); // 409 = exists
  const form = new FormData();
  form.append("files", blob, fileName());
  const result = await api(endpoint, { method: "POST", form }).catch((err) => (err.data && err.data.results ? err.data : Promise.reject(err)));
  const outcome = (result.results || [])[0];
  if (!outcome || outcome.status !== "stored") throw new Error((outcome && outcome.message) || "the picture was refused");
  return outcome;
}

export async function saveToWorkspace(blob) {
  const outcome = await upload("/api/files/upload?folder=screenshots", blob, "screenshots");
  toast(`saved to workspace/${outcome.rel_path} (scanned)`, "ok", 4200);
  return outcome;
}

export async function copyPicture(blob) {
  if (!navigator.clipboard || !window.ClipboardItem || !window.isSecureContext) {
    throw new Error("copying pictures needs HTTPS or localhost - use download instead");
  }
  await navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
  toast("copied to the clipboard", "ok", 1800);
}

export function downloadPicture(blob) {
  const url = URL.createObjectURL(blob);
  const link = h("a", { href: url, download: fileName(), class: "hidden", "data-no-pjax": "" });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

// attach to a chat message (scanned + cleaned like every chat picture), optionally with a question ready to send
export async function sendToChat(blob, prompt = "") {
  const picture = await upload("/api/chat/images", blob);
  sessionStorage.setItem("chat:pending-pictures", JSON.stringify([{
    file_id: picture.file_id, name: picture.name, width: picture.width, height: picture.height,
  }]));
  go(prompt ? `/chat?prompt=${encodeURIComponent(prompt)}` : "/chat");
}

// ---------------------------------------------------------------- editor
export function openScreenshotEditor(source, { title = "screenshot", origin = "app" } = {}) {
  return new Promise((resolve) => {
    toCanvas(source).then((base) => run(base)).catch((err) => {
      errorToast(err, "screenshot");
      resolve(null);
    });

    function run(base) {
      const state = { tool: "rect", color: COLORS[0], width: WIDTHS[1], ops: [], undone: [], draft: null, saved: false };
      const stage = canvasOf(1, 1);
      const ctx = stage.getContext("2d");
      let scale = 1;
      const toolButtons = TOOLS.map((tool) => h("button", {
        type: "button", class: "nyx-shot-tool", title: `${tool.name} (${tool.key.toUpperCase()})`, "aria-label": tool.name, dataset: { tool: tool.id },
        onclick: () => setTool(tool.id),
      }, tool.glyph));
      const colorButtons = COLORS.map((color) => h("button", {
        type: "button", class: "nyx-shot-color", title: color, "aria-label": `colour ${color}`, style: { background: color },
        onclick: () => {
          state.color = color;
          refreshBar();
        },
      }));
      const widthButtons = WIDTHS.map((width) => h("button", {
        type: "button", class: "nyx-shot-width", title: `line ${width}px`, "aria-label": `line width ${width}`,
        onclick: () => {
          state.width = width;
          refreshBar();
        },
      }, h("span", { style: { height: `${width}px` } })));
      const undoButton = h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm", title: "undo (Ctrl+Z)", onclick: undo }, "↶ undo");
      const redoButton = h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm", title: "redo (Ctrl+Y)", onclick: redo }, "↷ redo");
      const size = h("span", { class: "nyx-shot-size" });
      const action = (label, fn, cls = "", leaves = false) => h("button", { type: "button", class: `nyx-btn nyx-btn-sm ${cls}`, onclick: () => act(fn, leaves) }, label);
      const box = h("div", { class: "nyx-shot-editor", role: "dialog", "aria-modal": "true", "aria-label": "screenshot editor", tabindex: "-1" },
        h("header", { class: "nyx-shot-head" },
          h("span", { class: "nyx-shot-title" }, title), h("span", { class: "nyx-badge" }, origin), size,
          h("span", { class: "ml-auto flex gap-1" }, undoButton, redoButton,
            h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm", title: "close (Esc)", onclick: () => close() }, "✕"))),
        h("div", { class: "nyx-shot-tools" }, toolButtons, h("span", { class: "nyx-shot-sep" }), colorButtons, h("span", { class: "nyx-shot-sep" }), widthButtons),
        h("div", { class: "nyx-shot-canvas" }, stage),
        h("footer", { class: "nyx-shot-actions" },
          action("save to workspace", saveToWorkspace, "nyx-btn-primary"),
          action("copy", copyPicture),
          action("download", downloadPicture),
          action("send to chat", (blob) => sendToChat(blob), "", true),
          action("ask the AI about it", (blob) => sendToChat(blob, "What's in this screenshot?"), "", true),
          h("span", { class: "nyx-shot-note" }, "pixelated areas are destroyed in the saved picture")));

      function fit() {
        const area = box.querySelector(".nyx-shot-canvas");
        const room = area.getBoundingClientRect();
        scale = Math.min((room.width - 16) / base.width, (room.height - 16) / base.height, 1);
        stage.width = Math.max(1, Math.round(base.width * scale));
        stage.height = Math.max(1, Math.round(base.height * scale));
        render();
      }

      function render() {
        const picture = canvasOf(base.width, base.height);
        const pctx = picture.getContext("2d");
        pctx.drawImage(base, 0, 0);
        const ops = state.draft ? [...state.ops, state.draft] : state.ops;
        for (const op of ops) if (op.type !== "crop") drawOp(pctx, op);
        ctx.clearRect(0, 0, stage.width, stage.height);
        ctx.drawImage(picture, 0, 0, stage.width, stage.height);
        const crop = cropOf(ops);
        if (crop) { // dim everything outside the crop
          ctx.save();
          ctx.fillStyle = "rgba(0, 0, 0, 0.55)";
          ctx.beginPath();
          ctx.rect(0, 0, stage.width, stage.height);
          ctx.rect(crop.x * scale, crop.y * scale, crop.w * scale, crop.h * scale);
          ctx.fill("evenodd");
          ctx.strokeStyle = "#3fb2ef";
          ctx.setLineDash([6, 4]);
          ctx.strokeRect(crop.x * scale, crop.y * scale, crop.w * scale, crop.h * scale);
          ctx.restore();
        }
        const out = crop || { w: base.width, h: base.height };
        size.textContent = `${Math.round(out.w)} × ${Math.round(out.h)}`;
        undoButton.disabled = !state.ops.length;
        redoButton.disabled = !state.undone.length;
      }

      function refreshBar() {
        for (const button of toolButtons) button.classList.toggle("is-active", button.dataset.tool === state.tool);
        colorButtons.forEach((button, i) => button.classList.toggle("is-active", COLORS[i] === state.color));
        widthButtons.forEach((button, i) => button.classList.toggle("is-active", WIDTHS[i] === state.width));
        stage.style.cursor = state.tool === "text" ? "text" : "crosshair";
      }

      function setTool(id) {
        state.tool = id;
        refreshBar();
      }

      function commit(op) {
        state.ops.push(op);
        state.undone = [];
        render();
      }

      function undo() {
        if (!state.ops.length) return;
        state.undone.push(state.ops.pop());
        render();
      }

      function redo() {
        if (!state.undone.length) return;
        state.ops.push(state.undone.pop());
        render();
      }

      function point(event) {
        const rect = stage.getBoundingClientRect();
        return [(event.clientX - rect.left) / scale, (event.clientY - rect.top) / scale];
      }

      stage.addEventListener("pointerdown", async (event) => {
        const [x, y] = point(event);
        if (state.tool === "text") {
          const text = await promptDialog({ title: "add text", label: "text", value: "" });
          if (text && text.trim()) commit({ type: "text", x, y, text: text.trim().slice(0, 200), color: state.color, size: Math.round(14 + state.width * 3), width: state.width });
          return;
        }
        stage.setPointerCapture(event.pointerId);
        state.draft = state.tool === "pen"
          ? { type: "pen", points: [[x, y]], color: state.color, width: state.width }
          : { type: state.tool, x0: x, y0: y, x1: x, y1: y, color: state.color, width: state.width };
      });
      stage.addEventListener("pointermove", (event) => {
        if (!state.draft) return;
        const [x, y] = point(event);
        if (state.draft.type === "pen") state.draft.points.push([x, y]);
        else Object.assign(state.draft, { x1: x, y1: y });
        render();
      });
      stage.addEventListener("pointerup", () => {
        const op = state.draft;
        state.draft = null;
        if (!op) return;
        const tiny = op.type === "pen" ? op.points.length < 2 : Math.abs(op.x1 - op.x0) < 3 && Math.abs(op.y1 - op.y0) < 3;
        if (tiny) render();
        else commit(op);
      });

      async function act(fn, leaves = false) {
        try {
          const blob = await pngOf(flatten(base, state.ops));
          await fn(blob);
          state.saved = true;
          if (leaves) close(true); // sending to chat navigates away: the editor goes with it
        } catch (err) {
          errorToast(err, "screenshot");
        }
      }

      async function close(force = false) {
        if (!force && state.ops.length && !state.saved
          && !(await confirmDialog({ title: "discard the screenshot?", text: "Your annotations have not been saved, copied or sent.", confirm: "discard", danger: true }))) return;
        document.removeEventListener("keydown", onKey, true);
        window.removeEventListener("resize", fit);
        box.remove();
        busy = false;
        resolve(true);
      }

      function onKey(event) {
        if (document.querySelector(".nyx-backdrop")) return; // the text prompt / confirm dialog has the keyboard
        const mod = event.ctrlKey || event.metaKey;
        const key = event.key.toLowerCase();
        let handled = true;
        if (event.key === "Escape") close();
        else if (mod && key === "z" && !event.shiftKey) undo();
        else if (mod && (key === "y" || (key === "z" && event.shiftKey))) redo();
        else if (mod && key === "s") act(saveToWorkspace);
        else if (mod && key === "c") act(copyPicture);
        else if (!mod && !event.altKey) {
          const tool = TOOLS.find((t) => t.key === key);
          if (tool) setTool(tool.id);
          else handled = false;
        } else handled = false;
        if (handled) {
          event.preventDefault();
          event.stopImmediatePropagation();
        }
      }

      busy = true;
      document.addEventListener("keydown", onKey, true);
      window.addEventListener("resize", fit);
      document.body.append(box);
      refreshBar();
      requestAnimationFrame(fit);
      box.focus();
    }
  });
}

// the whole flow for the app: capture -> pick an area -> editor
export async function startAppScreenshot() {
  if (busy) return;
  busy = true;
  try {
    const shot = await captureApp();
    const area = await selectRegion(shot);
    if (!area) return;
    busy = false;
    await openScreenshotEditor(area, { title: document.title || "NEURONYX", origin: `app: ${location.pathname}` });
  } catch (err) {
    if (err && (err.name === "NotAllowedError" || err.name === "AbortError")) toast("screenshot cancelled", "info", 1600);
    else errorToast(err, "screenshot");
  } finally {
    if (!document.querySelector(".nyx-shot-editor")) busy = false;
  }
}

export function screenshotBusy() {
  return busy;
}
