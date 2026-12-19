import { api, clear, confirmDialog, copyText, errorToast, fmtRelative, h, icon, promptDialog, toast } from "../core.js";
import { renderInto } from "../md.js";
import { contextMenu, moreButton } from "../contextmenu.js";
import { cursorParam, pager } from "../pager.js";
import { register } from "../shortcuts.js";
import { navigate } from "../app.js";

// One of the three lists (its parent element scrolls). Rows are kept by id, so the menus work on every loaded page.
// update() and drop() change one row where it is; refresh() is for a change that gives a row another place in the order.
function rowList(el, { path, key, row, empty }) {
  const rows = new Map(); // id -> { item, li }
  const nothing = () => h("li", { class: "text-mute" }, empty());
  const list = pager({
    after: el,
    load: (cursor, signal) => api(path() + cursorParam(cursor), { signal }),
    render: (data, first) => {
      if (first) {
        clear(el);
        rows.clear();
      }
      for (const item of data[key]) {
        const id = String(item.id);
        if (rows.has(id)) rows.get(id).li.remove(); // it moved down since its page was loaded: here is where it belongs now
        const li = row(item);
        rows.set(id, { item, li });
        el.append(li);
      }
      if (!rows.size) el.append(nothing());
    },
  });
  return {
    get: (id) => rows.get(String(id)).item,
    refresh: list.refresh,
    open() {
      el.parentElement.scrollTop = 0;
      return list.reset();
    },
    update(item) {
      const old = rows.get(String(item.id));
      if (!old) return list.refresh();
      const li = row(item);
      const focused = old.li.contains(document.activeElement);
      old.li.replaceWith(li);
      rows.set(String(item.id), { item, li });
      if (focused) li.querySelector("input, button").focus({ preventScroll: true });
      return null;
    },
    drop(id) {
      const old = rows.get(String(id));
      if (!old) return;
      old.li.remove();
      rows.delete(String(id));
      if (!rows.size && list.done) el.append(nothing());
    },
  };
}

export async function init(main) {
  const todoList = main.querySelector("#todo-list");
  const reminderList = main.querySelector("#reminder-list");
  const noteList = main.querySelector("#note-list");
  let show = "open";
  let editing = null;
  const copied = (text) => copyText(text).then(() => toast("copied", "ok", 1200));

  // --------------------------------------------------------------- tasks
  const todos = rowList(todoList, {
    path: () => `/api/todos?show=${show}&limit=50`,
    key: "todos",
    empty: () => (show === "open" ? "all clear ✓" : "nothing here"),
    row: (todo) => {
      const box = h("input", { type: "checkbox", class: "nyx-check", checked: todo.done, "aria-label": "done" });
      box.addEventListener("change", () => patchTodo(todo, { done: box.checked }).catch((err) => {
        errorToast(err);
        return todos.refresh(); // the box shows what was not saved
      }));
      const prio = ["", "text-bad", "text-dim", "text-mute"][todo.priority];
      return h("li", { class: "group flex items-center gap-2 border border-transparent px-1 py-1 hover:border-line", dataset: { todoId: String(todo.id) } }, box,
        h("span", { class: `min-w-0 flex-1 truncate ${todo.done ? "text-mute line-through" : ""}` }, todo.title),
        todo.source === "ai" ? h("span", { class: "nyx-badge nyx-badge-arch" }, "ai") : null,
        h("span", { class: `text-[10px] ${prio}` }, ["", "!!!", "!!", "!"][todo.priority]),
        h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm opacity-0 group-hover:opacity-100", type: "button", "aria-label": "delete",
          onclick: () => deleteTodo(todo).catch(errorToast) }, icon("trash", { size: 13 })),
        moreButton(() => todoItems(todo), { title: todo.title, label: `more options for ${todo.title}`, cls: "nyx-more-inline" }));
    },
  });

  async function patchTodo(todo, body, note = "") {
    const view = show;
    const saved = await api(`/api/todos/${todo.id}`, { method: "PATCH", body });
    if (note) toast(note, "ok", 1200);
    if (body.priority || view !== show) await todos.refresh(); // another place in the order, or another list by now
    else if (view === "all" || saved.done === (view === "done")) await todos.update(saved);
    else todos.drop(todo.id); // ticked: it is not in this list any more
  }

  async function deleteTodo(todo) {
    await api(`/api/todos/${todo.id}`, { method: "DELETE" });
    todos.drop(todo.id);
  }

  function todoItems(todo) {
    const level = (value, label) => ({ label, checked: todo.priority === value, action: () => patchTodo(todo, { priority: value }, `priority: ${label}`) });
    return [
      { label: todo.done ? "mark as not done" : "mark as done", icon: "checked", action: () => patchTodo(todo, { done: !todo.done }) },
      { label: "edit…", icon: "edit", action: async () => {
        const title = await promptDialog({ title: "edit task", label: "task", value: todo.title });
        if (title && title.trim() && title.trim() !== todo.title) await patchTodo(todo, { title: title.trim().slice(0, 300) }, "saved");
      } },
      { header: "priority" },
      level(1, "high"), level(2, "normal"), level(3, "low"),
      "-",
      { label: "remind me about it…", icon: "alarm", action: () => {
        const form = main.querySelector("#reminder-form");
        form.elements.namedItem("text").value = todo.title;
        form.elements.namedItem("when").focus();
      } },
      { label: "copy text", icon: "copy", action: () => copied(todo.title) },
      "-",
      { label: "delete", icon: "trash", danger: true, action: () => deleteTodo(todo) },
    ];
  }

  // ----------------------------------------------------------- reminders
  const reminders = rowList(reminderList, {
    path: () => "/api/reminders?limit=50",
    key: "reminders",
    empty: () => "no reminders",
    row: (r) => h("li", { class: `flex items-center gap-2 ${r.delivered ? "text-mute" : ""}`, dataset: { reminderId: String(r.id) } },
      icon("alarm", { size: 14, color: r.delivered ? "566373" : "e3b341" }), h("span", { class: "min-w-0 flex-1 truncate" }, r.text),
      h("span", { class: "text-[11px] text-dim", title: r.remind_at }, fmtRelative(r.remind_at)),
      r.delivered ? h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", onclick: () => snoozeReminder(r, 10).catch(errorToast) }, "snooze") : null,
      h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", "aria-label": "delete", onclick: () => deleteReminder(r).catch(errorToast) }, icon("trash", { size: 13 }))),
  });

  async function snoozeReminder(r, minutes, label = "") {
    await api(`/api/reminders/${r.id}/snooze?minutes=${minutes}`, { method: "POST" });
    if (label) toast(`snoozed ${label}`, "ok", 1200);
    await reminders.refresh();
  }

  async function deleteReminder(r) {
    await api(`/api/reminders/${r.id}`, { method: "DELETE" });
    reminders.drop(r.id);
  }

  function reminderItems(r) {
    const snooze = (minutes, label) => ({ label: `snooze ${label}`, icon: "alarm", action: () => snoozeReminder(r, minutes, label) });
    return [
      snooze(10, "10 minutes"), snooze(60, "1 hour"), snooze(1440, "1 day"),
      "-",
      { label: "copy text", icon: "copy", action: () => copied(r.text) },
      { label: "delete", icon: "trash", danger: true, action: () => deleteReminder(r) },
    ];
  }

  // --------------------------------------------------------------- notes
  const notes = rowList(noteList, {
    path: () => "/api/notes?limit=50",
    key: "notes",
    empty: () => "no notes yet",
    row: (note) => {
      const body = h("div", { class: "nyx-md max-h-40 overflow-hidden text-[12.5px] text-dim" });
      renderInto(body, note.body);
      return h("li", { class: "nyx-card", dataset: { noteId: String(note.id) } },
        h("div", { class: "mb-1 flex items-center gap-2" }, note.pinned ? icon("pin", { size: 13, color: "e3b341" }) : null,
          h("strong", { class: "flex-1 truncate" }, note.title),
          h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", "aria-label": "edit note", onclick: () => openEditor(note).catch(errorToast) }, icon("edit", { size: 13 })),
          h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", "aria-label": "delete note", onclick: () => deleteNote(note).catch(errorToast) }, icon("trash", { size: 13 }))), body);
    },
  });

  // a card has only the start of a long note: whatever needs the text loads the note
  const wholeNote = (note) => (note.body_truncated ? api(`/api/notes/${note.id}`) : Promise.resolve(note));

  async function deleteNote(note) {
    if (!(await confirmDialog({ title: "delete note", text: `Delete "${note.title}"?`, confirm: "delete", danger: true }))) return;
    await api(`/api/notes/${note.id}`, { method: "DELETE" });
    notes.drop(note.id);
  }

  function noteItems(note) {
    return [
      { label: "edit", icon: "edit", action: () => openEditor(note) },
      { label: note.pinned ? "unpin" : "pin", icon: "pin", action: async () => {
        await api(`/api/notes/${note.id}`, { method: "PATCH", body: { pinned: !note.pinned } });
        await notes.refresh();
      } },
      { label: "copy as Markdown", icon: "copy", action: async () => copied(`# ${note.title}\n\n${(await wholeNote(note)).body}`) },
      { label: "ask NYX about this note", icon: "sparkling", action: async () => {
        const { body } = await wholeNote(note);
        navigate(`/chat?prompt=${encodeURIComponent(`About my note "${note.title}":\n\n${body.slice(0, 6000)}\n\n`)}`);
      } },
      "-",
      { label: "delete…", icon: "trash", danger: true, action: () => deleteNote(note) },
    ];
  }

  const offMenus = [
    contextMenu(todoList, "li[data-todo-id]", (li) => todoItems(todos.get(li.dataset.todoId)), { title: (li) => todos.get(li.dataset.todoId).title }),
    contextMenu(reminderList, "li[data-reminder-id]", (li) => reminderItems(reminders.get(li.dataset.reminderId)), { title: (li) => reminders.get(li.dataset.reminderId).text }),
    contextMenu(noteList, "li[data-note-id]", (li) => noteItems(notes.get(li.dataset.noteId)), { title: (li) => notes.get(li.dataset.noteId).title }),
  ];

  const editor = main.querySelector("#note-editor");
  const titleInput = main.querySelector("#note-title");
  const bodyInput = main.querySelector("#note-body");
  let opening = 0;
  async function openEditor(note = null) {
    opening += 1;
    const mine = opening;
    // always the note itself, never its card: saving writes back exactly what is in the editor
    const whole = note ? await api(`/api/notes/${note.id}`) : null;
    if (mine !== opening) return; // another note was opened meanwhile
    editing = whole;
    titleInput.value = whole ? whole.title : "";
    bodyInput.value = whole ? whole.body : "";
    editor.classList.remove("hidden");
    titleInput.focus();
  }
  main.querySelector("#note-new").addEventListener("click", () => openEditor());
  main.querySelector("#note-cancel").addEventListener("click", () => editor.classList.add("hidden"));
  main.querySelector("#note-save").addEventListener("click", async () => {
    const body = { title: titleInput.value || "Untitled", body: bodyInput.value };
    try {
      if (editing) await api(`/api/notes/${editing.id}`, { method: "PATCH", body });
      else await api("/api/notes", { method: "POST", body });
      editor.classList.add("hidden");
      toast("note saved", "ok");
      await notes.refresh();
    } catch (err) {
      errorToast(err);
    }
  });

  main.querySelector("#todo-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = new FormData(event.target);
    try {
      await api("/api/todos", { method: "POST", body: { title: String(form.get("title")), priority: Number(form.get("priority")) } });
      event.target.reset();
      toast("task added", "ok", 1200); // in a long list its place can be out of sight
      await todos.refresh();
    } catch (err) {
      errorToast(err);
    }
  });
  main.querySelector("#reminder-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = new FormData(event.target);
    try {
      const r = await api("/api/reminders", { method: "POST", body: { text: String(form.get("text")), when: String(form.get("when") || "in 30 minutes") } });
      toast(`reminder set for ${new Date(r.remind_at).toLocaleString()}`, "ok");
      event.target.reset();
      await reminders.refresh();
    } catch (err) {
      errorToast(err);
    }
  });
  for (const btn of main.querySelectorAll("[data-show]")) {
    btn.addEventListener("click", () => {
      show = btn.dataset.show;
      main.querySelectorAll("[data-show]").forEach((b) => b.classList.toggle("nyx-btn-ghost", b !== btn));
      todos.open();
    });
  }
  main.querySelector("#todo-clear").addEventListener("click", async () => {
    try {
      const r = await api("/api/todos/clear-done", { method: "POST" });
      toast(`removed ${r.removed} finished task(s)`);
    } catch (err) {
      errorToast(err);
    }
    await todos.refresh();
  });
  await Promise.all([todos.open(), reminders.open(), notes.open()]);
  if (location.hash === "#notes") main.querySelector("#notes")?.scrollIntoView();

  const editorOpen = () => !editor.classList.contains("hidden");
  const offKeys = register("Tasks & notes", [
    { keys: "t", label: "new task (focus the box)", action: () => main.querySelector("#todo-form [name='title']").focus() },
    { keys: "r", label: "new reminder (focus the box)", action: () => main.querySelector("#reminder-form [name='text']").focus() },
    { keys: "n", label: "new note", action: () => openEditor() },
    { keys: "mod+enter", label: "save the note being edited", allowInInput: true, when: editorOpen, action: () => main.querySelector("#note-save").click() },
    { keys: "escape", label: "close the note editor", allowInInput: true, when: editorOpen, action: () => editor.classList.add("hidden") },
  ]);
  return () => {
    offKeys();
    offMenus.forEach((off) => off());
  };
}
