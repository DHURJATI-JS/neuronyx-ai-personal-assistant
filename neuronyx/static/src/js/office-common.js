// Shared pieces of the Word / Excel / PowerPoint apps: file list (+ right-click menu), versions panel, AI edit +
// generate jobs, the design dialog (themes, colours, FLUX / attached background pictures) and fullscreen.
import { JobStream, api, clear, confirmDialog, copyText, errorToast, fmtBytes, fmtRelative, h, icon, modal, onLeave, promptDialog, toast } from "./core.js";
import { contextMenu } from "./contextmenu.js";
import { fluxStatus, pickBackground } from "./image-picker.js";
import { cursorParam, pager } from "./pager.js";

export const APP = { docx: "word", xlsx: "excel", csv: "excel", pptx: "slides" };
export const KIND_LABEL = { docx: "Word document", xlsx: "spreadsheet", csv: "CSV table", pptx: "presentation" };
const COLOR_ICON = { docx: "microsoft-word-2019", xlsx: "microsoft-excel-2019", pptx: "microsoft-powerpoint-2019" };

export function kindIcon(kind, size = 16) {
  if (COLOR_ICON[kind]) return icon(COLOR_ICON[kind], { size, style: "color" });
  if (kind === "csv") return icon("table", { size, color: "3fb950" });
  if (kind === "image") return icon("image", { size, color: "a78bfa" });
  if (kind === "dir") return icon("opened-folder", { size, color: "e3b341" });
  return icon("file", { size, color: "8b98a8" });
}

// Navigate through the PJAX router (keeps the media player alive).
export function go(url) {
  const link = h("a", { href: url, hidden: true });
  document.body.append(link);
  link.click();
  link.remove();
}

// The documents of one app, last edited first: a pager (reset() loads it, refresh() after a change).
export function fileList(listEl, kind, currentId) {
  return pager({
    after: listEl,
    load: (cursor, signal) => api(`/api/office/recent?kind=${kind}&limit=50${cursorParam(cursor)}`, { signal }),
    render: (data, first) => {
      if (first) clear(listEl);
      for (const file of data.files) {
        const active = file.id === currentId;
        listEl.append(h("li", { dataset: { fileId: String(file.id), relPath: file.rel_path, name: file.name, kind: file.kind } }, h("a", {
          href: `/office/${APP[file.kind]}/${file.id}`,
          class: `flex items-center gap-2 px-2 py-1.5 no-underline ${active ? "bg-panel3 text-arch2" : "text-dim hover:bg-panel2 hover:text-fg"}`,
          title: file.rel_path,
        }, kindIcon(file.kind, 14), h("span", { class: "min-w-0 flex-1 truncate" }, file.name),
          h("span", { class: "text-[10px] text-mute" }, fmtRelative(file.updated_at)))));
      }
      if (!listEl.childElementCount) listEl.append(h("li", { class: "p-2 text-mute" }, `no ${KIND_LABEL[kind]}s yet`));
    },
  });
}

export function wireNew(button, kind) {
  button.addEventListener("click", async () => {
    const name = await promptDialog({ title: `new ${KIND_LABEL[kind]}`, label: "file name", value: kind === "docx" ? "Untitled document" : kind === "xlsx" ? "Untitled sheet" : "Untitled deck" });
    if (!name) return;
    try {
      const result = await api("/api/office/new", { method: "POST", body: { kind, filename: name } });
      toast(`created ${result.file.name}`, "ok");
      go(result.link);
    } catch (err) {
      errorToast(err, "create failed");
    }
  });
}

export function setHeader(main, file) {
  main.querySelector("#file-name").textContent = file ? file.rel_path : "";
  const badge = main.querySelector("#file-version");
  const download = main.querySelector("#file-download");
  if (!file) {
    badge.hidden = true;
    download.hidden = true;
    return;
  }
  badge.hidden = false;
  badge.textContent = `v${file.versions}`;
  badge.className = `nyx-badge ${file.ai_access ? "nyx-badge-arch" : "nyx-badge-warn"}`;
  badge.title = file.ai_access ? "scanned clean" : "the AI cannot open this file (scan status: " + file.scan_status + ")";
  download.hidden = false;
  download.href = `/api/office/files/${file.id}/download`;
}

function versionRow(file, v, onRestored) {
  const current = v.version === file.versions;
  const restore = current ? null : h("button", {
    class: "nyx-btn nyx-btn-ghost nyx-btn-sm !px-1.5", type: "button", title: `restore v${v.version}`,
    onclick: async () => {
      if (!(await confirmDialog({ title: `restore v${v.version}`, text: `Restore version ${v.version}? It is saved as a new version, so nothing is lost.`, confirm: "restore" }))) return;
      try {
        await api(`/api/office/files/${file.id}/versions/${v.version}/restore`, { method: "POST" });
        toast(`restored v${v.version}`, "ok");
        onRestored(file);
      } catch (err) {
        errorToast(err, "restore failed");
      }
    },
  }, icon("restore-page", { size: 13 }));
  const authorCls = v.author === "ai" ? "nyx-badge-arch" : v.author === "restore" ? "nyx-badge-warn" : "";
  return h("li", { class: `flex items-start gap-2 border-l-2 pl-2 ${current ? "border-arch" : "border-line2"}` },
    h("div", { class: "min-w-0 flex-1" },
      h("div", { class: "flex items-center gap-1.5" }, h("strong", { class: current ? "text-arch2" : "text-fg" }, `v${v.version}`),
        h("span", { class: `nyx-badge ${authorCls}` }, v.author), h("span", { class: "text-[10.5px] text-mute" }, fmtRelative(v.created_at))),
      h("div", { class: "truncate text-[11px] text-dim", title: v.note }, v.note || "—"),
      h("div", { class: "text-[10px] text-mute" }, fmtBytes(v.size))),
    h("a", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm !px-1.5", href: `/api/office/files/${file.id}/versions/${v.version}/download`, download: "", "data-no-pjax": "", title: `download v${v.version}` }, icon("download", { size: 13 })),
    restore);
}

// The versions panel. show() takes the answer of GET /api/office/files/{id}: the newest versions come with it.
export function versionList(listEl, onRestored) {
  let file = null;
  let newest = null;
  const list = pager({
    after: listEl,
    auto: false, // another card sits below: the list grows only when asked to
    label: "older versions",
    load: (cursor, signal) => (cursor ? api(`/api/office/files/${file.id}/versions?limit=50${cursorParam(cursor)}`, { signal }) : newest),
    render: (data, first) => {
      if (first) clear(listEl);
      for (const v of data.versions) listEl.append(versionRow(file, v, onRestored));
      if (!listEl.childElementCount) listEl.append(h("li", { class: "text-mute" }, "no versions yet"));
    },
  });
  return {
    show(result) {
      const sameFile = !!file && file.id === result.file.id;
      file = result.file;
      newest = { versions: result.versions, next_cursor: result.versions_next_cursor };
      return sameFile ? list.refresh() : list.reset();
    },
  };
}

function statusLine(box, text, cls = "text-dim") {
  const line = h("div", { class: cls }, text);
  box.append(line);
  return line;
}

export function wireAiForm(main, getFile, onDone) {
  const form = main.querySelector("#ai-form");
  const input = main.querySelector("#ai-instruction");
  const button = main.querySelector("#ai-go");
  const status = main.querySelector("#ai-status");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const file = getFile();
    const instruction = input.value.trim();
    if (!file || !instruction) return;
    button.disabled = true;
    clear(status);
    const line = statusLine(status, "queued…");
    const bar = h("div", { class: "nyx-progress" }, h("span", { style: { width: "4%" } }));
    status.append(bar);
    try {
      const { job_id: jobId } = await api(`/api/office/files/${file.id}/modify`, { method: "POST", body: { instruction } });
      new JobStream(jobId, {
        progress: (d) => {
          line.textContent = d.note || "working…";
          bar.firstChild.style.width = `${d.pct}%`;
        },
        result: (r) => {
          clear(status);
          statusLine(status, `✓ v${r.version} — ${r.summary || "changes applied"}`, "text-ok");
          for (const change of (r.changes || []).slice(0, 12)) statusLine(status, `· ${change}`);
          input.value = "";
          toast(`AI edit saved as v${r.version}`, "ok");
          onDone();
        },
        error: (d) => {
          clear(status);
          statusLine(status, `✗ ${(d && d.error) || "edit failed"}`, "text-bad");
        },
        end: () => {
          button.disabled = false;
        },
      });
    } catch (err) {
      clear(status);
      statusLine(status, `✗ ${err.message}`, "text-bad");
      button.disabled = false;
    }
  });
}

export function enableAi(main, file) {
  const button = main.querySelector("#ai-go");
  button.disabled = !file || !file.ai_access;
  button.title = file && !file.ai_access ? "the AI only opens files that were scanned clean (or released by you)" : "";
}

export function followGeneration(container, jobId, title) {
  const line = h("div", { class: "text-dim" }, `${title}: queued…`);
  const bar = h("div", { class: "nyx-progress" }, h("span", { style: { width: "4%" } }));
  const box = h("div", { class: "nyx-card space-y-1" }, line, bar);
  container.prepend(box);
  new JobStream(jobId, {
    progress: (d) => {
      line.textContent = `${title}: ${d.note || "working"}`;
      bar.firstChild.style.width = `${d.pct}%`;
    },
    result: (r) => {
      bar.firstChild.style.width = "100%";
      line.replaceChildren(h("span", { class: "text-ok" }, "✓ "), h("a", { href: r.link }, r.rel_path || r.title));
      toast(`created ${r.rel_path}`, "ok");
    },
    error: (d) => {
      line.replaceChildren(h("span", { class: "text-bad" }, `✗ ${title}: ${(d && d.error) || "failed"}`));
    },
  });
}

export function wireGenerate(main, kind, container) {
  const form = main.querySelector("#gen-form");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const data = new FormData(form);
    const request = String(data.get("request") || "").trim();
    const chosen = String(data.get("kind") || kind);
    if (request.length < 3) return;
    const body = { kind: chosen, request };
    if (data.get("slides")) body.slides = Number(data.get("slides"));
    if (data.get("filename")) body.filename = String(data.get("filename"));
    try {
      const { job_id: jobId } = await api("/api/office/generate", { method: "POST", body });
      followGeneration(container, jobId, KIND_LABEL[chosen]);
      form.querySelector("textarea").value = "";
    } catch (err) {
      errorToast(err, "generate failed");
    }
  });
}

export async function loadSuggestions(box, textarea) {
  try {
    const data = await api("/api/suggestions?context=doc&limit=4");
    clear(box);
    for (const item of data.items) {
      box.append(h("button", { type: "button", class: `nyx-chip !text-[11px] ${item.source === "memory" ? "is-memory" : ""}`, title: item.text,
        onclick: () => {
          textarea.value = item.prompt;
          textarea.focus();
        } }, icon(item.source === "memory" ? "brain" : "idea", { size: 12, color: item.source === "memory" ? "3fb2ef" : "8b98a8" }),
        h("span", { class: "truncate" }, item.text)));
    }
    const memory = data.items.find((item) => item.source === "memory");
    if (memory && !textarea.value) textarea.placeholder = memory.placeholder;
  } catch (err) {
    console.debug(err);
  }
}


// ----------------------------------------------------------- file list menu
export function fileListMenu(listEl, kind, { currentId = null, reload = null } = {}) {
  const off = contextMenu(listEl, "li[data-file-id]", (li) => {
    const id = Number(li.dataset.fileId);
    const rel = li.dataset.relPath;
    const href = `/office/${APP[li.dataset.kind] || APP[kind]}/${id}`;
    const refresh = async () => {
      if (reload) await reload();
    };
    return [
      { label: "open", icon: "opened-folder", href },
      { label: "open in a new tab", icon: "external-link", href, newTab: true },
      { label: "download", icon: "download", href: `/api/office/files/${id}/download` },
      { label: "copy link", icon: "link", action: () => copyText(new URL(href, location.href).href) },
      "-",
      { label: "rename…", icon: "edit", hint: "f2", action: async () => {
        const name = await promptDialog({ title: "rename", label: "new name", value: li.dataset.name });
        if (!name || name === li.dataset.name) return;
        await api("/api/files/rename", { method: "POST", body: { path: rel, new_name: name } });
        toast("renamed", "ok");
        await refresh();
      } },
      { label: "move to the recycle bin", icon: "trash", danger: true, hint: "delete", action: async () => {
        if (!(await confirmDialog({ title: "delete", text: `Move ${li.dataset.name} to the recycle bin? You can restore it from there.`, confirm: "move to bin", danger: true }))) return;
        await api("/api/files/delete", { method: "POST", body: { path: rel } });
        toast("moved to the recycle bin", "ok");
        if (id === currentId) go(`/office/${APP[kind]}`);
        else await refresh();
      } },
    ];
  }, { title: (li) => li.dataset.name });
  onLeave(off);
  return off;
}

// --------------------------------------------------------------- fullscreen
export function fullscreenToggle(target, { onChange = null } = {}) {
  const handler = () => {
    const active = document.fullscreenElement === target;
    target.classList.toggle("is-fullscreen", active);
    if (onChange) onChange(active);
  };
  document.addEventListener("fullscreenchange", handler);
  onLeave(() => {
    document.removeEventListener("fullscreenchange", handler);
    if (document.fullscreenElement) document.exitFullscreen().catch(() => null);
  });
  return async () => {
    try {
      if (document.fullscreenElement === target) await document.exitFullscreen();
      else await target.requestFullscreen({ navigationUI: "hide" });
    } catch (err) {
      toast(`fullscreen is not available here: ${err.message || err}`, "warn");
    }
  };
}

// ------------------------------------------------------------------ design
const VARS = {
  pptx: ["bg", "panel", "accent", "accent2", "ink", "body", "dim", "mute", "line"],
  docx: ["bg", "panel", "ink", "body", "accent", "dim", "line", "code_fill", "header_fill", "code_ink"],
};
let themesPromise = null;

export function loadThemes() {
  if (!themesPromise) themesPromise = api("/api/office/themes").catch((err) => {
    themesPromise = null;
    throw err;
  });
  return themesPromise;
}

// Paint a preview element (slide cards / Word paper) with a document's appearance through CSS variables.
export function applyAppearance(el, look, kind) {
  if (!el || !VARS[kind]) return;
  const prefix = kind === "pptx" ? "--sl-" : "--doc-";
  const palette = (look && look.palette) || {};
  for (const name of VARS[kind]) {
    const prop = prefix + name.replace("_", "-");
    if (palette[name]) el.style.setProperty(prop, palette[name]);
    else el.style.removeProperty(prop);
  }
  const url = look && look.image ? look.image_url : null;
  el.classList.toggle("has-bg-image", !!url);
  el.classList.toggle("bg-title-only", !!(url && look.scope === "title"));
  el.classList.toggle("is-dark-design", !!(look && look.dark));
  if (url) {
    el.style.setProperty(`${prefix}image`, `url("${url}")`);
    el.style.setProperty(`${prefix}fade`, String(look.fade));
  } else {
    el.style.removeProperty(`${prefix}image`);
    el.style.removeProperty(`${prefix}fade`);
  }
}

function hexToRgb(hex) {
  const clean = String(hex || "").replace("#", "");
  return [0, 2, 4].map((i) => parseInt(clean.slice(i, i + 2), 16) || 0);
}

function luminance(hex) {
  const [r, g, b] = hexToRgb(hex).map((v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function mixHex(a, b, t) {
  const x = hexToRgb(a);
  const y = hexToRgb(b);
  return `#${x.map((v, i) => Math.round(v * (1 - t) + y[i] * t).toString(16).padStart(2, "0")).join("")}`;
}

// client-side approximation of the server palette, for the live preview only
function previewPalette(theme, background, accent) {
  const palette = { ...theme.palette };
  let dark = theme.dark;
  if (background) {
    const lum = luminance(background);
    dark = (1.05) / (lum + 0.05) >= (lum + 0.05) / (luminance("#111111") + 0.05);
    Object.assign(palette, dark
      ? { ink: "#f1f5f9", body: "#dce3eb", dim: "#a3afbd", mute: "#738091", panel: mixHex(background, "#ffffff", 0.08), line: mixHex(background, "#ffffff", 0.18) }
      : { ink: "#141b24", body: "#1f2a37", dim: "#4b5868", mute: "#7b8794", panel: mixHex(background, "#000000", 0.05), line: mixHex(background, "#000000", 0.14) });
    palette.bg = background;
    delete palette.code_fill;
    delete palette.header_fill;
    delete palette.code_ink;
  }
  if (accent) {
    palette.accent = accent;
    palette.accent2 = mixHex(accent, dark ? "#ffffff" : "#000000", 0.3);
  }
  palette.code_fill = palette.code_fill || palette.panel;
  palette.header_fill = palette.header_fill || mixHex(palette.accent, palette.bg, 0.8);
  palette.code_ink = palette.code_ink || (dark ? palette.accent2 : mixHex(palette.accent, "#000000", 0.3));
  return { palette, dark };
}

function sampleSlide() {
  return h("div", { class: "nyx-slide is-title nyx-design-sample" },
    h("div", { class: "nyx-slide-kicker" }, "NEURONYX // DECK"),
    h("div", { class: "nyx-slide-title" }, "Your title here"),
    h("ul", { class: "nyx-slide-body" }, h("li", {}, "a subtitle line")));
}

function samplePage() {
  return h("article", { class: "nyx-paper nyx-md nyx-design-sample" },
    h("h1", {}, "Document title"), h("p", {}, "Body text reads like this. "),
    h("h2", {}, "A heading"), h("p", {}, "More text with ", h("code", {}, "inline code"), "."),
    h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Item"), h("th", {}, "Value"))), h("tbody", {}, h("tr", {}, h("td", {}, "alpha"), h("td", {}, "1")))));
}

export async function openDesign({ kind, file, look, onSaved }) {
  let catalog;
  try {
    catalog = await loadThemes();
  } catch (err) {
    errorToast(err, "themes unavailable");
    return;
  }
  const flux = await fluxStatus();
  const themes = catalog.themes;
  const state = {
    theme: look.theme, background: look.background, accent: look.accent, fade: look.fade, scope: look.scope || "all",
    picture: null, removePicture: false, pictureUrl: look.image ? look.image_url : null,
  };
  const sample = kind === "pptx" ? sampleSlide() : samplePage();
  const swatches = h("div", { class: "nyx-swatches", role: "radiogroup", "aria-label": "theme" });
  const bgInput = h("input", { type: "color", class: "nyx-color", "aria-label": "background colour" });
  const accentInput = h("input", { type: "color", class: "nyx-color", "aria-label": "accent colour" });
  const bgReset = h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm" }, "theme colour");
  const accentReset = h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm" }, "theme colour");
  const strength = h("input", { type: "range", min: "10", max: "100", step: "5", class: "w-full", "aria-label": "picture strength" });
  const strengthLabel = h("span", { class: "text-[11px] text-dim" });
  const scope = h("select", { class: "nyx-select !w-auto", "aria-label": "picture on" },
    h("option", { value: "all" }, "every slide"), h("option", { value: "title" }, "the title slide only"));
  const thumb = h("div", { class: `nyx-design-thumb ${kind === "pptx" ? "aspect-video" : "aspect-[3/4]"}` });
  const pictureNote = h("p", { class: "text-[11px] text-mute" });
  const fluxButton = h("button", { type: "button", class: "nyx-btn nyx-btn-sm", disabled: !flux.available, title: flux.available ? "paint up to 4 pictures with FLUX" : (flux.detail || "FLUX is not available") },
    icon("paint-palette", { size: 13 }), " generate with FLUX");
  const attachButton = h("button", { type: "button", class: "nyx-btn nyx-btn-sm" }, icon("attach", { size: 13 }), " attach image");
  const removeButton = h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm" }, icon("trash", { size: 13 }), " remove picture");

  function current() {
    const theme = themes.find((t) => t.name === state.theme) || themes[0];
    return previewPalette(theme, state.background, state.accent);
  }

  function render() {
    const { palette, dark } = current();
    const pictureUrl = state.removePicture ? null : state.pictureUrl;
    applyAppearance(sample, { palette, dark, image: !!pictureUrl, image_url: pictureUrl, fade: state.fade, scope: state.scope }, kind);
    for (const button of swatches.children) {
      const on = button.dataset.theme === state.theme;
      button.classList.toggle("is-active", on);
      button.setAttribute("aria-checked", String(on));
    }
    bgInput.value = palette.bg;
    accentInput.value = palette.accent;
    bgReset.disabled = !state.background;
    accentReset.disabled = !state.accent;
    strength.value = String(Math.round((1 - state.fade) * 100));
    strengthLabel.textContent = `picture strength ${strength.value}%`;
    strength.disabled = !pictureUrl;
    scope.value = state.scope;
    scope.disabled = !pictureUrl;
    removeButton.disabled = !pictureUrl;
    clear(thumb);
    if (pictureUrl) thumb.append(h("img", { src: pictureUrl, alt: "background picture" }));
    else thumb.append(h("span", { class: "text-[11px] text-mute" }, "no picture"));
    pictureNote.textContent = state.picture && state.picture.prompt ? `FLUX: ${state.picture.prompt}`
      : state.picture && state.picture.name ? `attached: ${state.picture.name}`
        : look.image && !state.removePicture ? (look.prompt ? `FLUX: ${look.prompt}` : "your picture") : flux.available ? "" : "FLUX is not installed - you can still attach your own picture.";
  }

  for (const theme of themes) {
    const p = theme.palette;
    swatches.append(h("button", {
      type: "button", class: "nyx-swatch", role: "radio", dataset: { theme: theme.name }, title: theme.label,
      style: { background: `linear-gradient(135deg, ${p.bg} 0 58%, ${p.panel} 58% 72%, ${p.accent} 72% 86%, ${p.accent2} 86%)`, color: p.ink },
      onclick: () => {
        state.theme = theme.name;
        state.background = null;
        state.accent = null;
        render();
      },
    }, h("span", { class: "nyx-swatch-label" }, theme.label)));
  }
  bgInput.addEventListener("input", () => {
    state.background = bgInput.value;
    render();
  });
  accentInput.addEventListener("input", () => {
    state.accent = accentInput.value;
    render();
  });
  bgReset.addEventListener("click", () => {
    state.background = null;
    render();
  });
  accentReset.addEventListener("click", () => {
    state.accent = null;
    render();
  });
  strength.addEventListener("input", () => {
    state.fade = Math.min(0.9, Math.max(0, 1 - Number(strength.value) / 100));
    render();
  });
  scope.addEventListener("change", () => {
    state.scope = scope.value;
    render();
  });
  const choose = async () => {
    const picked = await pickBackground({ kind, seed: look.prompt || "" });
    if (!picked) return;
    state.picture = picked;
    state.removePicture = false;
    state.pictureUrl = picked.token ? `/api/images/${picked.token.replace(":", "/")}` : `/api/files/preview?path=${encodeURIComponent(picked.relPath || "")}`;
    render();
  };
  fluxButton.addEventListener("click", choose);
  attachButton.addEventListener("click", choose);
  removeButton.addEventListener("click", () => {
    state.picture = null;
    state.removePicture = true;
    render();
  });

  const body = h("div", { class: "grid gap-4 md:grid-cols-[minmax(0,1fr)_260px]" },
    h("div", { class: "space-y-3" },
      h("div", {}, h("div", { class: "nyx-section-title !mb-1.5" }, "theme"), swatches),
      h("div", { class: "grid grid-cols-2 gap-3" },
        h("label", { class: "block" }, h("span", { class: "nyx-label" }, "background colour"), h("span", { class: "flex items-center gap-2" }, bgInput, bgReset)),
        h("label", { class: "block" }, h("span", { class: "nyx-label" }, "accent colour"), h("span", { class: "flex items-center gap-2" }, accentInput, accentReset))),
      h("div", { class: "space-y-1.5" }, h("div", { class: "nyx-section-title !mb-1" }, "background picture"),
        h("div", { class: "flex flex-wrap gap-1.5" }, fluxButton, attachButton, removeButton), pictureNote,
        h("div", { class: "flex items-center gap-2" }, strength, strengthLabel),
        kind === "pptx" ? h("label", { class: "flex items-center gap-2 text-[12px] text-dim" }, "show the picture on", scope) : null)),
    h("div", { class: "space-y-2" }, h("div", { class: "nyx-section-title !mb-1" }, "preview"), sample, thumb));
  render();
  const wanted = await modal({ title: `design · ${file.name}`, body, width: "max-w-4xl", actions: [
    { label: "cancel", value: null },
    { label: "apply design", cls: "nyx-btn-primary", value: () => true },
  ] });
  if (!wanted) return;
  const payload = { expect_version: file.versions };
  if (state.theme !== look.theme) payload.theme = state.theme;
  if ((state.background || "") !== (look.background || "")) payload.background = state.background || "";
  if ((state.accent || "") !== (look.accent || "")) payload.accent = state.accent || "";
  if (Math.abs(state.fade - look.fade) > 0.001) payload.fade = state.fade;
  if (kind === "pptx" && state.scope !== (look.scope || "all")) payload.scope = state.scope;
  if (state.picture && state.picture.token) {
    payload.image_token = state.picture.token;
    payload.prompt = state.picture.prompt;
  } else if (state.picture && state.picture.fileId) {
    payload.image_file_id = state.picture.fileId;
  } else if (state.removePicture && look.image) {
    payload.remove_image = true;
  }
  if (Object.keys(payload).length === 1) {
    toast("nothing changed", "info");
    return;
  }
  try {
    const result = await api(`/api/office/files/${file.id}/appearance`, { method: "POST", body: payload });
    toast(`design saved as v${result.version}`, "ok");
    if (onSaved) await onSaved(result);
  } catch (err) {
    errorToast(err, "design not saved");
  }
}

export { fluxStatus };
