// Excel app: sheet grid with keyboard navigation and inline editing (saved as one all-or-nothing batch), row /
// column insert + delete (formulas follow, like in Excel), sorting, AI edits, pandas analysis + charts,
// fullscreen, right-click menus and keyboard shortcuts.
import { JobStream, api, clear, confirmDialog, copyText, errorToast, h, onLeave, promptDialog, toast } from "../core.js";
import { contextMenu } from "../contextmenu.js";
import { renderInto } from "../md.js";
import { renderChart } from "../charts.js";
import { register, withHint } from "../shortcuts.js";
import {
  enableAi, fileListMenu, fullscreenToggle, loadFileList, loadSuggestions, renderVersions, setHeader, wireAiForm, wireGenerate, wireNew,
} from "../office-common.js";

function colName(index) {
  let n = index + 1;
  let out = "";
  while (n > 0) {
    const rem = (n - 1) % 26;
    out = String.fromCharCode(65 + rem) + out;
    n = Math.floor((n - 1) / 26);
  }
  return out;
}

function display(value) {
  if (value === null || value === undefined) return "";
  if (typeof value === "number") return Number.isInteger(value) ? value.toLocaleString() : value.toLocaleString(undefined, { maximumFractionDigits: 6 });
  return String(value);
}

export async function init(main, data) {
  const els = {
    list: main.querySelector("#file-list"),
    stage: main.querySelector("#sheet-stage"),
    tabs: main.querySelector("#sheet-tabs"),
    tools: main.querySelector("#grid-tools"),
    grid: main.querySelector("#grid-wrap"),
    note: main.querySelector("#sheet-note"),
    empty: main.querySelector("#sheet-empty"),
    save: main.querySelector("#grid-save"),
    discard: main.querySelector("#grid-discard"),
    dirtyCount: main.querySelector("#grid-dirty"),
    analyze: main.querySelector("#sheet-analyze"),
    full: main.querySelector("#grid-fullscreen"),
    analysis: main.querySelector("#analysis"),
    versions: main.querySelector("#versions"),
  };
  const state = { file: null, preview: null, sheet: 0, dirty: new Map(), sel: null, busy: false };
  const has = () => !!(state.file && state.preview);
  const sheet = () => state.preview.sheets[state.sheet];
  const width = () => Math.max(1, ...(sheet().rows || []).map((r) => r.length));

  function updateDirty() {
    const count = state.dirty.size;
    els.dirtyCount.textContent = String(count);
    els.save.hidden = count === 0;
    els.discard.hidden = count === 0;
  }

  function updateTools() {
    const sel = state.sel;
    for (const button of els.tools.querySelectorAll("button[data-grid]")) {
      const action = button.dataset.grid;
      let enabled = has() && !!sel;
      if (enabled && action === "row-above") enabled = sel.r >= 1;
      if (enabled && action === "row-delete") enabled = sel.r >= 1;
      if (enabled && action === "col-delete") enabled = width() > 1;
      button.disabled = !enabled;
    }
    const label = main.querySelector("#grid-sel");
    if (label) label.textContent = sel ? `${colName(sel.c)}${sel.r + 1}` : "—";
  }

  function renderTabs() {
    clear(els.tabs);
    state.preview.sheets.forEach((item, index) => {
      els.tabs.append(h("button", {
        type: "button",
        class: `nyx-tab !py-1 text-[12px] ${index === state.sheet ? "is-active" : ""}`,
        onclick: () => {
          state.sheet = index;
          state.sel = null;
          renderTabs();
          renderGrid();
        },
      }, item.name));
    });
  }

  function cellEl(r, c) {
    return els.grid.querySelector(`td[data-r="${r}"][data-c="${c}"]`);
  }

  function select(r, c, { focus = true } = {}) {
    const rows = sheet().rows || [];
    const nr = Math.max(0, Math.min(r, Math.max(0, rows.length - 1)));
    const nc = Math.max(0, Math.min(c, width() - 1));
    const previous = els.grid.querySelector("td.is-sel");
    if (previous) previous.classList.remove("is-sel");
    state.sel = { r: nr, c: nc };
    const td = cellEl(nr, nc);
    if (td) {
      td.classList.add("is-sel");
      if (focus) td.focus({ preventScroll: false });
    }
    updateTools();
  }

  function startEdit(td, sheetName, ref, value, initial = null) {
    if (td.querySelector("input")) return;
    const input = h("input", { class: "nyx-cell-input", "aria-label": `edit ${ref}` });
    const key = `${sheetName}!${ref}`;
    input.value = initial !== null ? initial : state.dirty.has(key) ? state.dirty.get(key).value : value === null || value === undefined ? "" : String(value);
    const original = td.textContent;
    clear(td).append(input);
    input.focus();
    if (initial === null) input.select();
    let done = false;
    const finish = (commit, move = 0) => {
      if (done) return;
      done = true;
      const next = input.value;
      if (commit && next !== (value === null || value === undefined ? "" : String(value))) {
        state.dirty.set(key, { sheet: sheetName, cell: ref, value: next });
        td.classList.add("is-dirty");
        td.textContent = next;
      } else {
        td.textContent = commit ? next || original : original;
      }
      updateDirty();
      td.focus();
      if (move && state.sel) select(state.sel.r + move, state.sel.c);
    };
    input.addEventListener("keydown", (event) => {
      event.stopPropagation(); // typing in the cell never triggers page shortcuts
      if (event.key === "Enter") {
        event.preventDefault();
        finish(true, 1);
      }
      if (event.key === "Tab") {
        event.preventDefault();
        finish(true);
        if (state.sel) select(state.sel.r, state.sel.c + (event.shiftKey ? -1 : 1));
      }
      if (event.key === "Escape") finish(false);
    });
    input.addEventListener("blur", () => finish(true));
  }

  function clearCell(r, c) {
    const ref = `${colName(c)}${r + 1}`;
    const name = sheet().name;
    state.dirty.set(`${name}!${ref}`, { sheet: name, cell: ref, value: "" });
    const td = cellEl(r, c);
    if (td) {
      td.textContent = "";
      td.classList.add("is-dirty");
    }
    updateDirty();
  }

  function onCellKey(event, r, c, td, ref, value) {
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    const key = event.key;
    const moves = { ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1], PageUp: [-20, 0], PageDown: [20, 0] };
    if (moves[key]) {
      event.preventDefault();
      select(r + moves[key][0], c + moves[key][1]);
    } else if (key === "Home") {
      event.preventDefault();
      select(r, 0);
    } else if (key === "End") {
      event.preventDefault();
      select(r, width() - 1);
    } else if (key === "Tab") {
      event.preventDefault();
      select(r, c + (event.shiftKey ? -1 : 1));
    } else if (key === "Enter" || key === "F2") {
      event.preventDefault();
      startEdit(td, sheet().name, ref, value);
    } else if (key === "Delete" || key === "Backspace") {
      event.preventDefault();
      clearCell(r, c);
    } else if (key.length === 1 && key !== " ") {
      event.preventDefault(); // type to replace, like a spreadsheet (page shortcuts see defaultPrevented)
      startEdit(td, sheet().name, ref, value, key);
    }
  }

  function renderGrid() {
    clear(els.grid);
    const current = sheet();
    if (!current) return;
    const rows = current.rows || [];
    const cols = width();
    const head = h("tr", {}, h("th", { class: "nyx-rowhead" }, ""), Array.from({ length: cols }, (_, i) => h("th", { dataset: { c: String(i) }, scope: "col" }, colName(i))));
    const body = h("tbody");
    rows.forEach((row, r) => {
      const tr = h("tr", { class: r === 0 ? "nyx-header" : "" }, h("td", { class: "nyx-rowhead", dataset: { r: String(r), rowhead: "" } }, String(r + 1)));
      for (let c = 0; c < cols; c += 1) {
        const value = row[c];
        const ref = `${colName(c)}${r + 1}`;
        const key = `${current.name}!${ref}`;
        const dirty = state.dirty.get(key);
        const td = h("td", { tabindex: "-1", class: `${typeof value === "number" ? "is-num" : ""} ${dirty ? "is-dirty" : ""}`, title: ref, dataset: { r: String(r), c: String(c) } }, dirty ? dirty.value : display(value));
        td.addEventListener("mousedown", () => select(r, c, { focus: false }));
        td.addEventListener("focus", () => {
          if (!state.sel || state.sel.r !== r || state.sel.c !== c) select(r, c, { focus: false });
        });
        td.addEventListener("dblclick", () => startEdit(td, current.name, ref, value));
        td.addEventListener("keydown", (event) => onCellKey(event, r, c, td, ref, value));
        tr.append(td);
      }
      body.append(tr);
    });
    els.grid.append(h("table", { class: "nyx-grid", role: "grid", "aria-label": `sheet ${current.name}` }, h("thead", {}, head), body));
    const first = cellEl(state.sel ? state.sel.r : 0, state.sel ? state.sel.c : 0);
    if (first) first.tabIndex = 0;
    if (state.sel) select(state.sel.r, state.sel.c, { focus: false });
    const shown = Math.max(0, rows.length - 1);
    els.note.textContent = current.truncated
      ? `showing the first ${shown} data rows of ${Math.max(0, current.total_rows - 1)} — edits, row/column changes, AI and analysis use the whole file · right-click a cell for more`
      : `${shown} data rows · ${cols} columns · type or double-click to edit · right-click a cell for rows / columns · ? for shortcuts`;
    updateTools();
  }

  async function open(id, keepSheet = false) {
    try {
      const result = await api(`/api/office/files/${id}`);
      state.file = result.file;
      state.preview = result.preview;
      if (!keepSheet) {
        state.sheet = 0;
        state.sel = null;
      }
      state.sheet = Math.min(state.sheet, result.preview.sheets.length - 1);
      state.dirty.clear();
      updateDirty();
      setHeader(main, result.file);
      els.empty.hidden = true;
      els.tools.hidden = false;
      els.full.disabled = false;
      els.analyze.disabled = !result.file.ai_access;
      enableAi(main, result.file);
      renderTabs();
      renderGrid();
      renderVersions(els.versions, result.file, result.versions, () => open(id, true));
    } catch (err) {
      errorToast(err, "cannot open spreadsheet");
    }
  }

  // one batch: pending cell edits first, then the structural change -> one new version, all-or-nothing
  async function runOps(ops, note, { moveSel = null } = {}) {
    if (!has() || state.busy) return false;
    const pending = Array.from(state.dirty.values()).map((d) => ({ op: "set_cell", sheet: d.sheet, cell: d.cell, value: d.value }));
    state.busy = true;
    try {
      const result = await api(`/api/office/files/${state.file.id}/ops`, {
        method: "POST",
        body: { ops: [...pending, ...ops], note: pending.length ? `${note} + ${pending.length} cell edit(s)` : note, expect_version: state.file.versions },
      });
      toast(`saved as v${result.version}${pending.length ? ` (with ${pending.length} pending cell edit${pending.length > 1 ? "s" : ""})` : ""}`, "ok");
      if (moveSel) state.sel = moveSel;
      await open(state.file.id, true);
      if (state.sel) select(state.sel.r, state.sel.c);
      return true;
    } catch (err) {
      const problems = err.data && err.data.detail && err.data.detail.problems;
      errorToast(problems ? new Error(problems.slice(0, 3).join("; ")) : err, "nothing was saved");
      return false;
    } finally {
      state.busy = false;
    }
  }

  async function structural(action, at = state.sel) {
    if (!has() || !at) {
      toast("select a cell first", "info");
      return;
    }
    const name = sheet().name;
    const { r, c } = at;
    if (action === "row-above" || action === "row-below") {
      if (action === "row-above" && r < 1) {
        toast("row 1 is the header - insert below it", "info");
        return;
      }
      const before = action === "row-above" ? r + 1 : r + 2;
      await runOps([{ op: "insert_rows", sheet: name, before, count: 1 }], `row inserted at ${before}`, { moveSel: { r: before - 1, c } });
    } else if (action === "col-left" || action === "col-right") {
      const label = await promptDialog({ title: "new column", label: "header name (empty = automatic)", value: "" });
      if (label === null) return;
      const index = action === "col-left" ? c : c + 1;
      const op = { op: "insert_column", sheet: name, before: colName(index) };
      if (label.trim()) op.name = label.trim();
      await runOps([op], `column inserted at ${colName(index)}`, { moveSel: { r, c: index } });
    } else if (action === "row-delete") {
      if (r < 1) {
        toast("the header row cannot be deleted", "info");
        return;
      }
      if (!(await confirmDialog({ title: "delete row", text: `Delete row ${r + 1}? (Restorable from the versions panel.)`, confirm: "delete row", danger: true }))) return;
      await runOps([{ op: "delete_rows", sheet: name, rows: [r + 1] }], `row ${r + 1} deleted`, { moveSel: { r: Math.max(1, r - 1), c } });
    } else if (action === "col-delete") {
      const header = (sheet().rows[0] || [])[c];
      if (!(await confirmDialog({ title: "delete column", text: `Delete column ${colName(c)}${header ? ` “${header}”` : ""}? Formulas that used it show #REF!. (Restorable from the versions panel.)`, confirm: "delete column", danger: true }))) return;
      await runOps([{ op: "delete_column", sheet: name, name: colName(c) }], `column ${colName(c)} deleted`, { moveSel: { r, c: Math.max(0, c - 1) } });
    } else if (action === "sort-asc" || action === "sort-desc") {
      await runOps([{ op: "sort", sheet: name, by: colName(c), descending: action === "sort-desc" }], `sorted by ${colName(c)}`);
    } else if (action === "rename") {
      const header = (sheet().rows[0] || [])[c];
      const next = await promptDialog({ title: "rename column", label: "header", value: header === null || header === undefined ? "" : String(header) });
      if (!next || next === header) return;
      await runOps([{ op: "rename_column", sheet: name, from: colName(c), to: next }], `column ${colName(c)} renamed`);
    }
  }

  els.discard.addEventListener("click", () => {
    state.dirty.clear();
    updateDirty();
    renderGrid();
  });
  async function saveEdits() {
    if (!state.file || !state.dirty.size) return;
    els.save.disabled = true;
    await runOps([], "cell edits").catch(() => null);
    els.save.disabled = false;
  }
  els.save.addEventListener("click", saveEdits);
  for (const button of els.tools.querySelectorAll("button[data-grid]")) button.addEventListener("click", () => structural(button.dataset.grid));
  const toggleFull = fullscreenToggle(els.stage, {
    onChange: (on) => {
      els.full.setAttribute("aria-pressed", String(on));
      if (state.sel) select(state.sel.r, state.sel.c);
    },
  });
  els.full.addEventListener("click", toggleFull);

  // right-click: cells, the row numbers and the column letters
  onLeave(contextMenu(els.grid, "td, th[data-c]", (el) => {
    if (!has()) return null;
    if ("rowhead" in el.dataset) {
      const r = Number(el.dataset.r);
      select(r, state.sel ? state.sel.c : 0, { focus: false });
      return [
        { label: "insert row above", icon: "add-row", hint: "alt+shift+arrowup", disabled: r < 1, action: () => structural("row-above", { r, c: 0 }) },
        { label: "insert row below", icon: "add-row", hint: "alt+shift+arrowdown", action: () => structural("row-below", { r, c: 0 }) },
        "-",
        { label: "delete row", icon: "delete-row", hint: "alt+shift+delete", danger: true, disabled: r < 1, action: () => structural("row-delete", { r, c: 0 }) },
      ];
    }
    if (el.tagName === "TH") {
      const c = Number(el.dataset.c);
      return [
        { label: "insert column left", icon: "add-column", hint: "alt+shift+arrowleft", action: () => structural("col-left", { r: 0, c }) },
        { label: "insert column right", icon: "add-column", hint: "alt+shift+arrowright", action: () => structural("col-right", { r: 0, c }) },
        { label: "rename column…", icon: "edit", action: () => structural("rename", { r: 0, c }) },
        "-",
        { label: "sort A → Z / smallest first", icon: "sort-up", action: () => structural("sort-asc", { r: 0, c }) },
        { label: "sort Z → A / largest first", icon: "sort-down", action: () => structural("sort-desc", { r: 0, c }) },
        "-",
        { label: "delete column", icon: "delete-column", hint: "alt+shift+backspace", danger: true, disabled: width() <= 1, action: () => structural("col-delete", { r: 0, c }) },
      ];
    }
    if (el.dataset.r === undefined) return null;
    const r = Number(el.dataset.r);
    const c = Number(el.dataset.c);
    select(r, c, { focus: false });
    const ref = `${colName(c)}${r + 1}`;
    const value = ((sheet().rows[r] || [])[c]);
    return [
      { label: `edit ${ref}`, icon: "edit", hint: "f2", action: () => startEdit(el, sheet().name, ref, value) },
      { label: "clear", icon: "erase", hint: "delete", action: () => clearCell(r, c) },
      { label: "copy value", icon: "copy", action: () => copyText(display(value)) },
      "-",
      { label: "insert row above", icon: "add-row", hint: "alt+shift+arrowup", disabled: r < 1, action: () => structural("row-above", { r, c }) },
      { label: "insert row below", icon: "add-row", hint: "alt+shift+arrowdown", action: () => structural("row-below", { r, c }) },
      { label: "insert column left", icon: "add-column", hint: "alt+shift+arrowleft", action: () => structural("col-left", { r, c }) },
      { label: "insert column right", icon: "add-column", hint: "alt+shift+arrowright", action: () => structural("col-right", { r, c }) },
      "-",
      { label: "sort by this column (A → Z)", icon: "sort-up", action: () => structural("sort-asc", { r, c }) },
      { label: "sort by this column (Z → A)", icon: "sort-down", action: () => structural("sort-desc", { r, c }) },
      r === 0 ? { label: "rename column…", icon: "edit", action: () => structural("rename", { r, c }) } : null,
      "-",
      { label: "delete row", icon: "delete-row", hint: "alt+shift+delete", danger: true, disabled: r < 1, action: () => structural("row-delete", { r, c }) },
      { label: "delete column", icon: "delete-column", hint: "alt+shift+backspace", danger: true, disabled: width() <= 1, action: () => structural("col-delete", { r, c }) },
    ];
  }, { title: (el) => (el.tagName === "TH" ? `column ${el.textContent}` : "rowhead" in el.dataset ? `row ${Number(el.dataset.r) + 1}` : `${colName(Number(el.dataset.c))}${Number(el.dataset.r) + 1}`) }));

  const ready = () => has();
  onLeave(register("Excel", [
    { keys: "mod+s", label: "save pending cell edits", allowInInput: true, when: () => state.dirty.size > 0, action: saveEdits },
    { keys: "alt+shift+arrowup", label: "insert a row above the selection", when: ready, action: () => structural("row-above") },
    { keys: "alt+shift+arrowdown", label: "insert a row below the selection", when: ready, action: () => structural("row-below") },
    { keys: "alt+shift+arrowleft", label: "insert a column left of the selection", when: ready, action: () => structural("col-left") },
    { keys: "alt+shift+arrowright", label: "insert a column right of the selection", when: ready, action: () => structural("col-right") },
    { keys: "alt+shift+delete", label: "delete the selected row", when: ready, action: () => structural("row-delete") },
    { keys: "alt+shift+backspace", label: "delete the selected column", when: ready, action: () => structural("col-delete") },
    { keys: "f", label: "fullscreen grid (when no cell is focused)", when: ready, action: toggleFull },
    { keys: "mod+home", label: "go to A1", when: ready, action: () => select(0, 0) },
    { keys: ["arrowup", "arrowdown", "arrowleft", "arrowright"], label: "move between cells (Tab / Shift+Tab too)", when: () => false, action: () => null },
    { keys: ["enter", "f2"], label: "edit the selected cell (or just start typing)", when: () => false, action: () => null },
    { keys: "delete", label: "clear the selected cell", when: () => false, action: () => null },
  ]));
  els.save.title = withHint("save the pending cell edits", "mod+s");
  els.full.title = withHint("fullscreen grid", "f");
  for (const [action, keys, label] of [["row-above", "alt+shift+arrowup", "insert row above"], ["row-below", "alt+shift+arrowdown", "insert row below"],
    ["col-left", "alt+shift+arrowleft", "insert column left"], ["col-right", "alt+shift+arrowright", "insert column right"],
    ["row-delete", "alt+shift+delete", "delete row"], ["col-delete", "alt+shift+backspace", "delete column"]]) {
    const button = els.tools.querySelector(`[data-grid="${action}"]`);
    if (button) button.title = withHint(label, keys);
  }

  function renderAnalysis(result) {
    els.analysis.hidden = false;
    const meta = main.querySelector("#analysis-meta");
    meta.textContent = `${result.rows} rows × ${result.columns} columns · sheet ${result.sheet}` +
      (result.narrative_provider ? ` · briefing by ${result.narrative_provider}` : "");
    renderInto(main.querySelector("#analysis-narrative"), result.narrative || "");
    const charts = clear(main.querySelector("#analysis-charts"));
    for (const insight of result.insights) {
      if (!insight.chart) continue;
      charts.append(h("div", { class: "space-y-1" }, h("p", { class: "text-[12px] text-dim" }, insight.text), renderChart(insight.chart)));
    }
    if (!result.useful) charts.append(h("p", { class: "text-mute" }, "No pattern strong enough to chart — see the column profile below."));
    const columns = clear(main.querySelector("#analysis-columns"));
    columns.append(h("table", { class: "nyx-table" },
      h("thead", {}, h("tr", {}, ["column", "type", "missing", "unique", "summary"].map((t) => h("th", {}, t)))),
      h("tbody", {}, result.column_info.map((col) => h("tr", {},
        h("td", {}, col.name), h("td", {}, col.kind), h("td", { class: "tabular-nums" }, String(col.missing)), h("td", { class: "tabular-nums" }, String(col.unique)),
        h("td", { class: "text-dim" }, col.kind === "number" ? `mean ${display(col.mean)} · median ${display(col.median)} · ${display(col.min)}…${display(col.max)}`
          : col.kind === "category" ? (col.top || []).map((t) => `${t[0]} (${t[1]})`).join(", ")
            : col.kind === "date" ? `${col.min || ""} → ${col.max || ""}` : "text"))))));
  }

  els.analyze.addEventListener("click", async () => {
    if (!state.file) return;
    const current = sheet();
    els.analyze.disabled = true;
    els.analysis.hidden = false;
    renderInto(main.querySelector("#analysis-narrative"), "_analysing with pandas…_");
    clear(main.querySelector("#analysis-charts"));
    try {
      const { job_id: jobId } = await api(`/api/office/files/${state.file.id}/analyze`, { method: "POST", body: { sheet: current ? current.name : null } });
      new JobStream(jobId, {
        progress: (d) => renderInto(main.querySelector("#analysis-narrative"), `_${d.note || "working"}…_`),
        result: (r) => renderAnalysis(r.analysis),
        error: (d) => renderInto(main.querySelector("#analysis-narrative"), `✗ ${(d && d.error) || "analysis failed"}`),
        end: () => {
          els.analyze.disabled = false;
        },
      });
    } catch (err) {
      errorToast(err, "analysis failed");
      els.analyze.disabled = false;
    }
  });

  wireNew(main.querySelector("#file-new"), "xlsx");
  wireAiForm(main, () => state.file, () => open(state.file.id, true));
  wireGenerate(main, "xlsx", main.querySelector("#gen-status"));
  loadSuggestions(main.querySelector("#ai-suggestions"), main.querySelector("#ai-instruction"));
  const reloadList = () => loadFileList(els.list, "xlsx", data.file_id);
  await reloadList();
  fileListMenu(els.list, "xlsx", { currentId: data.file_id, reload: reloadList });
  if (data.file_id) await open(data.file_id);
  else enableAi(main, null);
}
