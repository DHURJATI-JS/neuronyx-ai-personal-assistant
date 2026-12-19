// Planner: structured forms -> AI plans streamed live from a background job (resumable, survives closed tabs).
import { JobStream, api, clear, confirmDialog, copyText, errorToast, fmtRelative, h, icon, toast } from "../core.js";
import { renderInto } from "../md.js";
import { navigate } from "../app.js";
import { contextMenu, moreButton } from "../contextmenu.js";
import { cursorParam, pager } from "../pager.js";
import { register } from "../shortcuts.js";

const KIND_ICON = { trip: "airplane-take-off", business: "briefcase", code: "source-code", study: "idea", event: "calendar" };

export async function init(main, data) {
  const els = {
    history: main.querySelector("#plan-history"),
    output: main.querySelector("#plan-output"),
    title: main.querySelector("#plan-title"),
    status: main.querySelector("#plan-status"),
    progress: main.querySelector("#plan-progress"),
    exportBtn: main.querySelector("#plan-export"),
    copyBtn: main.querySelector("#plan-copy"),
    chatBtn: main.querySelector("#plan-chat"),
    deleteBtn: main.querySelector("#plan-delete"),
  };
  const state = { kind: data.kind || "trip", plan: null, text: "", stream: null, painting: false, chips: {} };

  // ------------------------------------------------------------------ forms
  function selectKind(kind) {
    state.kind = kind;
    for (const btn of main.querySelectorAll("[data-kind]")) btn.classList.toggle("nyx-btn-primary", btn.dataset.kind === kind);
    for (const form of main.querySelectorAll("[data-form]")) form.classList.toggle("hidden", form.dataset.form !== kind);
  }
  for (const btn of main.querySelectorAll("[data-kind]")) btn.addEventListener("click", () => selectKind(btn.dataset.kind));

  for (const box of main.querySelectorAll("[data-chips]")) {
    const name = box.dataset.chips;
    state.chips[name] = new Set();
    for (const option of (box.dataset.options || "").split(",").filter(Boolean)) {
      box.append(h("button", {
        type: "button",
        class: "nyx-chip !py-0.5",
        onclick: (event) => {
          const set = state.chips[name];
          if (set.has(option)) set.delete(option);
          else set.add(option);
          event.currentTarget.classList.toggle("is-memory", set.has(option));
        },
      }, option));
    }
  }

  for (const form of main.querySelectorAll("[data-form]")) {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const request = {};
      for (const [name, value] of new FormData(form).entries()) {
        const text = String(value).trim();
        if (text) request[name] = text;
      }
      for (const [name, set] of Object.entries(state.chips)) if (form.querySelector(`[data-chips="${name}"]`) && set.size) request[name] = [...set];
      const button = form.querySelector("button[type=submit]");
      button.disabled = true;
      try {
        const plan = await api("/api/plans", { method: "POST", body: { kind: form.dataset.form, request } });
        toast("planning… it keeps going even if you leave this page", "ok");
        await past.refresh();
        openPlan(plan);
      } catch (err) {
        errorToast(err);
      } finally {
        button.disabled = false;
      }
    });
  }

  // ----------------------------------------------------------------- output
  function paint() {
    if (state.painting) return;
    state.painting = true;
    requestAnimationFrame(() => {
      state.painting = false;
      renderInto(els.output, state.text || "");
      if (state.plan && ["queued", "running"].includes(state.plan.status)) els.output.classList.add("nyx-cursor");
      else els.output.classList.remove("nyx-cursor");
    });
  }

  function setStatus(status) {
    if (!state.plan) return;
    state.plan.status = status;
    els.status.classList.remove("hidden");
    els.status.textContent = status;
    els.status.className = `nyx-badge ${{ done: "nyx-badge-ok", failed: "nyx-badge-bad", running: "nyx-badge-arch", queued: "nyx-badge-warn" }[status] || ""}`;
    const ready = status === "done" && state.text.trim().length > 0;
    els.exportBtn.disabled = !ready;
    els.copyBtn.disabled = !state.text.trim();
    els.chatBtn.disabled = !ready;
    els.deleteBtn.disabled = false;
    els.progress.classList.toggle("hidden", !["queued", "running"].includes(status));
  }

  function openPlan(plan) {
    if (state.stream) {
      state.stream.close();
      state.stream = null;
    }
    state.plan = plan;
    els.title.textContent = plan.title;
    history.replaceState({}, "", `/planner?plan=${plan.id}`);
    for (const li of els.history.querySelectorAll("[data-plan]")) li.classList.toggle("bg-panel3", Number(li.dataset.plan) === plan.id);
    if (["queued", "running"].includes(plan.status) && plan.job_id) {
      state.text = "";
      setStatus(plan.status);
      paint();
      const bar = els.progress.querySelector("span");
      state.stream = new JobStream(plan.job_id, {
        reset: () => {
          state.text = "";
          paint();
        },
        start: () => setStatus("running"),
        progress: (d) => {
          bar.style.width = `${d.pct}%`;
        },
        delta: (d) => {
          state.text += d.text;
          paint();
        },
        provider: (d) => {
          els.title.textContent = `${plan.title} · ${d.provider}`;
        },
        error: (d) => toast((d && d.error) || "planning failed", "error", 6000),
        end: async (d) => {
          state.stream = null;
          const fresh = await api(`/api/plans/${plan.id}`).catch(() => null);
          if (fresh && state.plan && state.plan.id === plan.id) {
            state.text = fresh.output || state.text;
            setStatus(fresh.status);
            paint();
          } else setStatus(d.status === "succeeded" ? "done" : "failed");
          past.refresh();
        },
      });
      return;
    }
    api(`/api/plans/${plan.id}`).then((full) => {
      if (!state.plan || state.plan.id !== plan.id) return;
      state.text = full.output || "";
      setStatus(full.status);
      paint();
    }).catch(errorToast);
  }

  const plans = new Map();
  async function planText(plan) {
    if (state.plan && state.plan.id === plan.id && state.text) return state.text;
    const full = await api(`/api/plans/${plan.id}`);
    return full.output || "";
  }

  async function deletePlan(plan) {
    if (!(await confirmDialog({ title: "delete plan", text: `Delete "${plan.title}"?`, confirm: "delete", danger: true }))) return;
    await api(`/api/plans/${plan.id}`, { method: "DELETE" });
    if (state.plan && state.plan.id === plan.id) {
      state.plan = null;
      state.text = "";
      els.title.textContent = "no plan selected";
      els.status.classList.add("hidden");
      for (const btn of [els.exportBtn, els.copyBtn, els.chatBtn, els.deleteBtn]) btn.disabled = true;
      clear(els.output);
      history.replaceState({}, "", "/planner");
    }
    await past.refresh();
  }

  function planItems(plan) {
    const done = plan.status === "done";
    return [
      { label: "open", icon: "route", action: () => openPlan(plan) },
      { label: "open in new tab", icon: "expand", href: `/planner?plan=${plan.id}`, newTab: true },
      "-",
      { label: "copy plan", icon: "copy", disabled: !done, action: async () => copyText(await planText(plan)).then(() => toast("plan copied", "ok", 1500)) },
      { label: "refine in chat", icon: "chat-message", disabled: !done, action: async () => {
        const text = await planText(plan);
        navigate(`/chat?prompt=${encodeURIComponent(`Let's refine my plan "${plan.title}". Here it is:\n\n${text.slice(0, 6000)}`)}`);
      } },
      { label: "save to workspace (.docx)", icon: "save", disabled: !done, action: async () => {
        const res = await api(`/api/plans/${plan.id}/export`, { method: "POST" });
        toast(`saved to workspace: ${res.rel_path} (v${res.version})`, "ok", 6000);
      } },
      "-",
      { label: "delete…", icon: "trash", danger: true, action: () => deletePlan(plan) },
    ];
  }
  const offMenu = contextMenu(els.history, "li[data-plan]", (li) => (plans.has(li.dataset.plan) ? planItems(plans.get(li.dataset.plan)) : []),
    { title: (li) => (plans.get(li.dataset.plan) || {}).title || "plan" });

  const past = pager({
    after: els.history,
    load: (cursor, signal) => api(`/api/plans?limit=50${cursorParam(cursor)}`, { signal }),
    render: (res, first) => {
      if (first) {
        clear(els.history);
        plans.clear();
      }
      for (const plan of res.plans) {
        plans.set(String(plan.id), plan);
        els.history.append(h("li", { dataset: { plan: String(plan.id) }, class: `group relative ${state.plan && state.plan.id === plan.id ? "bg-panel3" : ""}` },
          h("button", { type: "button", class: "flex w-full items-center gap-2 px-1.5 py-1 text-left hover:bg-panel2", onclick: () => openPlan(plan) },
            icon(KIND_ICON[plan.kind] || "route", { size: 14, color: "3fb2ef" }),
            h("span", { class: "min-w-0 flex-1 truncate" }, plan.title),
            plan.status !== "done" ? h("span", { class: `nyx-badge ${plan.status === "failed" ? "nyx-badge-bad" : "nyx-badge-warn"}` }, plan.status) : null,
            h("span", { class: "shrink-0 pr-6 text-[10.5px] text-mute" }, fmtRelative(plan.created_at))),
          moreButton(() => planItems(plan), { title: plan.title, label: `options for ${plan.title}`, cls: "nyx-row-more" })));
      }
      if (!plans.size) els.history.append(h("li", { class: "text-mute" }, "no plans yet"));
    },
  });

  // ---------------------------------------------------------------- toolbar
  els.exportBtn.addEventListener("click", async () => {
    if (!state.plan) return;
    els.exportBtn.disabled = true;
    try {
      const res = await api(`/api/plans/${state.plan.id}/export`, { method: "POST" });
      toast(`saved to workspace: ${res.rel_path} (v${res.version})`, "ok", 6000);
    } catch (err) {
      errorToast(err, "export failed");
    } finally {
      els.exportBtn.disabled = false;
    }
  });
  els.copyBtn.addEventListener("click", () => copyText(state.text).then(() => toast("plan copied", "ok", 1500)));
  els.chatBtn.addEventListener("click", () => {
    if (!state.plan) return;
    const prompt = `Let's refine my plan "${state.plan.title}". Here it is:\n\n${state.text.slice(0, 6000)}`;
    navigate(`/chat?prompt=${encodeURIComponent(prompt)}`);
  });
  els.deleteBtn.addEventListener("click", () => {
    if (state.plan) deletePlan(state.plan).catch(errorToast);
  });

  selectKind(state.kind);
  await past.reset();
  if (data.plan) {
    const plan = await api(`/api/plans/${data.plan}`).catch(() => null);
    if (plan) openPlan(plan);
  }
  const offKeys = register("Planner", [
    { keys: "alt+c", label: "copy the open plan", allowInInput: true, when: () => !els.copyBtn.disabled, action: () => els.copyBtn.click() },
  ]);
  return () => {
    if (state.stream) state.stream.close();
    offKeys();
    offMenu();
  };
}
