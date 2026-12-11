// App-like popups for AI-proposed actions (email drafts, documents, playback, ...) with Accept / Decline.
import { JobStream, api, clear, errorToast, h, icon, toast } from "./core.js";
import { renderMarkdown } from "./md.js";
import { player } from "./player.js";

const APP_ICON = {
  mail: ["new-post", "ios", "3fb2ef"],
  word: ["microsoft-word-2019", "color"],
  excel: ["microsoft-excel-2019", "color"],
  slides: ["microsoft-powerpoint-2019", "color"],
  player: ["musical-notes", "ios", "3fb2ef"],
  tasks: ["todo-list", "ios", "3fb2ef"],
  notes: ["sticky-notes", "ios", "3fb2ef"],
  planner: ["route", "ios", "3fb2ef"],
};
const popups = new Map();
const streams = new Map();

function appIcon(app) {
  const [name, style, color] = APP_ICON[app] || ["sparkling", "ios", "3fb2ef"];
  return icon(name, { size: 16, style, color });
}

function field(label, input) {
  return h("label", { class: "block" }, h("span", { class: "nyx-label" }, label), input);
}

function input(value, name, attrs = {}) {
  const el = h("input", { class: "nyx-input", "data-edit": name, ...attrs });
  el.value = value == null ? "" : String(value);
  return el;
}

function textarea(value, name, rows = 8) {
  const el = h("textarea", { class: "nyx-textarea", "data-edit": name, rows: String(rows) });
  el.value = value == null ? "" : String(value);
  return el;
}

// ------------------------------------------------------------ preview renderers
const RENDER = {
  mail(p) {
    return h("div", { class: "space-y-2" },
      field("to", input((p.to || []).join(", "), "to", { placeholder: p.to_name ? `${p.to_name} (add address)` : "name@example.com" })),
      field("subject", input(p.subject, "subject")),
      field("body", textarea(p.body, "body", 10)),
      p.note ? h("p", { class: "nyx-note" }, p.note) : null);
  },
  word(p) {
    const preview = h("div", { class: "nyx-md max-h-[42vh] overflow-y-auto border border-line bg-void p-3" }, renderMarkdown(p.markdown || ""));
    return h("div", { class: "space-y-2" }, field("file name", input(p.filename, "filename")), preview);
  },
  excel(p) {
    const wrap = h("div", { class: "max-h-[42vh] space-y-3 overflow-auto" });
    for (const sheet of p.sheets || []) {
      const table = h("table", { class: "nyx-table" },
        h("thead", {}, h("tr", {}, (sheet.columns || []).map((c) => h("th", {}, String(c))))),
        h("tbody", {}, (sheet.rows || []).slice(0, 50).map((row) => h("tr", {}, row.map((cell) => h("td", {}, cell == null ? "" : String(cell)))))));
      wrap.append(h("div", {}, h("div", { class: "nyx-section-title" }, sheet.name || "Sheet1"), table));
    }
    return h("div", { class: "space-y-2" }, field("file name", input(p.filename, "filename")), wrap);
  },
  slides(p) {
    const grid = h("div", { class: "grid max-h-[42vh] grid-cols-2 gap-2 overflow-y-auto" });
    (p.slides || []).forEach((slide, index) => {
      grid.append(h("div", { class: "aspect-video border border-line2 bg-void p-2 text-[11px]" },
        h("div", { class: "mb-1 text-[10px] text-mute" }, `slide ${index + 1}`),
        h("div", { class: "font-bold text-arch2" }, slide.title || ""),
        h("ul", { class: "mt-1 space-y-0.5 text-dim" }, (slide.bullets || []).slice(0, 5).map((b) => h("li", {}, "▸ " + b)))));
    });
    return h("div", { class: "space-y-2" }, field("file name", input(p.filename, "filename")), grid);
  },
  player(p) {
    if (!p.item) return h("p", { class: "text-dim" }, p.message || "No matching media in your library yet. Upload some on the media page.");
    const alts = (p.alternatives || []).slice(0, 4);
    return h("div", { class: "space-y-2" },
      player.card(p.item, { reason: p.reason || "" }),
      alts.length ? h("div", { class: "text-[11px] text-mute" }, "also matched: " + alts.map((a) => a.title).join(" · ")) : null);
  },
  tasks(p) {
    const parts = [field("task", input(p.title || p.text, p.title !== undefined ? "title" : "text"))];
    if (p.remind_at) parts.push(field("when", input(p.remind_at, "remind_at")));
    return h("div", { class: "space-y-2" }, parts);
  },
  notes(p) {
    return h("div", { class: "space-y-2" }, field("title", input(p.title, "title")), field("note", textarea(p.body, "body", 5)));
  },
  planner(p) {
    return h("div", { class: "nyx-md max-h-[46vh] overflow-y-auto border border-line bg-void p-3" }, renderMarkdown(p.markdown || ""));
  },
};

function collectEdits(box) {
  const edits = {};
  for (const el of box.querySelectorAll("[data-edit]")) {
    const name = el.dataset.edit;
    edits[name] = name === "to" ? el.value.split(",").map((s) => s.trim()).filter(Boolean) : el.value;
  }
  return edits;
}

function statusChip(action) {
  const map = {
    preparing: ["nyx-badge-arch", "preparing…"],
    proposed: ["nyx-badge-warn", "awaiting decision"],
    committing: ["nyx-badge-arch", "working…"],
    accepted: ["nyx-badge-ok", "accepted"],
    declined: ["", "declined"],
    failed: ["nyx-badge-bad", "failed"],
  };
  const [cls, label] = map[action.status] || ["", action.status];
  return h("span", { class: `nyx-badge ${cls}` }, label);
}

function render(action) {
  let box = popups.get(action.id);
  if (!box) {
    box = h("section", { class: "nyx-window nyx-popup", dataset: { action: action.id } });
    popups.set(action.id, box);
    document.getElementById("nyx-popups")?.prepend(box);
  }
  clear(box);
  const body = h("div", { class: "nyx-body space-y-3" });
  if (action.status === "preparing") {
    body.append(h("div", { class: "flex items-center gap-2 text-dim" }, h("span", { class: "nyx-spinner" }), "the AI is preparing this — it keeps working even if you close the tab"));
    body.append(h("div", { class: "nyx-progress" }, h("span", { style: { width: `${action.progress || 8}%` } })));
  } else if (action.status === "failed") {
    body.append(h("p", { class: "text-bad" }, action.error || "something went wrong"));
  } else if (action.status === "accepted") {
    const link = action.result && action.result.link;
    body.append(h("p", { class: "text-ok" }, "✓ done"), link ? h("a", { href: link }, "open →") : null);
  } else {
    const renderer = RENDER[action.app] || ((p) => h("pre", { class: "text-[11px] text-dim" }, JSON.stringify(p, null, 2)));
    body.append(renderer(action.preview || {}));
  }
  body.append(h("p", { class: "nyx-disclaimer-chip" }, "⚠ AI & speech accuracy is uncertain — review before accepting"));
  const footer = h("div", { class: "flex items-center justify-end gap-2" });
  if (action.status === "proposed") {
    footer.append(
      h("button", { class: "nyx-btn nyx-btn-danger", type: "button", onclick: () => decline(action) }, icon("cancel", { size: 14, color: "f85149" }), "decline"),
      h("button", { class: "nyx-btn nyx-btn-ok", type: "button", onclick: () => accept(action, box) }, icon("checked", { size: 14, color: "3fb950" }), "accept"));
  } else if (action.status === "preparing" || action.status === "failed") {
    footer.append(h("button", { class: "nyx-btn nyx-btn-ghost", type: "button", onclick: () => decline(action) }, "dismiss"));
  } else {
    footer.append(h("button", { class: "nyx-btn nyx-btn-ghost", type: "button", onclick: () => remove(action.id) }, "close"));
  }
  body.append(footer);
  box.append(
    h("div", { class: "nyx-titlebar" }, appIcon(action.app), h("span", { class: "nyx-path" }, action.label || action.kind),
      h("span", { class: "truncate text-dim" }, action.title), h("span", { class: "ml-auto" }, statusChip(action))),
    body);
  return box;
}

function remove(id) {
  const box = popups.get(id);
  if (box) box.remove();
  popups.delete(id);
  const stream = streams.get(id);
  if (stream) stream.close();
  streams.delete(id);
}

async function accept(action, box) {
  const edits = collectEdits(box);
  render({ ...action, status: "committing" });
  try {
    const result = await api(`/api/actions/${action.id}/accept`, { method: "POST", body: { edits } });
    if (action.app === "player" && action.preview && action.preview.item) player.play(action.preview.item);
    toast(`${action.label}: accepted`, "ok");
    render(result);
    setTimeout(() => remove(action.id), 9000);
  } catch (err) {
    errorToast(err, "accept failed");
    render(action);
  }
}

async function decline(action) {
  try {
    await api(`/api/actions/${action.id}/decline`, { method: "POST" });
  } catch (err) {
    if (err.status !== 409) errorToast(err);
  }
  remove(action.id);
}

export function showAction(action) {
  return render(action);
}

export function watchAction(action, onUpdate) {
  render(action);
  if (action.status !== "preparing" || !action.job_id || streams.has(action.id)) return;
  const stream = new JobStream(action.job_id, {
    progress: (data) => render({ ...action, progress: data.pct }),
    action: (data) => {
      Object.assign(action, data);
      render(action);
      if (onUpdate) onUpdate(action);
    },
    error: (data) => {
      render({ ...action, status: "failed", error: data && data.error });
    },
    end: () => streams.delete(action.id),
  });
  streams.set(action.id, stream);
}

export function isOpen(id) {
  return popups.has(id);
}
