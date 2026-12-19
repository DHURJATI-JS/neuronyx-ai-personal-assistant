// File manager: browse DATA/workspace, scanned uploads (drag & drop + progress), recycle bin, quarantine.
import { api, clear, confirmDialog, copyText, csrfToken, download, errorToast, fmtBytes, fmtRelative, h, icon, modal, promptDialog, toast } from "../core.js";
import { APP, go, kindIcon } from "../office-common.js";
import { contextMenu, moreButton } from "../contextmenu.js";
import { cursorParam, pager } from "../pager.js";
import { register } from "../shortcuts.js";

const OFFICE = new Set(["docx", "xlsx", "pptx", "csv"]);
const SCAN_BADGE = {
  clean: ["nyx-badge-ok", "clean"],
  released: ["nyx-badge-warn", "released"],
  unregistered: ["nyx-badge-warn", "unscanned"],
  pending: ["", "pending"],
};

function joinPath(folder, name) {
  return folder ? `${folder}/${name}` : name;
}

export async function init(main, data) {
  const els = {
    crumbs: main.querySelector("#crumbs"),
    rows: main.querySelector("#file-rows"),
    queue: main.querySelector("#upload-queue"),
    drop: main.querySelector("#drop"),
    input: main.querySelector("#upload-input"),
    binRows: main.querySelector("#bin-rows"),
    qRows: main.querySelector("#q-rows"),
  };
  const state = { path: data.path || "", tab: data.tab || "workspace" };

  function syncUrl() {
    const params = new URLSearchParams();
    if (state.path) params.set("path", state.path);
    if (state.tab !== "workspace") params.set("tab", state.tab);
    const query = params.toString();
    history.replaceState(history.state, "", "/files" + (query ? "?" + query : ""));
  }

  function showTab(tab) {
    state.tab = tab;
    for (const button of main.querySelectorAll("[data-tab]")) button.classList.toggle("is-active", button.dataset.tab === tab);
    for (const panel of main.querySelectorAll("[data-panel]")) panel.hidden = panel.dataset.panel !== tab;
    syncUrl();
    lists[tab].refresh();
  }

  // ------------------------------------------------------------ workspace
  const folder = pager({
    after: els.rows.closest("table"),
    load: async (cursor, signal) => {
      const { path } = state;
      try {
        return await api(`/api/files?limit=100&path=${encodeURIComponent(path)}${cursorParam(cursor)}`, { signal });
      } catch (err) {
        if (path && !cursor && (err.status === 404 || err.status === 400)) { // gone, or renamed somewhere else
          errorToast(err, "cannot open folder");
          openFolder("");
        }
        throw err;
      }
    },
    render: (data, first) => {
      if (first) {
        state.path = data.path;
        syncUrl();
        clear(els.crumbs);
        data.breadcrumbs.forEach((crumb, index) => {
          if (index) els.crumbs.append(h("span", { class: "text-mute" }, "/"));
          els.crumbs.append(h("button", { type: "button", class: "text-arch2 hover:text-cyan", onclick: () => openFolder(crumb.path) }, crumb.name));
        });
        clear(els.rows);
        rowItems.clear();
      }
      for (const item of data.items) els.rows.append(fileRow(item));
      if (!els.rows.childElementCount) els.rows.append(h("tr", {}, h("td", { colspan: "6", class: "text-mute" }, "empty folder — drop files here to upload")));
    },
  });

  function openFolder(path) {
    state.path = path;
    lastRow = -1;
    return folder.reset();
  }

  function scanBadge(item) {
    if (item.is_dir) return "";
    const [cls, label] = SCAN_BADGE[item.scan_status] || ["nyx-badge-bad", item.scan_status];
    return h("span", { class: `nyx-badge ${cls}`, title: item.scan_detail || "" }, label);
  }

  function action(name, label, fn, extra = "") {
    return h("button", { type: "button", class: `nyx-btn nyx-btn-ghost nyx-btn-sm !px-1.5 ${extra}`, title: label, "aria-label": label, onclick: fn }, icon(name, { size: 13 }));
  }

  function openItem(item) {
    if (item.is_dir) openFolder(item.rel_path);
    else if (item.id && OFFICE.has(item.kind)) go(`/office/${APP[item.kind]}/${item.id}`);
    else preview(item);
  }

  function fileRow(item) {
    const open = () => openItem(item);
    const name = h("button", { type: "button", tabindex: "-1", class: "flex min-w-0 items-center gap-2 text-left text-fg hover:text-arch2", onclick: open },
      kindIcon(item.is_dir ? "dir" : item.kind, 16), h("span", { class: "truncate" }, item.name));
    const actions = h("div", { class: "flex justify-end gap-0.5" });
    if (!item.is_dir) {
      actions.append(h("a", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm !px-1.5", href: `/api/files/download?path=${encodeURIComponent(item.rel_path)}`, download: "", "data-no-pjax": "", title: "download" }, icon("download", { size: 13 })));
      actions.append(action("search", "preview", () => preview(item)));
      actions.append(action("security-checked", "scan again", () => rescan(item)));
    }
    actions.append(action("rename", "rename (F2)", () => rename(item)));
    actions.append(action("export", "move", () => move(item)));
    actions.append(action("trash", "move to recycle bin (Del)", () => trash(item)));
    actions.append(moreButton(() => fileItems(item), { title: item.name, label: `more options for ${item.name}`, cls: "nyx-more-inline" }));
    rowItems.set(item.rel_path, item);
    return h("tr", { tabindex: "0", dataset: { path: item.rel_path }, "aria-label": `${item.is_dir ? "folder" : "file"} ${item.name}`, ondblclick: (event) => {
      if (!event.target.closest("button, a")) open();
    } },
      h("td", {}, name),
      h("td", { class: "tabular-nums text-dim" }, item.is_dir ? "—" : fmtBytes(item.size)),
      h("td", { class: "text-dim" }, fmtRelative(item.modified)),
      h("td", {}, scanBadge(item)),
      h("td", { class: "text-dim" }, item.is_dir || !item.versions ? "" : `v${item.versions}`),
      h("td", {}, actions));
  }

  // ------------------------------------------------------- row menu + keys
  const rowItems = new Map();

  async function askNyx(item) {
    try {
      const resp = await api(`/api/files/preview?path=${encodeURIComponent(item.rel_path)}`, { raw: true });
      const type = resp.headers.get("content-type") || "";
      const result = type.includes("json") ? await resp.json() : { type: "none" };
      if (result.type !== "text") {
        toast("NYX can only read text files from here — open office files in their editor for AI edits", "warn", 5000);
        return;
      }
      const body = result.text.slice(0, 6000);
      const prompt = `About my file "${item.rel_path}"${result.truncated || result.text.length > 6000 ? " (beginning only)" : ""}:\n\n\`\`\`\n${body}\n\`\`\`\n\n`;
      go(`/chat?prompt=${encodeURIComponent(prompt)}`);
    } catch (err) {
      errorToast(err, "could not read the file");
    }
  }

  async function analyze(item) {
    try {
      await api(`/api/office/files/${item.id}/analyze`, { method: "POST", body: {} });
      toast(`analysing ${item.name} — you'll get a notification (open it in excel to see the charts)`, "ok", 6000);
    } catch (err) {
      errorToast(err, "analysis failed to start");
    }
  }

  function fileItems(item) {
    const isOffice = !item.is_dir && item.id && OFFICE.has(item.kind);
    const isImage = !item.is_dir && ["png", "jpeg", "jpg", "gif", "webp", "bmp", "image"].includes(item.kind);
    const editor = isOffice ? `/office/${APP[item.kind]}/${item.id}` : "";
    return [
      { label: item.is_dir ? "open folder" : isOffice ? `open in ${APP[item.kind]}` : "preview", icon: item.is_dir ? "opened-folder" : isOffice ? "document" : "search", hint: "enter", action: () => openItem(item) },
      item.is_dir ? { label: "open in new tab", icon: "expand", href: `/files?path=${encodeURIComponent(item.rel_path)}`, newTab: true } : null,
      isOffice ? { label: "open in new tab", icon: "expand", href: editor, newTab: true } : null,
      isOffice ? { label: "preview", icon: "search", action: () => preview(item) } : null,
      item.is_dir ? null : { label: "download", icon: "download", action: () => download(`/api/files/download?path=${encodeURIComponent(item.rel_path)}`, item.name) },
      "-",
      isOffice && ["xlsx", "csv"].includes(item.kind) ? { label: "analyse with AI (charts)", icon: "combo-chart", action: () => analyze(item) } : null,
      isOffice ? { label: "edit with AI…", icon: "sparkling", href: editor } : null,
      !item.is_dir && !isOffice && !isImage ? { label: "ask NYX about this file", icon: "sparkling", action: () => askNyx(item) } : null,
      "-",
      { label: "rename…", icon: "rename", hint: "f2", action: () => rename(item) },
      { label: "move…", icon: "export", action: () => move(item) },
      { label: "copy path", icon: "copy", action: () => copyText(item.rel_path).then(() => toast("path copied", "ok", 1200)) },
      item.is_dir ? null : { label: "scan again", icon: "security-checked", action: () => rescan(item) },
      "-",
      { label: "move to recycle bin", icon: "trash", hint: "delete", danger: true, action: () => trash(item) },
    ];
  }

  const offRowMenu = contextMenu(els.rows, "tr[data-path]", (tr) => {
    const item = rowItems.get(tr.dataset.path);
    return item ? fileItems(item) : [];
  }, { title: (tr) => (rowItems.get(tr.dataset.path) || {}).name || "file" });

  const rowOf = (el) => (el && el.closest ? el.closest("#file-rows tr[data-path]") : null);
  const focusedItem = () => {
    const tr = document.activeElement === document.body ? null : rowOf(document.activeElement);
    return tr ? rowItems.get(tr.dataset.path) : null;
  };
  const fileRows = () => Array.from(els.rows.querySelectorAll("tr[data-path]"));
  let lastRow = -1; // a change redraws the rows: the arrow keys go on from here, not from the top
  els.rows.addEventListener("focusin", () => {
    lastRow = fileRows().indexOf(rowOf(document.activeElement));
  });
  async function moveFocus(delta) {
    const rows = fileRows();
    if (!rows.length) return;
    const current = rows.indexOf(rowOf(document.activeElement));
    if (current < 0) {
      const start = delta > 0 ? 0 : rows.length - 1;
      rows[lastRow < 0 ? start : Math.min(lastRow, rows.length - 1)].focus();
      return;
    }
    if (delta > 0 && current === rows.length - 1 && !folder.done) await folder.more(); // down from the last row loads the next page
    const next = delta > 0 ? rows[current].nextElementSibling : rows[current].previousElementSibling;
    if (next) next.focus();
  }
  const onWorkspace = () => state.tab === "workspace";

  async function preview(item) {
    try {
      const url = `/api/files/preview?path=${encodeURIComponent(item.rel_path)}`;
      const resp = await api(url, { raw: true });
      const type = resp.headers.get("content-type") || "";
      let body;
      if (type.startsWith("image/")) {
        body = h("img", { src: url, alt: item.name, class: "max-h-[65vh] max-w-full" });
      } else {
        const result = await resp.json();
        body = result.type === "text"
          ? h("pre", { class: "max-h-[65vh] overflow-auto whitespace-pre-wrap bg-void p-3 text-[12px]" }, result.text + (result.truncated ? "\n… (truncated)" : ""))
          : h("p", { class: "text-dim" }, `No preview for ${result.kind} files — download it instead.`);
      }
      await modal({ title: item.name, body, width: "max-w-4xl", actions: [{ label: "close", cls: "nyx-btn-primary" }] });
    } catch (err) {
      errorToast(err, "preview failed");
    }
  }

  async function rescan(item) {
    try {
      const result = await api("/api/files/scan", { method: "POST", body: { path: item.rel_path } });
      toast(result.verdict === "clean" ? `${item.name}: clean` : `${item.name}: ${result.verdict} — moved to quarantine`, result.verdict === "clean" ? "ok" : "error");
      folder.refresh();
      counts();
    } catch (err) {
      errorToast(err, "scan failed");
    }
  }

  async function rename(item) {
    const name = await promptDialog({ title: "rename", label: "new name", value: item.name });
    if (!name || name === item.name) return;
    try {
      await api("/api/files/rename", { method: "POST", body: { path: item.rel_path, new_name: name } });
      folder.refresh();
    } catch (err) {
      errorToast(err, "rename failed");
    }
  }

  async function move(item) {
    const target = await promptDialog({ title: `move ${item.name}`, label: "destination folder (blank = workspace root)", value: state.path });
    if (target === null) return;
    try {
      await api("/api/files/move", { method: "POST", body: { path: item.rel_path, to_folder: target.trim() } });
      toast("moved", "ok");
      folder.refresh();
    } catch (err) {
      errorToast(err, "move failed");
    }
  }

  async function trash(item) {
    try {
      const result = await api("/api/files/delete", { method: "POST", body: { path: item.rel_path } });
      const note = toast(`${item.name} moved to the recycle bin — click to undo`, "warn", 8000);
      if (note) {
        note.classList.add("cursor-pointer");
        note.addEventListener("click", async () => {
          note.remove();
          await api(`/api/recycle/${result.recycle_id}/restore`, { method: "POST" }).catch(errorToast);
          folder.refresh();
          counts();
        });
      }
      folder.refresh();
      counts();
    } catch (err) {
      errorToast(err, "delete failed");
    }
  }

  main.querySelector("#mkdir").addEventListener("click", async () => {
    const name = await promptDialog({ title: "new folder", label: "folder name", value: "" });
    if (!name) return;
    try {
      await api("/api/files/mkdir", { method: "POST", body: { path: joinPath(state.path, name.trim()) } });
      folder.refresh();
    } catch (err) {
      errorToast(err, "cannot create folder");
    }
  });
  main.querySelector("#refresh").addEventListener("click", () => folder.refresh());

  // --------------------------------------------------------------- upload
  function uploadOne(file) {
    const bar = h("span", { style: { width: "0%" } });
    const label = h("span", { class: "min-w-0 flex-1 truncate" }, file.name);
    const status = h("span", { class: "text-[11px] text-dim" }, "uploading…");
    const row = h("li", { class: "nyx-card !py-1.5" }, h("div", { class: "flex items-center gap-2 text-[12px]" }, icon("upload", { size: 13 }), label, status, h("span", { class: "text-[11px] text-mute" }, fmtBytes(file.size))),
      h("div", { class: "nyx-progress mt-1" }, bar));
    els.queue.prepend(row);
    return new Promise((resolve) => {
      const xhr = new XMLHttpRequest();
      const form = new FormData();
      form.append("files", file, file.name);
      xhr.open("POST", `/api/files/upload?folder=${encodeURIComponent(state.path)}`);
      xhr.setRequestHeader("X-CSRF-Token", csrfToken());
      xhr.setRequestHeader("Accept", "application/json");
      xhr.upload.addEventListener("progress", (event) => {
        if (event.lengthComputable) {
          const pct = Math.round((event.loaded / event.total) * 100);
          bar.style.width = `${pct}%`;
          status.textContent = pct < 100 ? `${pct}%` : "scanning…";
        }
      });
      xhr.addEventListener("load", () => {
        let result = null;
        try {
          result = JSON.parse(xhr.responseText).results[0];
        } catch {
          result = { status: "rejected", message: `HTTP ${xhr.status}` };
        }
        const colors = { stored: "text-ok", quarantined: "text-warn", infected: "text-bad", rejected: "text-bad" };
        status.className = `text-[11px] ${colors[result.status] || "text-dim"}`;
        status.textContent = result.status === "stored" ? "✓ stored · scanned clean" : `${result.status}: ${result.message}`;
        bar.style.width = "100%";
        if (result.status !== "stored") toast(`${file.name}: ${result.message}`, result.status === "quarantined" ? "warn" : "error", 9000);
        resolve(result);
      });
      xhr.addEventListener("error", () => {
        status.className = "text-[11px] text-bad";
        status.textContent = "network error";
        resolve(null);
      });
      xhr.send(form);
    });
  }

  async function uploadAll(files) {
    const list = Array.from(files || []);
    if (!list.length) return;
    for (let i = 0; i < list.length; i += 3) {
      await Promise.all(list.slice(i, i + 3).map(uploadOne));
    }
    folder.refresh();
    counts();
  }

  els.input.addEventListener("change", () => {
    uploadAll(els.input.files);
    els.input.value = "";
  });
  let dragDepth = 0;
  els.drop.addEventListener("dragenter", (event) => {
    event.preventDefault();
    dragDepth += 1;
    els.drop.classList.add("is-over");
  });
  els.drop.addEventListener("dragover", (event) => event.preventDefault());
  els.drop.addEventListener("dragleave", () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) els.drop.classList.remove("is-over");
  });
  els.drop.addEventListener("drop", (event) => {
    event.preventDefault();
    dragDepth = 0;
    els.drop.classList.remove("is-over");
    uploadAll(event.dataTransfer.files);
  });

  // ---------------------------------------------------------- recycle bin
  const bin = pager({
    after: els.binRows.closest("table"),
    load: (cursor, signal) => api(`/api/recycle?limit=50${cursorParam(cursor)}`, { signal }),
    render: (data, first) => {
      if (first) {
        main.querySelector("#bin-total").textContent = `${data.total} item(s) · ${fmtBytes(data.total_size)}`;
        clear(els.binRows);
        binItems.clear();
      }
      for (const item of data.items) {
        binItems.set(String(item.id), item);
        els.binRows.append(h("tr", { dataset: { binId: String(item.id) } },
          h("td", {}, h("span", { class: "flex items-center gap-2" }, kindIcon(item.folder ? "dir" : extensionKind(item.name), 15), item.name)),
          h("td", { class: "text-dim" }, item.original_path),
          h("td", {}, h("span", { class: "nyx-badge" }, item.kind)),
          h("td", { class: "tabular-nums text-dim" }, fmtBytes(item.size)),
          h("td", { class: "text-dim" }, fmtRelative(item.deleted_at)),
          h("td", {}, h("div", { class: "flex justify-end gap-1" },
            h("button", { type: "button", class: "nyx-btn nyx-btn-sm", onclick: () => restore(item) }, icon("restore-page", { size: 13 }), "restore"),
            h("button", { type: "button", class: "nyx-btn nyx-btn-danger nyx-btn-sm", onclick: () => purge(item) }, icon("delete-forever", { size: 13, color: "f85149" }), "delete forever")))));
      }
      if (!els.binRows.childElementCount) els.binRows.append(h("tr", {}, h("td", { colspan: "6", class: "text-mute" }, "the recycle bin is empty")));
    },
  });

  const binItems = new Map();
  const offBinMenu = contextMenu(els.binRows, "tr[data-bin-id]", (tr) => {
    const item = binItems.get(tr.dataset.binId);
    if (!item) return [];
    return [
      { label: "restore", icon: "restore-page", action: () => restore(item) },
      { label: "copy original location", icon: "copy", action: () => copyText(item.original_path).then(() => toast("copied", "ok", 1200)) },
      "-",
      { label: "delete forever…", icon: "delete-forever", danger: true, action: () => purge(item) },
    ];
  }, { title: (tr) => (binItems.get(tr.dataset.binId) || {}).name || "item" });

  function extensionKind(name) {
    const ext = name.includes(".") ? name.slice(name.lastIndexOf(".") + 1).toLowerCase() : "";
    return OFFICE.has(ext) ? ext : ["png", "jpg", "jpeg", "gif", "webp"].includes(ext) ? "image" : "file";
  }

  async function restore(item) {
    try {
      const result = await api(`/api/recycle/${item.id}/restore`, { method: "POST" });
      toast(`restored to ${result.restored}`, "ok");
      bin.refresh();
      counts();
    } catch (err) {
      errorToast(err, "restore failed");
    }
  }

  async function purge(item) {
    const ok = await confirmDialog({ title: "delete forever", text: `Permanently delete "${item.name}"? This cannot be undone and removes every stored version.`, confirm: "delete forever", danger: true, typed: "DELETE" });
    if (!ok) return;
    try {
      await api(`/api/recycle/${item.id}/purge`, { method: "POST", body: { confirm: "DELETE" } });
      toast("permanently deleted", "warn");
      bin.refresh();
      counts();
    } catch (err) {
      errorToast(err, "delete failed");
    }
  }

  main.querySelector("#bin-empty").addEventListener("click", async () => {
    const ok = await confirmDialog({ title: "empty the recycle bin", text: "Permanently delete everything in the recycle bin? This cannot be undone.", confirm: "empty bin", danger: true, typed: "DELETE" });
    if (!ok) return;
    try {
      const result = await api("/api/recycle/empty", { method: "POST", body: { confirm: "DELETE" } });
      toast(`permanently deleted ${result.removed} item(s)`, "warn");
      bin.refresh();
      counts();
    } catch (err) {
      errorToast(err);
    }
  });

  // ----------------------------------------------------------- quarantine
  const quarantine = pager({
    after: els.qRows.closest("table"),
    load: (cursor, signal) => api(`/api/files/quarantine?limit=50${cursorParam(cursor)}`, { signal }),
    render: (data, first) => {
      if (first) {
        clear(els.qRows);
        qItems.clear();
      }
      for (const item of data.items) {
        const actions = h("div", { class: "flex justify-end gap-1" });
        if (item.releasable) {
          actions.append(h("button", { type: "button", class: "nyx-btn nyx-btn-sm", onclick: () => release(item) }, icon("unlock", { size: 13 }), "release"));
        }
        actions.append(h("button", { type: "button", class: "nyx-btn nyx-btn-danger nyx-btn-sm", onclick: () => removeQuarantined(item) }, icon("delete-forever", { size: 13, color: "f85149" }), "delete"));
        qItems.set(String(item.id), item);
        els.qRows.append(h("tr", { dataset: { qId: String(item.id) } },
          h("td", {}, h("div", { class: "font-bold" }, item.name),
            h("div", { class: "text-[11px] text-mute" }, item.missing ? "no longer on the disk (your antivirus may have removed it)" : `→ ${item.intended} · ${fmtBytes(item.size)}`)),
          h("td", {}, h("span", { class: `nyx-badge ${item.verdict === "infected" ? "nyx-badge-bad" : "nyx-badge-warn"}` }, item.verdict)),
          h("td", { class: "text-[11.5px] text-dim" }, item.findings.join("; ") || "—"),
          h("td", { class: "text-dim" }, fmtRelative(item.scanned_at)),
          h("td", {}, actions)));
      }
      if (!els.qRows.childElementCount) els.qRows.append(h("tr", {}, h("td", { colspan: "5", class: "text-mute" }, "nothing in quarantine")));
    },
  });

  const qItems = new Map();
  const offQMenu = contextMenu(els.qRows, "tr[data-q-id]", (tr) => {
    const item = qItems.get(tr.dataset.qId);
    if (!item) return [];
    return [
      { label: "copy findings", icon: "copy", action: () => copyText(`${item.name}: ${item.verdict} — ${item.findings.join("; ")}`).then(() => toast("copied", "ok", 1200)) },
      item.releasable ? { label: "release into the workspace…", icon: "unlock", action: () => release(item) }
        : { label: item.missing ? "the file is no longer on the disk" : "infected files cannot be released", icon: "virus", disabled: true },
      "-",
      { label: "delete forever…", icon: "delete-forever", danger: true, action: () => removeQuarantined(item) },
    ];
  }, { title: (tr) => (qItems.get(tr.dataset.qId) || {}).name || "quarantined file" });

  async function release(item) {
    const ok = await confirmDialog({ title: "release from quarantine", text: `The scanner flagged "${item.name}": ${item.findings.join("; ")}. Release it into the workspace anyway? You accept full responsibility.`, confirm: "release", danger: true, typed: "RELEASE" });
    if (!ok) return;
    try {
      const result = await api(`/api/files/quarantine/${item.id}/release`, { method: "POST", body: { confirm: "RELEASE" } });
      toast(`released to ${result.file.rel_path}`, "warn");
      quarantine.refresh();
      counts();
    } catch (err) {
      errorToast(err, "release failed");
    }
  }

  async function removeQuarantined(item) {
    const ok = await confirmDialog({ title: "delete quarantined file", text: `Permanently delete "${item.name}"?`, confirm: "delete forever", danger: true, typed: "DELETE" });
    if (!ok) return;
    try {
      await api(`/api/files/quarantine/${item.id}/delete`, { method: "POST", body: { confirm: "DELETE" } });
      quarantine.refresh();
      counts();
    } catch (err) {
      errorToast(err);
    }
  }

  async function counts() {
    try {
      const [inBin, flagged] = await Promise.all([api("/api/recycle?limit=1"), api("/api/files/quarantine?limit=1")]); // the totals come with page 1
      main.querySelector("#bin-count").textContent = inBin.total ? `(${inBin.total})` : "";
      main.querySelector("#q-count").textContent = flagged.total ? `(${flagged.total})` : "";
    } catch {
      /* counts are cosmetic */
    }
  }

  const lists = { workspace: folder, recycle: bin, quarantine };
  for (const button of main.querySelectorAll("[data-tab]")) button.addEventListener("click", () => showTab(button.dataset.tab));
  showTab(state.tab);
  counts();

  const offKeys = register("Files", [
    { keys: ["arrowdown", "j"], label: "next file", repeat: true, when: onWorkspace, action: () => moveFocus(1) },
    { keys: ["arrowup", "k"], label: "previous file", repeat: true, when: onWorkspace, action: () => moveFocus(-1) },
    { keys: "enter", label: "open the selected file or folder", when: () => onWorkspace() && rowOf(document.activeElement) === document.activeElement, action: () => openItem(focusedItem()) },
    { keys: "f2", label: "rename the selected item", when: () => onWorkspace() && !!focusedItem(), action: () => rename(focusedItem()) },
    { keys: "delete", label: "move the selected item to the recycle bin", when: () => onWorkspace() && !!focusedItem(), action: () => trash(focusedItem()) },
    { keys: "backspace", label: "up one folder", when: () => onWorkspace() && !!state.path, action: () => openFolder(state.path.includes("/") ? state.path.slice(0, state.path.lastIndexOf("/")) : "") },
    { keys: "u", label: "upload files", when: onWorkspace, action: () => els.input.click() },
    { keys: "shift+n", label: "new folder", when: onWorkspace, action: () => main.querySelector("#mkdir").click() },
    { keys: "r", label: "refresh", action: () => lists[state.tab].refresh() },
  ]);

  return () => {
    offKeys();
    offRowMenu();
    offBinMenu();
    offQMenu();
  };
}
