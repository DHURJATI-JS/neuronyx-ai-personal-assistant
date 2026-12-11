import { api, clear, confirmDialog, copyText, errorToast, fmtRelative, h, icon, promptDialog, toast } from "../core.js";
import { renderInto } from "../md.js";
import { contextMenu, moreButton } from "../contextmenu.js";
import { register } from "../shortcuts.js";
import { navigate } from "../app.js";

export async function init(main) {
  const todoList = main.querySelector("#todo-list");
  const reminderList = main.querySelector("#reminder-list");
  const noteList = main.querySelector("#note-list");
  let show = "open";
  let editing = null;
  const todos = new Map();
  const reminders = new Map();
  const notes = new Map();
  const copied = (text) => copyText(text).then(() => toast("copied", "ok", 1200));

  async function loadTodos() {
    const data = await api(`/api/todos?show=${show}`);
    clear(todoList);
    todos.clear();
    for (const todo of data.todos) {
      todos.set(String(todo.id), todo);
      const box = h("input", { type: "checkbox", class: "nyx-check", checked: todo.done, "aria-label": "done" });
      box.addEventListener("change", async () => {
        await api(`/api/todos/${todo.id}`, { method: "PATCH", body: { done: box.checked } }).catch(errorToast);
        loadTodos();
      });
      const prio = ["", "text-bad", "text-dim", "text-mute"][todo.priority];
      todoList.append(h("li", { class: "group flex items-center gap-2 border border-transparent px-1 py-1 hover:border-line", dataset: { todoId: String(todo.id) } }, box,
        h("span", { class: `min-w-0 flex-1 truncate ${todo.done ? "text-mute line-through" : ""}` }, todo.title),
        todo.source === "ai" ? h("span", { class: "nyx-badge nyx-badge-arch" }, "ai") : null,
        h("span", { class: `text-[10px] ${prio}` }, ["", "!!!", "!!", "!"][todo.priority]),
        h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm opacity-0 group-hover:opacity-100", type: "button", "aria-label": "delete",
          onclick: async () => { await api(`/api/todos/${todo.id}`, { method: "DELETE" }).catch(errorToast); loadTodos(); } }, icon("trash", { size: 13 })),
        moreButton(() => todoItems(todo), { title: todo.title, label: `more options for ${todo.title}`, cls: "nyx-more-inline" })));
    }
    if (!data.todos.length) todoList.append(h("li", { class: "text-mute" }, show === "open" ? "all clear ✓" : "nothing here"));
  }

  async function loadReminders() {
    const data = await api("/api/reminders");
    clear(reminderList);
    reminders.clear();
    for (const r of data.reminders) {
      reminders.set(String(r.id), r);
      reminderList.append(h("li", { class: `flex items-center gap-2 ${r.delivered ? "text-mute" : ""}`, dataset: { reminderId: String(r.id) } },
        icon("alarm", { size: 14, color: r.delivered ? "566373" : "e3b341" }), h("span", { class: "min-w-0 flex-1 truncate" }, r.text),
        h("span", { class: "text-[11px] text-dim", title: r.remind_at }, fmtRelative(r.remind_at)),
        r.delivered ? h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", onclick: async () => { await api(`/api/reminders/${r.id}/snooze?minutes=10`, { method: "POST" }); loadReminders(); } }, "snooze") : null,
        h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", "aria-label": "delete", onclick: async () => { await api(`/api/reminders/${r.id}`, { method: "DELETE" }); loadReminders(); } }, icon("trash", { size: 13 }))));
    }
    if (!data.reminders.length) reminderList.append(h("li", { class: "text-mute" }, "no reminders"));
  }

  async function loadNotes() {
    const data = await api("/api/notes");
    clear(noteList);
    notes.clear();
    for (const note of data.notes) {
      notes.set(String(note.id), note);
      const body = h("div", { class: "nyx-md max-h-40 overflow-hidden text-[12.5px] text-dim" });
      renderInto(body, note.body.slice(0, 1200));
      noteList.append(h("li", { class: "nyx-card", dataset: { noteId: String(note.id) } },
        h("div", { class: "mb-1 flex items-center gap-2" }, note.pinned ? icon("pin", { size: 13, color: "e3b341" }) : null,
          h("strong", { class: "flex-1 truncate" }, note.title),
          h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", onclick: () => openEditor(note) }, icon("edit", { size: 13 })),
          h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", "aria-label": "delete note", onclick: async () => {
            if (await confirmDialog({ title: "delete note", text: `Delete "${note.title}"?`, confirm: "delete", danger: true })) {
              await api(`/api/notes/${note.id}`, { method: "DELETE" }).catch(errorToast);
              loadNotes();
            }
          } }, icon("trash", { size: 13 }))), body));
    }
    if (!data.notes.length) noteList.append(h("li", { class: "text-mute" }, "no notes yet"));
  }

  // ------------------------------------------------------ menus (right click / ⋯)
  async function patchTodo(todo, body, note = "") {
    await api(`/api/todos/${todo.id}`, { method: "PATCH", body });
    if (note) toast(note, "ok", 1200);
    await loadTodos();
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
      { label: "delete", icon: "trash", danger: true, action: async () => {
        await api(`/api/todos/${todo.id}`, { method: "DELETE" });
        await loadTodos();
      } },
    ];
  }

  function reminderItems(r) {
    const snooze = (minutes, label) => ({ label, icon: "alarm", action: async () => {
      await api(`/api/reminders/${r.id}/snooze?minutes=${minutes}`, { method: "POST" });
      toast(`snoozed ${label.replace("snooze ", "")}`, "ok", 1200);
      await loadReminders();
    } });
    return [
      snooze(10, "snooze 10 minutes"), snooze(60, "snooze 1 hour"), snooze(1440, "snooze 1 day"),
      "-",
      { label: "copy text", icon: "copy", action: () => copied(r.text) },
      { label: "delete", icon: "trash", danger: true, action: async () => {
        await api(`/api/reminders/${r.id}`, { method: "DELETE" });
        await loadReminders();
      } },
    ];
  }

  function noteItems(note) {
    return [
      { label: "edit", icon: "edit", action: () => openEditor(note) },
      { label: note.pinned ? "unpin" : "pin", icon: "pin", action: async () => {
        await api(`/api/notes/${note.id}`, { method: "PUT", body: { title: note.title, body: note.body, pinned: !note.pinned } });
        await loadNotes();
      } },
      { label: "copy as Markdown", icon: "copy", action: () => copied(`# ${note.title}\n\n${note.body}`) },
      { label: "ask NYX about this note", icon: "sparkling", action: () => navigate(`/chat?prompt=${encodeURIComponent(`About my note "${note.title}":\n\n${note.body.slice(0, 6000)}\n\n`)}`) },
      "-",
      { label: "delete…", icon: "trash", danger: true, action: async () => {
        if (!(await confirmDialog({ title: "delete note", text: `Delete "${note.title}"?`, confirm: "delete", danger: true }))) return;
        await api(`/api/notes/${note.id}`, { method: "DELETE" });
        await loadNotes();
      } },
    ];
  }

  const offMenus = [
    contextMenu(todoList, "li[data-todo-id]", (li) => (todos.has(li.dataset.todoId) ? todoItems(todos.get(li.dataset.todoId)) : []),
      { title: (li) => (todos.get(li.dataset.todoId) || {}).title || "task" }),
    contextMenu(reminderList, "li[data-reminder-id]", (li) => (reminders.has(li.dataset.reminderId) ? reminderItems(reminders.get(li.dataset.reminderId)) : []),
      { title: (li) => (reminders.get(li.dataset.reminderId) || {}).text || "reminder" }),
    contextMenu(noteList, "li[data-note-id]", (li) => (notes.has(li.dataset.noteId) ? noteItems(notes.get(li.dataset.noteId)) : []),
      { title: (li) => (notes.get(li.dataset.noteId) || {}).title || "note" }),
  ];

  const editor = main.querySelector("#note-editor");
  const titleInput = main.querySelector("#note-title");
  const bodyInput = main.querySelector("#note-body");
  function openEditor(note) {
    editing = note || null;
    titleInput.value = note ? note.title : "";
    bodyInput.value = note ? note.body : "";
    editor.classList.remove("hidden");
    titleInput.focus();
  }
  main.querySelector("#note-new").addEventListener("click", () => openEditor(null));
  main.querySelector("#note-cancel").addEventListener("click", () => editor.classList.add("hidden"));
  main.querySelector("#note-save").addEventListener("click", async () => {
    const body = { title: titleInput.value || "Untitled", body: bodyInput.value, pinned: editing ? editing.pinned : false };
    try {
      if (editing) await api(`/api/notes/${editing.id}`, { method: "PUT", body });
      else await api("/api/notes", { method: "POST", body });
      editor.classList.add("hidden");
      toast("note saved", "ok");
      loadNotes();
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
      loadTodos();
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
      loadReminders();
    } catch (err) {
      errorToast(err);
    }
  });
  for (const btn of main.querySelectorAll("[data-show]")) {
    btn.addEventListener("click", () => {
      show = btn.dataset.show;
      main.querySelectorAll("[data-show]").forEach((b) => b.classList.toggle("nyx-btn-ghost", b !== btn));
      loadTodos();
    });
  }
  main.querySelector("#todo-clear").addEventListener("click", async () => {
    const r = await api("/api/todos/clear-done", { method: "POST" });
    toast(`removed ${r.removed} finished task(s)`);
    loadTodos();
  });
  await Promise.all([loadTodos(), loadReminders(), loadNotes()]).catch(errorToast);
  if (location.hash === "#notes") main.querySelector("#notes")?.scrollIntoView();

  const editorOpen = () => !editor.classList.contains("hidden");
  const offKeys = register("Tasks & notes", [
    { keys: "t", label: "new task (focus the box)", action: () => main.querySelector("#todo-form [name='title']").focus() },
    { keys: "r", label: "new reminder (focus the box)", action: () => main.querySelector("#reminder-form [name='text']").focus() },
    { keys: "n", label: "new note", action: () => openEditor(null) },
    { keys: "mod+enter", label: "save the note being edited", allowInInput: true, when: editorOpen, action: () => main.querySelector("#note-save").click() },
    { keys: "escape", label: "close the note editor", allowInInput: true, when: editorOpen, action: () => editor.classList.add("hidden") },
  ]);
  return () => {
    offKeys();
    offMenus.forEach((off) => off());
  };
}
