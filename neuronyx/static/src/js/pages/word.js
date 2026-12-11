// Word app: paper view of a .docx in its own design, Markdown editing (versioned) with table tools, AI edits as
// all-or-nothing op batches, the design dialog (themes / page colour / FLUX or attached background), a
// fullscreen reading view, right-click menus and keyboard shortcuts.
import { api, confirmDialog, copyText, errorToast, onLeave, promptDialog, toast } from "../core.js";
import { contextMenu } from "../contextmenu.js";
import { renderInto } from "../md.js";
import { register, withHint } from "../shortcuts.js";
import {
  applyAppearance, enableAi, fileListMenu, fullscreenToggle, loadFileList, loadSuggestions, openDesign, renderVersions, setHeader, wireAiForm, wireGenerate, wireNew,
} from "../office-common.js";

// ------------------------------------------------------ Markdown table tools
function lineStart(text, pos) {
  const at = text.lastIndexOf("\n", Math.max(0, pos - 1));
  return at < 0 ? 0 : at + 1;
}

function lineEnd(text, pos) {
  const at = text.indexOf("\n", pos);
  return at < 0 ? text.length : at;
}

const isTableLine = (line) => line.trim().startsWith("|");

function cellsOf(line) {
  let body = line.trim();
  if (body.startsWith("|")) body = body.slice(1);
  if (body.endsWith("|")) body = body.slice(0, -1);
  return body.split("|").map((cell) => cell.trim());
}

function isSeparator(cells) {
  return cells.length > 0 && cells.every((cell) => cell.length > 0 && Array.from(cell).every((ch) => ch === "-" || ch === ":" || ch === " "));
}

const rowText = (cells) => `| ${cells.join(" | ")} |`;

// The Markdown table around the caret: { start, end, rows: [cells...], row, col } or null.
export function tableAt(text, pos) {
  const firstLine = lineStart(text, pos);
  if (!isTableLine(text.slice(firstLine, lineEnd(text, pos)))) return null;
  let start = firstLine;
  while (start > 0) {
    const prev = lineStart(text, start - 1);
    if (!isTableLine(text.slice(prev, start - 1))) break;
    start = prev;
  }
  let end = lineEnd(text, pos);
  while (end < text.length) {
    const nextEnd = lineEnd(text, end + 1);
    if (!isTableLine(text.slice(end + 1, nextEnd))) break;
    end = nextEnd;
  }
  const lines = text.slice(start, end).split("\n");
  const rows = lines.map(cellsOf);
  const row = text.slice(start, firstLine).split("\n").length - 1;
  const before = text.slice(firstLine, pos);
  const col = Math.max(0, Array.from(before).filter((ch) => ch === "|").length - 1);
  return { start, end, rows, row, col: Math.min(col, Math.max(0, rows[row].length - 1)) };
}

function rebuild(rows) {
  const width = Math.max(...rows.map((r) => r.length));
  return rows.map((cells) => {
    const full = cells.concat(Array(width - cells.length).fill(""));
    return rowText(isSeparator(cells) ? full.map((c) => c || "---") : full);
  }).join("\n");
}

export function tableEdit(text, pos, action, options = {}) {
  if (action === "insert") {
    const cols = Math.max(1, Math.min(12, options.cols || 3));
    const count = Math.max(1, Math.min(50, options.rows || 2));
    const header = Array.from({ length: cols }, (_, i) => `Column ${i + 1}`);
    const lines = [rowText(header), rowText(Array(cols).fill("---")), ...Array.from({ length: count }, () => rowText(Array(cols).fill("")))];
    const at = lineEnd(text, pos);
    const before = text.slice(0, at);
    const lead = before.length === 0 ? "" : before.endsWith("\n\n") ? "" : before.endsWith("\n") ? "\n" : "\n\n";
    const insert = `${lead}${lines.join("\n")}\n`;
    return { text: before + insert + text.slice(at), caret: before.length + lead.length + 2 };
  }
  const table = tableAt(text, pos);
  if (!table) return null;
  const rows = table.rows.map((r) => r.slice());
  const sepIndex = rows.findIndex(isSeparator);
  const width = Math.max(...rows.map((r) => r.length));
  let caretRow = table.row;
  if (action === "row-below" || action === "row-above") {
    let at = action === "row-below" ? table.row + 1 : table.row;
    if (sepIndex >= 0 && at <= sepIndex) at = sepIndex + 1; // never between the header and its separator
    rows.splice(at, 0, Array(width).fill(""));
    caretRow = at;
  } else if (action === "col-right" || action === "col-left") {
    const at = action === "col-right" ? table.col + 1 : table.col;
    rows.forEach((cells, i) => cells.splice(at, 0, i === sepIndex ? "---" : i === 0 && sepIndex === 1 ? "New" : ""));
  } else if (action === "row-delete") {
    if (table.row === sepIndex || (sepIndex >= 0 && table.row < sepIndex)) return null; // keep the header
    rows.splice(table.row, 1);
    caretRow = Math.max(0, Math.min(caretRow, rows.length - 1));
  } else if (action === "col-delete") {
    if (width <= 1) return null;
    rows.forEach((cells) => cells.splice(table.col, 1));
  } else return null;
  const built = rebuild(rows);
  const head = text.slice(0, table.start);
  const lines = built.split("\n");
  const caret = head.length + lines.slice(0, caretRow).reduce((sum, line) => sum + line.length + 1, 0) + 2;
  return { text: head + built + text.slice(table.end), caret: Math.min(caret, head.length + built.length) };
}

export async function init(main, data) {
  const els = {
    list: main.querySelector("#file-list"),
    stage: main.querySelector("#doc-stage"),
    paper: main.querySelector("#doc-paper"),
    empty: main.querySelector("#doc-empty"),
    editor: main.querySelector("#doc-editor"),
    markdown: main.querySelector("#doc-markdown"),
    edit: main.querySelector("#doc-edit"),
    save: main.querySelector("#doc-save"),
    cancel: main.querySelector("#doc-cancel"),
    design: main.querySelector("#doc-design"),
    full: main.querySelector("#doc-fullscreen"),
    versions: main.querySelector("#versions"),
  };
  const state = { file: null, preview: null, look: null, editing: false };
  const has = () => !!state.file;

  function setEditing(on) {
    state.editing = on;
    els.editor.hidden = !on;
    els.paper.hidden = on || !state.file;
    els.save.hidden = !on;
    els.cancel.hidden = !on;
    els.edit.hidden = on;
    if (on) {
      els.markdown.value = state.preview.markdown;
      els.markdown.focus();
    }
  }

  async function open(id) {
    try {
      const result = await api(`/api/office/files/${id}`);
      state.file = result.file;
      state.preview = result.preview;
      state.look = result.preview.appearance;
      setHeader(main, result.file);
      applyAppearance(main, state.look, "docx");
      els.empty.hidden = true;
      els.paper.hidden = false;
      renderInto(els.paper, result.preview.markdown || "_(empty document)_");
      for (const button of [els.edit, els.design, els.full]) button.disabled = false;
      enableAi(main, result.file);
      renderVersions(els.versions, result.file, result.versions, () => open(id));
      setEditing(false);
    } catch (err) {
      errorToast(err, "cannot open document");
    }
  }

  async function save() {
    if (!state.file || !state.editing) return;
    els.save.disabled = true;
    try {
      const result = await api(`/api/office/files/${state.file.id}/markdown`, {
        method: "POST",
        body: { markdown: els.markdown.value, expect_version: state.file.versions },
      });
      toast(`saved as v${result.version}`, "ok");
      await open(state.file.id);
    } catch (err) {
      errorToast(err, "save failed");
    } finally {
      els.save.disabled = false;
    }
  }

  async function cancel() {
    if (state.editing && els.markdown.value !== state.preview.markdown
      && !(await confirmDialog({ title: "discard changes", text: "Close the editor and drop your unsaved changes?", confirm: "discard", danger: true }))) return;
    setEditing(false);
  }

  function replaceAll(result) {
    if (!result) return false;
    const area = els.markdown;
    area.focus();
    area.setSelectionRange(0, area.value.length);
    // execCommand keeps the browser's undo history; setRangeText is the fallback
    if (!document.execCommand || !document.execCommand("insertText", false, result.text)) area.setRangeText(result.text, 0, area.value.length, "end");
    area.setSelectionRange(result.caret, result.caret);
    return true;
  }

  async function table(action) {
    if (!state.editing) return;
    const area = els.markdown;
    if (action === "insert") {
      const size = await promptDialog({ title: "insert table", label: "columns × rows (e.g. 3x4)", value: "3x3" });
      if (!size) return;
      const parts = size.toLowerCase().split("x").map((v) => Number(v.trim()));
      replaceAll(tableEdit(area.value, area.selectionStart, "insert", { cols: parts[0] || 3, rows: parts[1] || 3 }));
      return;
    }
    if (!replaceAll(tableEdit(area.value, area.selectionStart, action))) toast("put the cursor inside a table row first", "info");
  }

  for (const button of main.querySelectorAll("[data-table]")) button.addEventListener("click", () => table(button.dataset.table));

  const toggleFull = fullscreenToggle(els.stage, {
    onChange: (on) => {
      els.full.setAttribute("aria-pressed", String(on));
    },
  });
  const design = () => has() && openDesign({ kind: "docx", file: state.file, look: state.look, onSaved: () => open(state.file.id) });

  els.edit.addEventListener("click", () => state.file && setEditing(true));
  els.cancel.addEventListener("click", cancel);
  els.save.addEventListener("click", save);
  els.design.addEventListener("click", design);
  els.full.addEventListener("click", toggleFull);

  // right-click: the page, and table rows inside the editor (elsewhere in the editor the browser menu stays)
  onLeave(contextMenu(els.paper, null, () => (has() ? [
    { label: "edit", icon: "edit", hint: "e", action: () => setEditing(true) },
    { label: "design…", icon: "color-palette", hint: "d", action: design },
    { label: "fullscreen reading", icon: "full-screen", hint: "f", action: toggleFull },
    "-",
    { label: "copy all text", icon: "copy", action: () => copyText(els.paper.innerText) },
    { label: "download .docx", icon: "download", href: `/api/office/files/${state.file.id}/download` },
  ] : null), { title: () => (state.file ? state.file.name : "") }));
  els.markdown.dataset.menuInInput = "";
  onLeave(contextMenu(els.markdown, null, () => {
    const area = els.markdown;
    if (!tableAt(area.value, area.selectionStart)) return null; // not in a table: the browser's own menu
    return [
      { header: "table" },
      { label: "insert row above", icon: "add-row", hint: "alt+shift+arrowup", action: () => table("row-above") },
      { label: "insert row below", icon: "add-row", hint: "alt+shift+arrowdown", action: () => table("row-below") },
      { label: "insert column left", icon: "add-column", hint: "alt+shift+arrowleft", action: () => table("col-left") },
      { label: "insert column right", icon: "add-column", hint: "alt+shift+arrowright", action: () => table("col-right") },
      "-",
      { label: "delete row", icon: "delete-row", hint: "alt+shift+delete", danger: true, action: () => table("row-delete") },
      { label: "delete column", icon: "delete-column", hint: "alt+shift+backspace", danger: true, action: () => table("col-delete") },
    ];
  }, { title: "Shift + right-click for the browser menu" }));

  const editing = () => state.editing;
  const reading = () => has() && !state.editing;
  onLeave(register("Word", [
    { keys: "e", label: "edit the document (Markdown)", when: reading, action: () => setEditing(true) },
    { keys: "mod+s", label: "save a new version", allowInInput: true, when: editing, action: save },
    { keys: "escape", label: "close the editor", allowInInput: true, when: editing, action: cancel },
    { keys: "d", label: "design: theme, page colour, background picture", when: has, action: design },
    { keys: "f", label: "fullscreen reading view", when: reading, action: toggleFull },
    { keys: "alt+shift+t", label: "insert a table", allowInInput: true, when: editing, action: () => table("insert") },
    { keys: "alt+shift+arrowdown", label: "table: insert row below", allowInInput: true, when: editing, action: () => table("row-below") },
    { keys: "alt+shift+arrowup", label: "table: insert row above", allowInInput: true, when: editing, action: () => table("row-above") },
    { keys: "alt+shift+arrowright", label: "table: insert column right", allowInInput: true, when: editing, action: () => table("col-right") },
    { keys: "alt+shift+arrowleft", label: "table: insert column left", allowInInput: true, when: editing, action: () => table("col-left") },
    { keys: "alt+shift+delete", label: "table: delete row", allowInInput: true, when: editing, action: () => table("row-delete") },
    { keys: "alt+shift+backspace", label: "table: delete column", allowInInput: true, when: editing, action: () => table("col-delete") },
  ]));
  els.design.title = withHint("design", "d");
  els.full.title = withHint("fullscreen reading view", "f");
  els.edit.title = withHint("edit", "e");
  els.save.title = withHint("save version", "mod+s");

  wireNew(main.querySelector("#file-new"), "docx");
  wireAiForm(main, () => state.file, () => open(state.file.id));
  wireGenerate(main, "docx", main.querySelector("#gen-status"));
  loadSuggestions(main.querySelector("#ai-suggestions"), main.querySelector("#ai-instruction"));
  const reloadList = () => loadFileList(els.list, "docx", data.file_id);
  await reloadList();
  fileListMenu(els.list, "docx", { currentId: data.file_id, reload: reloadList });
  if (data.file_id) await open(data.file_id);
  else enableAi(main, null);
}
