// Background picture picker for Word / PowerPoint: paint up to 4 candidates with FLUX (when the image model is
// installed) or attach your own picture (uploaded + malware-scanned into the workspace, or one already there).
// Resolves { token, prompt } (FLUX), { fileId, name, relPath } (attached) or null. No innerHTML, no regex.
import { JobStream, api, clear, errorToast, h, icon, modal } from "./core.js";
import { cursorParam, pager } from "./pager.js";
import { register } from "./shortcuts.js";

const STYLES = ["soft gradient", "abstract waves", "watercolor", "geometric", "minimal paper texture", "night sky", "misty landscape", "bokeh lights"];
let statusCache = null;

export async function fluxStatus(force = false) {
  if (!statusCache || force) {
    statusCache = api("/api/images/status").catch((err) => ({ available: false, detail: err.message || "image service unreachable" }));
  }
  return statusCache;
}

function tile(label) {
  return h("button", { type: "button", class: "nyx-pick-tile is-empty", disabled: true, "aria-label": label },
    h("span", { class: "nyx-pick-wait" }, h("span", { class: "nyx-spinner" }), label));
}

export function pickBackground({ kind = "pptx", seed = "" } = {}) {
  const aspect = kind === "pptx" ? "slide" : "page";
  let choice = null;
  let confirmed = false;
  let stream = null;
  let selectedTile = null;
  const tabs = h("div", { class: "flex gap-1 border-b border-line", role: "tablist" });
  const panes = h("div", { class: "pt-3" });

  // ------------------------------------------------------------ FLUX tab
  const prompt = h("textarea", { class: "nyx-textarea !min-h-[70px]", maxlength: "600", placeholder: "e.g. calm ocean waves at dusk, soft light", "aria-label": "What should the background show?" });
  prompt.value = seed;
  const chips = h("div", { class: "flex flex-wrap gap-1" }, STYLES.map((style) => h("button", {
    type: "button", class: "nyx-chip !text-[11px]",
    onclick: () => {
      prompt.value = prompt.value.trim() ? `${prompt.value.trim()}, ${style}` : style;
      prompt.focus();
    },
  }, style)));
  const count = h("select", { class: "nyx-select !w-auto", "aria-label": "how many pictures" }, [1, 2, 3, 4].map((n) => h("option", { value: String(n), selected: n === 4 }, `${n} picture${n > 1 ? "s" : ""}`)));
  const go = h("button", { type: "button", class: "nyx-btn nyx-btn-primary" }, icon("paint-palette", { size: 14, color: "06080c" }), " paint with FLUX");
  const fluxNote = h("p", { class: "text-[11.5px] text-mute" }, "checking the image model…");
  const progress = h("div", { class: "nyx-progress", hidden: true }, h("span", { style: { width: "3%" } }));
  const progressNote = h("p", { class: "text-[11.5px] text-dim", "aria-live": "polite" });
  const grid = h("div", { class: `nyx-pick-grid ${aspect === "slide" ? "is-slide" : "is-page"}`, role: "listbox", "aria-label": "generated pictures" });
  const fluxPane = h("div", { class: "space-y-2" }, prompt, chips, h("div", { class: "flex flex-wrap items-center gap-2" }, count, go, fluxNote), progress, progressNote, grid);

  function select(button, value) {
    if (selectedTile) selectedTile.classList.remove("is-selected");
    selectedTile = button;
    button.classList.add("is-selected");
    choice = value;
    useButton.disabled = false;
  }

  async function paint() {
    const text = prompt.value.trim();
    if (text.length < 3) {
      prompt.focus();
      return;
    }
    if (stream) stream.close();
    go.disabled = true;
    choice = null;
    useButton.disabled = true;
    const wanted = Number(count.value);
    clear(grid);
    const tiles = Array.from({ length: wanted }, (_, i) => tile(`painting ${i + 1}/${wanted}`));
    grid.append(...tiles);
    progress.hidden = false;
    progressNote.textContent = "queued…";
    try {
      const { job_id: jobId } = await api("/api/images/generate", { method: "POST", body: { prompt: text, count: wanted, aspect } });
      stream = new JobStream(jobId, {
        progress: (d) => {
          progress.firstChild.style.width = `${d.pct}%`;
          progressNote.textContent = d.note || "painting…";
        },
        image: (d) => {
          const button = tiles[d.index];
          if (!button) return;
          clear(button).append(h("img", { src: d.url, alt: `candidate ${d.index + 1}`, loading: "eager", decoding: "async" }));
          button.classList.remove("is-empty");
          button.disabled = false;
          button.setAttribute("role", "option");
          button.addEventListener("click", () => select(button, { token: d.token, prompt: text }));
          button.addEventListener("dblclick", () => {
            select(button, { token: d.token, prompt: text });
            useButton.click();
          });
          if (!choice) select(button, { token: d.token, prompt: text });
        },
        image_error: (d) => {
          progressNote.textContent = `stopped early: ${d.error}`;
        },
        error: (d) => {
          progressNote.textContent = `✗ ${(d && d.error) || "FLUX failed"}`;
          for (const button of tiles) if (button.classList.contains("is-empty")) button.remove();
        },
        end: () => {
          go.disabled = false;
          progress.hidden = true;
          for (const button of tiles) if (button.classList.contains("is-empty")) button.remove();
          if (!progressNote.textContent.startsWith("✗")) progressNote.textContent = grid.children.length ? "pick one (double-click to use it right away)" : "no picture came back";
        },
      });
    } catch (err) {
      go.disabled = false;
      progress.hidden = true;
      clear(grid);
      progressNote.textContent = `✗ ${err.message}`;
    }
  }
  go.addEventListener("click", paint);
  prompt.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      paint();
    }
  });

  // ---------------------------------------------------------- attach tab
  const file = h("input", { type: "file", accept: "image/png,image/jpeg,image/webp,image/gif,image/bmp", class: "hidden" });
  const upload = h("button", { type: "button", class: "nyx-btn" }, icon("upload", { size: 14 }), " attach a picture from this device");
  const uploadNote = h("p", { class: "text-[11.5px] text-mute" }, "It is uploaded to workspace/backgrounds and malware-scanned first. Only use pictures you have the rights to.");
  const library = h("div", { class: `nyx-pick-grid ${aspect === "slide" ? "is-slide" : "is-page"}`, role: "listbox", "aria-label": "your pictures" });
  const attachPane = h("div", { class: "space-y-2", hidden: true }, h("div", { class: "flex flex-wrap items-center gap-2" }, upload, file), uploadNote,
    h("div", { class: "nyx-section-title !mb-1" }, "pictures in your workspace"),
    h("div", { class: "max-h-[46vh] overflow-y-auto" }, library)); // scrolls by itself: the dialog's buttons stay in view
  upload.addEventListener("click", () => file.click());
  file.addEventListener("change", async () => {
    const picked = file.files && file.files[0];
    if (!picked) return;
    upload.disabled = true;
    uploadNote.textContent = `uploading + scanning ${picked.name}…`;
    try {
      await api("/api/files/mkdir", { method: "POST", body: { path: "backgrounds" } }).catch(() => null); // 409 = already there
      const form = new FormData();
      form.append("files", picked, picked.name);
      const result = await api("/api/files/upload?folder=backgrounds", { method: "POST", form }).catch((err) => err.data || Promise.reject(err));
      const outcome = (result.results || [])[0];
      if (!outcome || outcome.status !== "stored") throw new Error((outcome && outcome.message) || "upload refused");
      uploadNote.textContent = `✓ ${outcome.name} is clean`;
      dialogClose({ fileId: outcome.file_id, name: outcome.name, relPath: outcome.rel_path });
    } catch (err) {
      uploadNote.textContent = `✗ ${err.message}`;
    } finally {
      upload.disabled = false;
      file.value = "";
    }
  });
  let pictures = null;
  function loadLibrary() {
    if (pictures) return;
    pictures = pager({
      after: library,
      load: (cursor, signal) => api(`/api/office/recent?kind=image&limit=40${cursorParam(cursor)}`, { signal }),
      render: showPictures,
    });
    pictures.reset();
  }
  function showPictures(data, first) {
    if (first) clear(library);
    for (const item of data.files) {
      const button = h("button", { type: "button", class: "nyx-pick-tile", role: "option", title: item.rel_path },
        h("img", { src: `/api/files/preview?path=${encodeURIComponent(item.rel_path)}`, alt: item.name, loading: "lazy", decoding: "async" }),
        h("span", { class: "nyx-pick-name" }, item.name));
      const value = { fileId: item.id, name: item.name, relPath: item.rel_path };
      button.addEventListener("click", () => select(button, value));
      button.addEventListener("dblclick", () => {
        select(button, value);
        useButton.click();
      });
      library.append(button);
    }
    if (!library.childElementCount) library.append(h("p", { class: "text-[12px] text-mute" }, "no pictures yet - attach one above"));
  }

  // ---------------------------------------------------------------- tabs
  const paneFor = { flux: fluxPane, attach: attachPane };
  const tabButtons = {};
  function show(name) {
    for (const [key, pane] of Object.entries(paneFor)) {
      pane.hidden = key !== name;
      tabButtons[key].classList.toggle("is-active", key === name);
      tabButtons[key].setAttribute("aria-selected", String(key === name));
    }
    if (name === "attach") loadLibrary();
    else prompt.focus();
  }
  tabButtons.flux = h("button", { type: "button", class: "nyx-tab", role: "tab", onclick: () => show("flux") }, icon("paint-palette", { size: 13 }), " generate with FLUX");
  tabButtons.attach = h("button", { type: "button", class: "nyx-tab", role: "tab", onclick: () => show("attach") }, icon("attach", { size: 13 }), " attach image");
  tabs.append(tabButtons.flux, tabButtons.attach);
  panes.append(fluxPane, attachPane);

  const useButton = h("button", { type: "button", class: "nyx-btn nyx-btn-primary", disabled: true }, "use this picture");
  const body = h("div", { class: "space-y-2" }, tabs, panes,
    h("p", { class: "nyx-note !text-[11px]" }, "Generated pictures are AI-made and may be inaccurate or resemble existing works - review before you share. You are responsible for what you publish."));
  let dialogClose = () => {};
  const done = modal({ title: "background picture", body, width: "max-w-3xl", actions: [{ label: "cancel", value: null }] });
  const win = body.closest(".nyx-modal");
  const footer = win ? win.querySelector(".nyx-body > div:last-child") : null;
  if (footer) footer.append(useButton);
  // modal() resolves through its own buttons; "use" and uploads close it by clicking a hidden action
  const closer = footer ? footer.querySelector("button") : null;
  dialogClose = (value) => {
    if (!value) return;
    choice = value;
    confirmed = true;
    if (closer) closer.click();
  };
  useButton.addEventListener("click", () => dialogClose(choice));
  const unbind = register("Background picture", [
    { keys: "mod+enter", label: "paint with FLUX", allowInInput: true, inModal: true, action: () => paint() },
  ]);

  fluxStatus().then((status) => {
    if (status.available) {
      fluxNote.textContent = status.managed && !status.online ? "FLUX starts on first use (about a minute), then stays warm for a few minutes" : `model: ${status.model}`;
      show("flux");
    } else {
      go.disabled = true;
      prompt.disabled = true;
      count.disabled = true;
      tabButtons.flux.classList.add("opacity-50");
      tabButtons.flux.title = status.detail || "FLUX is not available";
      fluxNote.textContent = status.detail || "FLUX is not available - attach a picture instead.";
      fluxNote.className = "text-[11.5px] text-warn";
      show("attach");
    }
  });

  return done.then(() => {
    unbind();
    if (stream) stream.close();
    if (pictures) pictures.destroy();
    return confirmed ? choice : null; // cancel / Esc / backdrop never count as a choice
  });
}

// A wired "background picture" button for places that only need the choice.
export async function chooseBackground(kind, seed = "") {
  try {
    return await pickBackground({ kind, seed });
  } catch (err) {
    errorToast(err);
    return null;
  }
}
