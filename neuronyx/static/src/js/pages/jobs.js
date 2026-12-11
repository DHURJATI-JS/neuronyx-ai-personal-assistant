import { api, clear, copyText, every, errorToast, fmtTime, h, modal, on, toast } from "../core.js";
import { contextMenu, moreButton } from "../contextmenu.js";
import { register } from "../shortcuts.js";
import { navigate } from "../app.js";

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
  const jobs = new Map();

  async function cancel(job) {
    await api(`/api/jobs/${job.id}/cancel`, { method: "POST" });
    toast("cancel requested", "ok", 1200);
    await load();
  }

  async function retry(job) {
    const res = await api(`/api/jobs/${job.id}/retry`, { method: "POST" });
    toast(`started again as ${res.job_id.slice(0, 7)}`, "ok", 2500);
    await load();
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
    const active = ["queued", "running"].includes(job.status);
    const link = resultLink(job);
    return [
      { label: "details…", icon: "info", hint: "enter", action: () => details(job) },
      link ? { label: "open result", icon: "opened-folder", href: link } : null,
      { label: "copy task id", icon: "copy", action: () => copyText(job.id).then(() => toast("id copied", "ok", 1200)) },
      job.error ? { label: "copy error", icon: "copy", action: () => copyText(job.error).then(() => toast("error copied", "ok", 1200)) } : null,
      "-",
      active ? { label: "cancel (kill)", icon: "cancel", danger: true, action: () => cancel(job) } : null,
      !active ? { label: "retry", icon: "refresh", disabled: !job.retryable, title: job.retryable ? "" : "only failed/cancelled tasks of re-runnable kinds", action: () => retry(job) } : null,
    ];
  }

  async function load() {
    const data = await api(`/api/jobs?limit=150${filter.value ? "&status=" + filter.value : ""}`);
    const focusedId = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.jobId : "";
    clear(body);
    jobs.clear();
    for (const job of data.jobs) {
      jobs.set(job.id, job);
      const color = { running: "text-arch2", queued: "text-warn", succeeded: "text-ok", failed: "text-bad", cancelled: "text-mute" }[job.status] || "";
      const cancel = ["queued", "running"].includes(job.status)
        ? h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", onclick: async () => { await api(`/api/jobs/${job.id}/cancel`, { method: "POST" }).catch(errorToast); load(); } }, "kill")
        : null;
      body.append(h("tr", { tabindex: "0", dataset: { jobId: job.id }, ondblclick: () => details(job).catch(errorToast) },
        h("td", { class: "text-mute" }, job.id.slice(0, 7)),
        h("td", { class: "max-w-[340px] truncate", title: job.error || job.progress_note || "" }, job.title),
        h("td", { class: "text-dim" }, job.kind),
        h("td", { class: color }, job.status),
        h("td", {}, h("div", { class: "nyx-progress" }, h("span", { style: { width: `${job.progress}%` } })), h("div", { class: "text-[10px] text-mute" }, job.progress_note || "")),
        h("td", { class: "text-dim" }, String(job.attempts)),
        h("td", { class: "text-dim" }, fmtTime(job.started_at || job.created_at)),
        h("td", { class: "tabular-nums text-dim" }, elapsed(job)),
        h("td", {}, h("div", { class: "flex justify-end gap-1" }, cancel, moreButton(() => jobItems(job), { title: job.title, label: `options for ${job.title}`, cls: "nyx-more-inline" })))));
    }
    if (focusedId) body.querySelector(`tr[data-job-id="${focusedId}"]`)?.focus();
    if (!data.jobs.length) body.append(h("tr", {}, h("td", { colspan: "9", class: "text-mute" }, "no tasks")));
  }

  const offMenu = contextMenu(body, "tr[data-job-id]", (tr) => (jobs.has(tr.dataset.jobId) ? jobItems(jobs.get(tr.dataset.jobId)) : []),
    { title: (tr) => (jobs.get(tr.dataset.jobId) || {}).title || "task" });
  const rowFocused = () => {
    const el = document.activeElement;
    return el && el.dataset && el.dataset.jobId && jobs.has(el.dataset.jobId) ? jobs.get(el.dataset.jobId) : null;
  };
  function moveFocus(delta) {
    const rows = Array.from(body.querySelectorAll("tr[data-job-id]"));
    if (!rows.length) return;
    const current = rows.indexOf(document.activeElement);
    rows[current < 0 ? 0 : Math.max(0, Math.min(rows.length - 1, current + delta))].focus();
  }
  const offKeys = register("Background jobs", [
    { keys: ["arrowdown", "j"], label: "next task", repeat: true, action: () => moveFocus(1) },
    { keys: ["arrowup", "k"], label: "previous task", repeat: true, action: () => moveFocus(-1) },
    { keys: "enter", label: "details of the selected task", when: () => !!rowFocused(), action: () => details(rowFocused()).catch(errorToast) },
    { keys: "r", label: "refresh now", action: () => load().catch(errorToast) },
  ]);
  filter.addEventListener("change", load);
  const stopPoll = every(3000, () => (auto.checked ? load() : null));
  const stopStatus = on("status", (status) => {
    main.querySelector("#jobs-workers").textContent = String(status.workers.count);
    main.querySelector("#jobs-active").textContent = String(status.workers.active);
  });
  api("/api/system/status").then((status) => {
    main.querySelector("#jobs-workers").textContent = String(status.workers.count);
    main.querySelector("#jobs-active").textContent = String(status.workers.active);
  }).catch(() => null);
  return () => {
    stopPoll();
    stopStatus();
    offKeys();
    offMenu();
  };
}
