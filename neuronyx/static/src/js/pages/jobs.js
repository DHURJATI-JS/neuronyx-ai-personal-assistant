import { api, clear, copyText, every, errorToast, fmtTime, h, modal, on, toast } from "../core.js";
import { contextMenu, moreButton } from "../contextmenu.js";
import { cursorParam, pager } from "../pager.js";
import { register } from "../shortcuts.js";
import { navigate } from "../app.js";

const PAGE = 50;
const IDS = 100; // running tasks asked for in one request
const COLORS = { running: "text-arch2", queued: "text-warn", succeeded: "text-ok", failed: "text-bad", cancelled: "text-mute" };

const isActive = (job) => job.status === "queued" || job.status === "running";
// the order of the list: newest first, the id decides between equal times (as the server sorts)
const newer = (a, b) => (a.created_at === b.created_at ? a.id > b.id : a.created_at > b.created_at);

function elapsed(job) {
  if (!job.started_at) return "-";
  const end = job.finished_at ? new Date(job.finished_at) : new Date();
  const s = Math.max(0, (end - new Date(job.started_at)) / 1000);
  return s < 60 ? `${s.toFixed(1)}s` : `${Math.floor(s / 60)}m${Math.round(s % 60)}s`;
}

function resultLink(job) {
  const link = job.result && typeof job.result === "object" ? job.result.link : "";
  return typeof link === "string" && link.startsWith("/") && !link.startsWith("//") ? link : "";
}

export function init(main) {
  const body = main.querySelector("#jobs-body");
  const filter = main.querySelector("#jobs-filter");
  const auto = main.querySelector("#jobs-auto");
  const rows = new Map(); // job id -> { job, tr, time, text }: every page loaded so far, plus the tasks that started since
  let turn = 0; // a newer sync, or another filter, makes the older answers worthless
  let reloading = 0;

  async function cancel(job) {
    await api(`/api/jobs/${job.id}/cancel`, { method: "POST" });
    toast("cancel requested", "ok", 1200);
    await sync();
  }

  async function retry(job) {
    const res = await api(`/api/jobs/${job.id}/retry`, { method: "POST" });
    toast(`started again as ${res.job_id.slice(0, 7)}`, "ok", 2500);
    await sync();
  }

  // the list has the start of a long error, the task itself has all of it
  async function copyError(job) {
    const { error } = job.error.length < 500 ? job : await api(`/api/jobs/${job.id}`);
    await copyText(error);
    toast("error copied", "ok", 1200);
  }

  async function details(job) {
    const fresh = await api(`/api/jobs/${job.id}`).catch(() => job);
    const row = (label, value) => (value === null || value === undefined || value === "" ? null : [h("dt", { class: "text-arch2" }, label), h("dd", { class: "break-all text-fg" }, String(value))]);
    const result = fresh.result === null || fresh.result === undefined ? "" : JSON.stringify(fresh.result, null, 2);
    const link = resultLink(fresh);
    const bodyEl = h("div", { class: "space-y-3 text-[12.5px]" },
      h("dl", { class: "grid grid-cols-[110px_1fr] gap-x-3 gap-y-1" },
        row("id", fresh.id), row("task", fresh.title), row("kind", fresh.kind), row("state", fresh.status), row("progress", `${fresh.progress}% ${fresh.progress_note || ""}`),
        row("attempts", fresh.attempts), row("created", fmtTime(fresh.created_at)), row("started", fmtTime(fresh.started_at)), row("finished", fmtTime(fresh.finished_at))),
      fresh.error ? h("pre", { class: "max-h-40 overflow-auto whitespace-pre-wrap border border-bad/40 bg-void p-2 text-bad" }, fresh.error) : null,
      result ? h("pre", { class: "max-h-[40vh] overflow-auto whitespace-pre-wrap bg-void p-2 text-[11.5px] text-dim" }, result.length > 6000 ? result.slice(0, 6000) + "\n…" : result) : null);
    const actions = [{ label: "close", cls: "nyx-btn-primary", value: null }];
    if (link) actions.unshift({ label: "open result", cls: "nyx-btn", value: "open" });
    if (fresh.retryable) actions.unshift({ label: "retry", cls: "nyx-btn", value: "retry" });
    const choice = await modal({ title: `task ${fresh.id.slice(0, 7)}`, body: bodyEl, width: "max-w-2xl", actions });
    if (choice === "open") navigate(link);
    if (choice === "retry") await retry(fresh);
  }

  function jobItems(job) {
    const active = isActive(job);
    const link = resultLink(job);
    return [
      { label: "details…", icon: "info", hint: "enter", action: () => details(job) },
      link ? { label: "open result", icon: "opened-folder", href: link } : null,
      { label: "copy task id", icon: "copy", action: () => copyText(job.id).then(() => toast("id copied", "ok", 1200)) },
      job.error ? { label: "copy error", icon: "copy", action: () => copyError(job) } : null,
      "-",
      active ? { label: "cancel (kill)", icon: "cancel", danger: true, action: () => cancel(job) } : null,
      !active ? { label: "retry", icon: "refresh", disabled: !job.retryable, title: job.retryable ? "" : "only failed/cancelled tasks of re-runnable kinds", action: () => retry(job) } : null,
    ];
  }

  function paint(row) {
    const { job, tr } = row;
    const held = tr.contains(document.activeElement) && document.activeElement !== tr; // a button in it: keep the keyboard in this row
    const kill = isActive(job)
      ? h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", onclick: () => cancel(job).catch(errorToast) }, "kill")
      : null;
    row.time = h("td", { class: "tabular-nums text-dim" }, elapsed(job));
    clear(tr).append(
      h("td", { class: "text-mute" }, job.id.slice(0, 7)),
      h("td", { class: "max-w-[340px] truncate", title: job.error || job.progress_note || "" }, job.title),
      h("td", { class: "text-dim" }, job.kind),
      h("td", { class: COLORS[job.status] || "" }, job.status),
      h("td", {}, h("div", { class: "nyx-progress" }, h("span", { style: { width: `${job.progress}%` } })), h("div", { class: "text-[10px] text-mute" }, job.progress_note || "")),
      h("td", { class: "text-dim" }, String(job.attempts)),
      h("td", { class: "text-dim" }, fmtTime(job.started_at || job.created_at)),
      row.time,
      h("td", {}, h("div", { class: "flex justify-end gap-1" }, kill, moreButton(() => jobItems(row.job), { title: job.title, label: `options for ${job.title}`, cls: "nyx-more-inline" }))));
    if (held) tr.focus({ preventScroll: true });
  }

  // a known task is updated where it is, a new one goes to its place (nearly always the top, or the end for a next page)
  function put(job) {
    const text = JSON.stringify(job);
    const known = rows.get(job.id);
    if (known) {
      known.job = job;
      if (known.text !== text) {
        known.text = text;
        paint(known);
      }
      return;
    }
    const row = { job, text, tr: h("tr", { tabindex: "0", dataset: { jobId: job.id } }) };
    row.tr.addEventListener("dblclick", () => details(row.job).catch(errorToast));
    paint(row);
    const jobOf = (tr) => rows.get(tr.dataset.jobId).job;
    const { lastElementChild: last } = body;
    if (!last || newer(jobOf(last), job)) body.append(row.tr);
    else Array.from(body.children).find((tr) => newer(job, jobOf(tr))).before(row.tr);
    rows.set(job.id, row);
  }

  function drop(id) {
    const { tr } = rows.get(id);
    const next = tr.contains(document.activeElement) ? tr.nextElementSibling || tr.previousElementSibling : null;
    tr.remove();
    rows.delete(id);
    if (next) next.focus({ preventScroll: true });
  }

  // runs `change` on the bare rows (the "no tasks" line is not one of them)
  function edit(change) {
    if (!rows.size) clear(body);
    change();
    if (!rows.size) body.append(h("tr", {}, h("td", { colspan: "9", class: "text-mute" }, "no tasks")));
  }

  const listUrl = `/api/jobs?limit=${PAGE}`;
  const statusParam = () => (filter.value ? `&status=${filter.value}` : "");
  const shows = (job) => !filter.value || (filter.value === "active" ? isActive(job) : job.status === filter.value);

  const list = pager({
    after: body.closest("table").parentElement,
    load: (cursor, signal) => api(`${listUrl}${statusParam()}${cursorParam(cursor)}`, { signal }),
    render: (data, first) => {
      if (first) rows.clear();
      edit(() => data.jobs.forEach(put));
    },
  });

  // how: "reset" = first page (another filter), "refresh" = as many pages as there were
  async function reload(how) {
    turn += 1;
    reloading += 1;
    const focused = document.activeElement && document.activeElement.dataset ? rows.get(document.activeElement.dataset.jobId) : null;
    try {
      await list[how]();
    } finally {
      reloading -= 1;
    }
    const lost = focused && document.activeElement === document.body; // its row was drawn again
    if (lost && rows.has(focused.job.id)) rows.get(focused.job.id).tr.focus({ preventScroll: true });
  }

  // Live updates: new tasks from the top of the list, and news about the running tasks that are shown further down.
  // The pages already loaded are not fetched again, and "load more" goes on where it was.
  async function sync() {
    if (reloading) return;
    turn += 1;
    const mine = turn;
    const status = statusParam();
    const { jobs } = await api(`${listUrl}${status}`);
    if (mine !== turn) return;
    const top = body.firstElementChild && rows.get(body.firstElementChild.dataset.jobId);
    if (!top ? jobs.length : jobs.length === PAGE && newer(jobs[PAGE - 1], top.job)) {
      await reload("refresh"); // more news than one page (or the first tasks ever): read the list again
      return;
    }
    const answered = new Set(jobs.map((job) => job.id));
    edit(() => jobs.forEach(put));
    const open = [...rows.values()].filter(({ job }) => isActive(job) && !answered.has(job.id)).map(({ job }) => job.id);
    for (let i = 0; i < open.length; i += IDS) {
      const ids = open.slice(i, i + IDS);
      const answer = await api(`/api/jobs?limit=${IDS}&ids=${ids.join(",")}`);
      if (mine !== turn) return;
      const now = new Map(answer.jobs.map((job) => [job.id, job]));
      edit(() => {
        for (const id of ids.filter((known) => rows.has(known))) {
          if (now.has(id) && shows(now.get(id))) put(now.get(id));
          else drop(id); // finished and filtered out, or gone
        }
      });
    }
    for (const row of rows.values()) if (isActive(row.job)) row.time.textContent = elapsed(row.job);
  }

  const offMenu = contextMenu(body, "tr[data-job-id]", (tr) => (rows.has(tr.dataset.jobId) ? jobItems(rows.get(tr.dataset.jobId).job) : []),
    { title: (tr) => (rows.has(tr.dataset.jobId) ? rows.get(tr.dataset.jobId).job.title : "task") });
  const rowFocused = () => {
    const el = document.activeElement;
    return el && el.dataset && rows.has(el.dataset.jobId) ? rows.get(el.dataset.jobId).job : null;
  };
  async function moveFocus(delta) {
    const { activeElement } = document;
    const from = Array.from(body.querySelectorAll("tr[data-job-id]")).indexOf(activeElement);
    if (from >= 0 && from + delta >= rows.size) await list.more(); // past the last loaded one: its next page
    const all = Array.from(body.querySelectorAll("tr[data-job-id]"));
    if (!all.length || document.activeElement !== activeElement) return;
    const current = all.indexOf(activeElement);
    all[current < 0 ? 0 : Math.max(0, Math.min(all.length - 1, current + delta))].focus();
  }
  const offKeys = register("Background jobs", [
    { keys: ["arrowdown", "j"], label: "next task", repeat: true, action: () => moveFocus(1).catch(errorToast) },
    { keys: ["arrowup", "k"], label: "previous task", repeat: true, action: () => moveFocus(-1).catch(errorToast) },
    { keys: "enter", label: "details of the selected task", when: () => !!rowFocused(), action: () => details(rowFocused()).catch(errorToast) },
    { keys: "r", label: "refresh now", action: () => reload("refresh") },
  ]);
  filter.addEventListener("change", () => reload("reset"));
  reload("reset");
  const stopPoll = every(3000, () => (auto.checked ? sync() : null), { immediate: false });
  const stopStatus = on("status", (status) => {
    main.querySelector("#jobs-workers").textContent = String(status.workers.count);
    main.querySelector("#jobs-active").textContent = String(status.workers.active);
  });
  api("/api/system/status").then((status) => {
    main.querySelector("#jobs-workers").textContent = String(status.workers.count);
    main.querySelector("#jobs-active").textContent = String(status.workers.active);
  }).catch(() => null);
  return () => {
    turn += 1;
    stopPoll();
    stopStatus();
    offKeys();
    offMenu();
  };
}
