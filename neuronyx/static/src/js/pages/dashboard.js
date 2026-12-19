import { api, clear, copyText, download, errorToast, every, fmtRelative, h, icon, on, toast } from "../core.js";
import { reviewAction } from "../app.js";
import { contextMenu } from "../contextmenu.js";
import { cursorParam, pager } from "../pager.js";

function row(label, value) {
  return [h("dt", { class: "text-arch2" }, label), h("dd", { class: "truncate text-fg" }, String(value))];
}

async function neofetch(main) {
  const data = await api("/api/system/neofetch");
  const list = clear(main.querySelector("#neofetch"));
  list.append(h("dt", { class: "col-span-2 font-bold text-arch2" }, `${data.user}@${data.host}`), h("dd", { class: "col-span-2 text-mute" }, "-".repeat(24)));
  for (const [label, value] of [
    ["OS", data.os], ["Kernel", data.kernel], ["Uptime", data.uptime], ["Shell", data.shell], ["Python", data.python],
    ["LLM", data.primary_model], ["Coder", data.coder_model], ["Embeddings", data.embeddings],
    ["Memory", `${data.messages} msgs (${data.embedded} embedded)`], ["Sessions", data.conversations],
    ["Characters", data.characters], ["Media", data.media], ["Workspace", `${data.files} files`],
    ["Todo", `${data.open_todos} open`], ["API keys", data.api_keys],
  ]) list.append(...row(label, value));
}

function renderStatus(main, status) {
  const list = clear(main.querySelector("#dash-services"));
  for (const p of status.providers || []) {
    const state = !p.configured ? ["", "not configured"] : p.circuit_open ? ["is-warn", "cooling down"] : p.online ? ["is-ok", "active (running)"] : ["is-bad", "inactive (dead)"];
    list.append(h("li", { class: "flex items-center gap-2" }, h("span", { class: `nyx-dot ${state[0]}` }),
      h("span", { class: "w-28 text-fg" }, p.label), h("span", { class: "truncate text-dim" }, `${state[1]} · ${p.model}`)));
  }
  const names = { embeddings: "EmbeddingGemma", kokoro: "Kokoro TTS", voice_clone: "voice cloning", stt: "speech-to-text", clamav: "ClamAV", postgres: "PostgreSQL", redis: "Redis", smtp: "SMTP", imap: "IMAP" };
  for (const [key, label] of Object.entries(names)) {
    const ok = status.services[key];
    list.append(h("li", { class: "flex items-center gap-2" }, h("span", { class: `nyx-dot ${ok ? "is-ok" : ""}` }), h("span", { class: "w-28 text-dim" }, label), h("span", { class: "text-mute" }, ok ? "online" : "offline / not set")));
  }
  const routing = clear(main.querySelector("#dash-routing"));
  routing.append(h("div", {}, h("span", { class: "text-arch2" }, "general: "), status.routing.general.join(" → ")),
    h("div", {}, h("span", { class: "text-arch2" }, "coding:  "), status.routing.code.join(" → ")),
    h("div", { class: "text-mute" }, `${status.workers.count} parallel workers · ${status.workers.active} busy`));
}

async function suggestions(main) {
  const data = await api("/api/suggestions?context=chat&limit=6");
  const box = clear(main.querySelector("#dash-suggestions"));
  for (const item of data.items) {
    box.append(h("a", { class: `nyx-chip ${item.source === "memory" ? "is-memory" : ""} no-underline`, href: `/chat?prompt=${encodeURIComponent(item.prompt)}` },
      icon(item.source === "memory" ? "brain" : "idea", { size: 14, color: item.source === "memory" ? "3fb2ef" : "8b98a8" }), item.text));
  }
}

async function today(main) {
  const [todos, reminders] = await Promise.all([api("/api/todos?show=open&limit=7"), api("/api/reminders?limit=4")]);
  const box = clear(main.querySelector("#dash-today"));
  const upcoming = reminders.reminders.filter((r) => !r.delivered); // the ones still to come are first in the list
  for (const r of upcoming) box.append(h("div", { class: "flex gap-2" }, icon("alarm", { size: 14, color: "e3b341" }), h("span", { class: "flex-1 truncate" }, r.text), h("span", { class: "text-mute" }, fmtRelative(r.remind_at))));
  for (const t of todos.todos) box.append(h("div", { class: "flex gap-2" }, h("span", { class: t.priority === 1 ? "text-bad" : "text-dim" }, "[ ]"), h("span", { class: "truncate" }, t.title)));
  if (!box.childElementCount) box.append(h("p", { class: "text-mute" }, "nothing scheduled — enjoy the quiet."));
  box.append(h("a", { href: "/tasks", class: "mt-2 inline-block text-[11.5px]" }, "open tasks →"));
}

async function recent(main) {
  const data = await api("/api/conversations?limit=8");
  const list = clear(main.querySelector("#dash-recent"));
  for (const c of data.conversations) {
    list.append(h("li", { dataset: { convId: String(c.id), title: c.title } }, h("a", { href: `/chat/${c.id}`, class: "flex items-center gap-2 text-fg no-underline hover:text-arch2" },
      h("span", { class: "nyx-badge" }, c.mode), h("span", { class: "flex-1 truncate" }, c.title), h("span", { class: "text-[11px] text-mute" }, fmtRelative(c.last_message_at)))));
  }
  if (!data.conversations.length) list.append(h("li", { class: "text-mute" }, "no sessions yet — say hi in chat or live mode."));
}

function actions(main) {
  const box = main.querySelector("#dash-actions");
  return pager({
    after: box,
    auto: false, // the newest are enough here: older ones come with the button
    load: (cursor, signal) => api(`/api/actions/pending?limit=20${cursorParam(cursor)}`, { signal }),
    render: (data, first) => {
      if (first) clear(box);
      for (const action of data.actions) {
        box.append(h("div", { class: "nyx-card flex items-center gap-3" },
          h("span", { class: "nyx-badge nyx-badge-warn" }, action.status), h("span", { class: "flex-1 truncate" }, action.title),
          h("button", { class: "nyx-btn nyx-btn-sm", type: "button", onclick: () => reviewAction(action.id).catch(errorToast) }, "review")));
      }
      if (first && !data.actions.length) box.append(h("p", { class: "text-mute" }, "no pending proposals."));
    },
  }).reset();
}

async function jobs(main) {
  const data = await api("/api/jobs?limit=8");
  const box = clear(main.querySelector("#dash-jobs"));
  for (const job of data.jobs) {
    const cls = { running: "is-busy", queued: "is-warn", succeeded: "is-ok", failed: "is-bad" }[job.status] || "";
    box.append(h("div", { class: "flex items-center gap-2" }, h("span", { class: `nyx-dot ${cls}` }), h("span", { class: "flex-1 truncate" }, job.title), h("span", { class: "text-mute" }, job.status)));
  }
  if (!data.jobs.length) box.append(h("p", { class: "text-mute" }, "no tasks yet."));
}

function menus(main) {
  const copied = (text) => copyText(text).then(() => toast("copied", "ok", 1200));
  return [
    contextMenu(main.querySelector("#dash-recent"), "li[data-conv-id]", (li) => {
      const link = `/chat/${li.dataset.convId}`;
      return [
        { label: "open", icon: "chat-message", href: link },
        { label: "open in new tab", icon: "expand", href: link, newTab: true },
        { label: "download (.md)", icon: "download", action: () => download(`/api/conversations/${li.dataset.convId}/export?format=md`) },
        { label: "copy link", icon: "copy", action: () => copied(new URL(link, location.href).href) },
      ];
    }, { title: (li) => li.dataset.title || "session" }),
    contextMenu(main.querySelector("#dash-suggestions"), "a.nyx-chip", (chip) => [
      { label: "use in chat", icon: "chat-message", href: chip.getAttribute("href") },
      { label: "open in new tab", icon: "expand", href: chip.getAttribute("href"), newTab: true },
      { label: "copy the idea", icon: "copy", action: () => copied(chip.textContent.trim()) },
    ], { title: "suggestion" }),
    contextMenu(main.querySelector("#dash-jobs"), null, () => [
      { label: "open background jobs", icon: "activity-history", hint: "g j", href: "/jobs" },
    ], { title: "background jobs" }),
    contextMenu(main.querySelector("#dash-today"), null, () => [
      { label: "open tasks & reminders", icon: "todo-list", hint: "g n", href: "/tasks" },
    ], { title: "today" }),
  ];
}

export function init(main) {
  const stops = [...menus(main)];
  neofetch(main).catch(console.error);
  suggestions(main).catch(console.error);
  today(main).catch(console.error);
  recent(main).catch(console.error);
  actions(main);
  stops.push(every(6000, () => jobs(main)));
  stops.push(on("status", (status) => renderStatus(main, status)));
  api("/api/system/status").then((status) => renderStatus(main, status)).catch(console.error);
  return () => stops.forEach((stop) => stop());
}
