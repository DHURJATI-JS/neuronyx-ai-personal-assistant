// Mail: folders, reader, composer with autosave (server + localStorage), AI drafting/rewrite/smart replies.
import { JobStream, api, clear, confirmDialog, copyText, csrfToken, debounce, errorToast, fmtTime, h, icon, storage, toast } from "../core.js";
import { contextMenu } from "../contextmenu.js";
import { register } from "../shortcuts.js";

export async function init(main, data) {
  const els = {
    list: main.querySelector("#mail-list"),
    search: main.querySelector("#mail-search"),
    status: main.querySelector("#mail-status"),
    reader: main.querySelector("#mail-reader"),
    composer: main.querySelector("#mail-composer"),
    empty: main.querySelector("#mail-empty"),
    prompt: main.querySelector("#mail-ai-prompt"),
    suggestions: main.querySelector("#mail-suggestions"),
    busy: main.querySelector("#mail-ai-busy"),
    saved: main.querySelector("#mail-saved"),
    smart: main.querySelector("#reader-smart"),
    smartList: main.querySelector("#reader-smart-list"),
  };
  const field = (name) => els.composer.elements.namedItem(name);
  const state = {
    folder: data.folder || "inbox",
    draftId: null,
    replyTo: null,
    dirty: false,
    emails: [],
    stream: null,
    placeholderTimer: null,
    disposed: false,
    current: null,
  };

  // ---------------------------------------------------------------- status
  async function loadStatus() {
    const st = await api("/api/mail/status");
    for (const [folder, count] of Object.entries(st.counts)) {
      const el = main.querySelector(`[data-count="${folder}"]`);
      if (el) el.textContent = folder === "inbox" && st.unread ? `${st.unread}/${count}` : String(count);
    }
    const lines = [
      h("div", {}, h("span", { class: `nyx-dot ${st.smtp_configured ? "is-ok" : ""}` }), " smtp ", st.smtp_configured ? "ready" : "not set"),
      h("div", {}, h("span", { class: `nyx-dot ${st.imap_configured ? "is-ok" : ""}` }), " imap ", st.imap_configured ? "ready" : "not set"),
      st.from ? h("div", { class: "truncate", title: st.from }, `from: ${st.from}`) : null,
      h("div", {}, `sent this hour: ${st.sent_this_hour}/${st.send_limit_per_hour}`),
      !st.smtp_configured ? h("div", { class: "text-warn" }, "set NYX_SMTP_* in .env to send") : null,
    ];
    clear(els.status).append(...lines.filter(Boolean));
    main.querySelector("#mail-sync").disabled = !st.imap_configured;
    return st;
  }

  // ------------------------------------------------------------------ list
  function markFolder() {
    for (const btn of main.querySelectorAll("[data-folder]")) btn.classList.toggle("is-active", btn.dataset.folder === state.folder);
  }

  async function loadList() {
    markFolder();
    const q = els.search.value.trim();
    const res = await api(`/api/mail?folder=${state.folder}${q ? "&q=" + encodeURIComponent(q) : ""}`);
    state.emails = res.emails;
    clear(els.list);
    for (const mail of res.emails) {
      const who = state.folder === "inbox" ? mail.from : (mail.to || []).join(", ") || "(no recipient)";
      const when = mail.received_at || mail.sent_at || mail.updated_at || mail.created_at;
      els.list.append(h("li", { dataset: { mailId: String(mail.id) } }, h("button", {
        type: "button",
        class: `block w-full border-b border-line px-3 py-2 text-left hover:bg-panel2 ${mail.seen ? "" : "border-l-2 border-l-arch"}`,
        onclick: () => open(mail),
      },
      h("div", { class: "flex items-center gap-2" }, h("span", { class: `min-w-0 flex-1 truncate ${mail.seen ? "text-dim" : "font-bold text-fg"}` }, who),
        mail.status === "failed" ? h("span", { class: "nyx-badge nyx-badge-bad" }, "failed") : null,
        h("span", { class: "shrink-0 text-[10.5px] text-mute" }, fmtTime(when))),
      h("div", { class: "truncate text-[12.5px]" }, mail.subject || "(no subject)"),
      h("div", { class: "truncate text-[11.5px] text-mute" }, mail.snippet))));
    }
    if (!res.emails.length) els.list.append(h("li", { class: "p-4 text-center text-mute" }, state.folder === "inbox" ? "inbox is empty (sync to fetch mail)" : "nothing here"));
  }

  function show(which) {
    if (which !== "reader") state.current = null;
    els.reader.hidden = which !== "reader";
    els.composer.hidden = which !== "composer";
    els.empty.hidden = which !== "empty";
  }

  async function open(mail) {
    if (mail.folder === "draft") return openComposer(mail.id);
    const full = await api(`/api/mail/${mail.id}`);
    show("reader");
    state.current = full;
    for (const li of els.list.querySelectorAll("li[data-mail-id]")) li.firstElementChild?.classList.toggle("bg-panel3", li.dataset.mailId === String(full.id));
    main.querySelector("#reader-subject").textContent = full.subject || "(no subject)";
    main.querySelector("#reader-from").textContent = full.from || "";
    main.querySelector("#reader-to").textContent = [...(full.to || []), ...(full.cc || [])].join(", ");
    main.querySelector("#reader-date").textContent = fmtTime(full.received_at || full.sent_at || full.created_at);
    main.querySelector("#reader-body").textContent = full.body || "";
    els.smart.classList.add("hidden");
    const actions = clear(main.querySelector("#reader-actions"));
    const btn = (name, label, fn, cls = "") => h("button", { class: `nyx-btn nyx-btn-sm ${cls}`, type: "button", onclick: fn }, icon(name, { size: 13 }), label);
    if (full.folder === "trash") {
      actions.append(btn("restore-page", "restore", () => restore(full)), btn("delete-forever", "delete forever", () => destroy(full), "nyx-btn-danger"));
    } else {
      actions.append(btn("reply", "reply", () => reply(full, false)), btn("reply-arrow", "reply all", () => reply(full, true)));
      if (full.folder === "inbox") actions.append(btn("sparkling", "smart replies", () => smartReplies(full)));
      actions.append(btn("trash", "trash", () => trash(full)));
    }
    if (!mail.seen) loadStatus().catch(() => null);
  }

  async function reply(mail, all) {
    try {
      const draft = await api(`/api/mail/${mail.id}/reply${all ? "?all=true" : ""}`, { method: "POST" });
      await openComposer(draft.id, mail.id);
      els.prompt.focus();
    } catch (err) {
      errorToast(err);
    }
  }

  async function smartReplies(mail) {
    els.smart.classList.remove("hidden");
    clear(els.smartList).append(h("span", { class: "flex items-center gap-2 text-dim" }, h("span", { class: "nyx-spinner" }), "thinking of replies…"));
    try {
      const { job_id: jobId } = await api("/api/mail/ai", { method: "POST", body: { mode: "smart_replies", email_id: mail.id } });
      watchJob(jobId, (result) => {
        clear(els.smartList);
        for (const text of result.replies || []) {
          els.smartList.append(h("button", {
            type: "button",
            class: "nyx-chip is-memory",
            onclick: async () => {
              const draft = await api(`/api/mail/${mail.id}/reply`, { method: "POST" });
              await api(`/api/mail/drafts/${draft.id}`, { method: "PUT", body: { to: draft.to, cc: draft.cc, subject: draft.subject, body: text + "\n" + draft.body } });
              await openComposer(draft.id, mail.id);
            },
          }, icon("reply", { size: 13, color: "3fb2ef" }), text));
        }
        if (!(result.replies || []).length) els.smartList.append(h("span", { class: "text-mute" }, "no suggestions"));
      });
    } catch (err) {
      errorToast(err);
    }
  }

  async function trash(mail) {
    await api(`/api/mail/${mail.id}/trash`, { method: "POST" }).catch(errorToast);
    toast("moved to trash", "ok");
    show("empty");
    await Promise.all([loadList(), loadStatus()]);
  }

  async function restore(mail) {
    const restored = await api(`/api/mail/${mail.id}/restore`, { method: "POST" }).catch(errorToast);
    if (restored) toast(`restored to ${restored.folder}`, "ok");
    show("empty");
    await Promise.all([loadList(), loadStatus()]);
  }

  async function destroy(mail) {
    const ok = await confirmDialog({ title: "delete forever", text: "This e-mail will be erased permanently. This cannot be undone.", confirm: "delete forever", danger: true, typed: "DELETE" });
    if (!ok) return;
    await api(`/api/mail/${mail.id}?confirm=true`, { method: "DELETE" }).catch(errorToast);
    show("empty");
    await Promise.all([loadList(), loadStatus()]);
  }

  // -------------------------------------------------- list menu (right click)
  function mailItems(mail) {
    const copied = (text) => copyText(text).then(() => toast("copied", "ok", 1200));
    if (mail.folder === "draft") {
      return [
        { label: "edit draft", icon: "edit", action: () => openComposer(mail.id) },
        { label: "copy subject", icon: "copy", action: () => copied(mail.subject || "") },
        "-",
        { label: "discard draft", icon: "trash", danger: true, action: () => trash(mail) },
      ];
    }
    const sender = mail.folder === "inbox" ? mail.from : (mail.to || []).join(", ");
    if (mail.folder === "trash") {
      return [
        { label: "open", icon: "email-open", action: () => open(mail) },
        { label: "restore", icon: "restore-page", action: () => restore(mail) },
        { label: "copy subject", icon: "copy", action: () => copied(mail.subject || "") },
        "-",
        { label: "delete forever…", icon: "delete-forever", danger: true, action: () => destroy(mail) },
      ];
    }
    return [
      { label: "open", icon: "email-open", hint: "enter", action: () => open(mail) },
      { label: "reply", icon: "reply", hint: "r", action: () => reply(mail, false) },
      { label: "reply all", icon: "reply-arrow", hint: "a", action: () => reply(mail, true) },
      mail.folder === "inbox" ? { label: "smart replies (AI)", icon: "sparkling", action: async () => {
        await open(mail);
        smartReplies(state.current || mail);
      } } : null,
      "-",
      sender ? { label: mail.folder === "inbox" ? "copy sender" : "copy recipients", icon: "copy", action: () => copied(sender) } : null,
      { label: "copy subject", icon: "copy", action: () => copied(mail.subject || "") },
      "-",
      { label: "move to trash", icon: "trash", hint: "delete", danger: true, action: () => trash(mail) },
    ];
  }
  const offMenu = contextMenu(els.list, "li[data-mail-id]", (li) => {
    const mail = state.emails.find((m) => String(m.id) === li.dataset.mailId);
    return mail ? mailItems(mail) : [];
  }, { title: (li) => (state.emails.find((m) => String(m.id) === li.dataset.mailId) || {}).subject || "(no subject)" });

  function openRelative(delta) {
    if (!state.emails.length) return;
    const index = state.current ? state.emails.findIndex((m) => m.id === state.current.id) : -1;
    const next = index < 0 ? 0 : Math.max(0, Math.min(state.emails.length - 1, index + delta));
    if (index >= 0 && next === index) return;
    open(state.emails[next]).catch(errorToast);
  }

  // -------------------------------------------------------------- composer
  const localKey = () => `mail:compose:${state.draftId || "new"}`;

  function fields() {
    return {
      to: field("to").value,
      cc: field("cc").value,
      subject: field("subject").value,
      body: field("body").value,
    };
  }

  function fill(values) {
    for (const name of ["to", "cc", "subject", "body"]) {
      if (values[name] === undefined) continue;
      const value = Array.isArray(values[name]) ? values[name].join(", ") : values[name] || "";
      field(name).value = value;
    }
  }

  async function openComposer(draftId = null, replyTo = null) {
    await flushSave();
    state.draftId = draftId;
    state.replyTo = replyTo;
    show("composer");
    fill({ to: "", cc: "", subject: "", body: "" });
    els.saved.textContent = draftId ? "saved" : "not saved yet";
    if (draftId) {
      const draft = await api(`/api/mail/${draftId}`);
      fill(draft);
      const local = storage.get(localKey());
      if (local && local.at > Date.parse(draft.updated_at || draft.created_at || 0) + 1000) {
        fill(local.fields);
        state.dirty = true;
        toast("restored unsaved changes from this browser", "warn");
        scheduleSave();
      }
    } else {
      const local = storage.get(localKey());
      if (local && local.fields && (local.fields.body || local.fields.subject)) {
        fill(local.fields);
        state.dirty = true;
        toast("restored an unsent message from this browser", "warn");
      }
    }
    history.replaceState({}, "", draftId ? `/mail?folder=draft&draft=${draftId}` : "/mail?folder=draft");
    field(draftId && field("to").value ? "body" : "to").focus();
  }

  async function saveNow() {
    if (!state.dirty) return;
    const body = fields();
    state.dirty = false;
    try {
      if (state.draftId) await api(`/api/mail/drafts/${state.draftId}`, { method: "PUT", body });
      else {
        const created = await api("/api/mail/drafts", { method: "POST", body });
        storage.remove(localKey());
        state.draftId = created.id;
        history.replaceState({}, "", `/mail?folder=draft&draft=${created.id}`);
      }
      storage.remove(localKey());
      els.saved.textContent = `saved ${new Date().toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" })}`;
    } catch (err) {
      state.dirty = true;
      els.saved.textContent = "save failed - kept in this browser";
      console.debug(err);
    }
  }
  const scheduleSave = debounce(saveNow, 1200);

  async function flushSave() {
    if (state.dirty) await saveNow();
  }

  function keepaliveSave() {
    if (!state.dirty || els.composer.hidden) return;
    const body = JSON.stringify(fields());
    const url = state.draftId ? `/api/mail/drafts/${state.draftId}` : "/api/mail/drafts";
    try {
      fetch(url, { method: state.draftId ? "PUT" : "POST", keepalive: true, credentials: "same-origin", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken() }, body });
      state.dirty = false;
    } catch {
      /* the localStorage copy is still there */
    }
  }

  els.composer.addEventListener("input", () => {
    state.dirty = true;
    els.saved.textContent = "editing…";
    storage.set(localKey(), { fields: fields(), at: Date.now() });
    scheduleSave();
  });

  els.composer.addEventListener("submit", async (event) => {
    event.preventDefault();
    const values = fields();
    const recipients = values.to.split(",").map((s) => s.trim()).filter(Boolean);
    if (!recipients.length) {
      toast("add at least one recipient", "warn");
      field("to").focus();
      return;
    }
    const ok = await confirmDialog({
      title: "send e-mail",
      text: `Send "${values.subject || "(no subject)"}" to ${recipients.join(", ")}${values.cc.trim() ? " (cc " + values.cc.trim() + ")" : ""}? AI-written text can be wrong - you are responsible for what you send.`,
      confirm: "send now",
    });
    if (!ok) return;
    await flushSave();
    const button = main.querySelector("#mail-send");
    button.disabled = true;
    try {
      await api("/api/mail/send", { method: "POST", body: { draft_id: state.draftId, ...values, to: recipients, confirm: true } });
      storage.remove(localKey());
      toast("sent ✓", "ok");
      state.draftId = null;
      state.dirty = false;
      state.folder = "sent";
      show("empty");
      await Promise.all([loadList(), loadStatus()]);
    } catch (err) {
      errorToast(err, "not sent");
    } finally {
      button.disabled = false;
    }
  });

  main.querySelector("#mail-save").addEventListener("click", async () => {
    state.dirty = true;
    await saveNow();
    toast("draft saved", "ok");
    loadStatus().catch(() => null);
  });
  main.querySelector("#mail-discard").addEventListener("click", async () => {
    if (state.draftId) await api(`/api/mail/${state.draftId}/trash`, { method: "POST" }).catch(() => null);
    storage.remove(localKey());
    state.draftId = null;
    state.dirty = false;
    show("empty");
    await Promise.all([loadList(), loadStatus()]);
  });

  // -------------------------------------------------------------------- AI
  function watchJob(jobId, onResult) {
    els.busy.classList.remove("hidden");
    els.busy.classList.add("flex");
    if (state.stream) state.stream.close();
    state.stream = new JobStream(jobId, {
      result: (result) => onResult(result || {}),
      error: (d) => toast((d && d.error) || "the AI could not finish", "error", 6000),
      end: () => {
        els.busy.classList.add("hidden");
        els.busy.classList.remove("flex");
        state.stream = null;
      },
    });
  }

  async function ensureDraft() {
    if (!state.draftId) {
      state.dirty = true;
      await saveNow();
    }
    return state.draftId;
  }

  async function aiWrite(mode, extra = {}) {
    try {
      const draftId = await ensureDraft();
      const values = fields();
      const firstTo = values.to.split(",")[0].trim();
      const body = { mode, draft_id: draftId, prompt: els.prompt.value.trim(), subject: values.subject, body: values.body, to_name: firstTo.includes("@") ? "" : firstTo, ...extra };
      if (mode === "draft" && state.replyTo) {
        body.mode = "reply";
        body.email_id = state.replyTo;
      }
      const { job_id: jobId } = await api("/api/mail/ai", { method: "POST", body });
      watchJob(jobId, (result) => {
        if (result.subject !== undefined) fill({ subject: result.subject, body: result.body });
        state.dirty = false;
        storage.remove(localKey());
        els.saved.textContent = `AI ${result.mode || mode} saved${result.provider ? " · " + result.provider : ""}`;
        toast("draft updated by the AI — review it before sending", "ok");
      });
    } catch (err) {
      errorToast(err);
    }
  }

  main.querySelector("#mail-ai-draft").addEventListener("click", () => {
    if (!els.prompt.value.trim() && !state.replyTo) {
      toast("tell the AI what to write first", "warn");
      els.prompt.focus();
      return;
    }
    aiWrite("draft");
  });
  els.prompt.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      main.querySelector("#mail-ai-draft").click();
    }
  });
  for (const btn of main.querySelectorAll("[data-tone]")) {
    btn.addEventListener("click", () => {
      if (!field("body").value.trim()) {
        toast("write (or AI-draft) something first", "warn");
        return;
      }
      aiWrite("rewrite", { tone: btn.dataset.tone });
    });
  }

  async function loadSuggestions() {
    const res = await api("/api/suggestions?context=email&limit=6");
    clear(els.suggestions);
    const placeholders = [];
    for (const item of res.items) {
      placeholders.push(item.placeholder);
      els.suggestions.append(h("button", {
        type: "button",
        class: `nyx-chip ${item.source === "memory" ? "is-memory" : ""}`,
        title: item.text,
        onclick: () => {
          els.prompt.value = item.prompt;
          els.prompt.focus();
        },
      }, icon(item.source === "memory" ? "brain" : "idea", { size: 13, color: item.source === "memory" ? "3fb2ef" : "8b98a8" }), h("span", { class: "truncate" }, item.text)));
    }
    if (placeholders.length) {
      let index = 0;
      els.prompt.placeholder = placeholders[0];
      field("body").placeholder = placeholders[0];
      clearInterval(state.placeholderTimer);
      state.placeholderTimer = setInterval(() => {
        index = (index + 1) % placeholders.length;
        if (!els.prompt.value) els.prompt.placeholder = placeholders[index];
      }, 6000);
    }
  }

  // ------------------------------------------------------------------ wiring
  for (const btn of main.querySelectorAll("[data-folder]")) {
    btn.addEventListener("click", async () => {
      await flushSave();
      state.folder = btn.dataset.folder;
      history.replaceState({}, "", `/mail?folder=${state.folder}`);
      show("empty");
      loadList().catch(errorToast);
    });
  }
  els.search.addEventListener("input", debounce(() => loadList().catch(errorToast), 300));
  main.querySelector("#mail-compose").addEventListener("click", () => openComposer(null));
  main.querySelector("#mail-sync").addEventListener("click", async () => {
    try {
      const { job_id: jobId } = await api("/api/mail/sync", { method: "POST" });
      toast("syncing inbox…");
      new JobStream(jobId, {
        result: (r) => toast(`inbox synced: ${r.added} new`, "ok"),
        error: (d) => toast((d && d.error) || "sync failed", "error", 6000),
        end: () => {
          if (state.folder === "inbox") loadList().catch(() => null);
          loadStatus().catch(() => null);
        },
      });
    } catch (err) {
      errorToast(err);
    }
  });
  const onHide = () => keepaliveSave();
  const onVisibility = () => {
    if (document.visibilityState === "hidden") keepaliveSave();
  };
  window.addEventListener("pagehide", onHide);
  document.addEventListener("visibilitychange", onVisibility);

  const reading = () => !!state.current && !els.reader.hidden;
  const offKeys = register("Mail", [
    { keys: "c", label: "compose", action: () => openComposer(null) },
    { keys: "j", label: "next e-mail", action: () => openRelative(1) },
    { keys: "k", label: "previous e-mail", action: () => openRelative(-1) },
    { keys: "r", label: "reply", when: () => reading() && state.current.folder !== "trash", action: () => reply(state.current, false) },
    { keys: "a", label: "reply all", when: () => reading() && state.current.folder !== "trash", action: () => reply(state.current, true) },
    { keys: ["delete", "#"], label: "move the open e-mail to trash", when: () => reading() && state.current.folder !== "trash", action: () => trash(state.current) },
    { keys: "mod+enter", label: "send the e-mail being written", allowInInput: true, when: () => !els.composer.hidden, action: () => els.composer.requestSubmit() },
  ]);
  show("empty");
  await Promise.all([loadStatus(), loadList()]).catch(errorToast);
  loadSuggestions().catch(console.error);
  if (data.draft) await openComposer(Number(data.draft)).catch(errorToast);
  else if (data.email) {
    const mail = state.emails.find((m) => m.id === Number(data.email)) || { id: Number(data.email), folder: "inbox", seen: true };
    open(mail).catch(errorToast);
  }

  return () => {
    offKeys();
    offMenu();
    state.disposed = true;
    keepaliveSave();
    clearInterval(state.placeholderTimer);
    if (state.stream) state.stream.close();
    window.removeEventListener("pagehide", onHide);
    document.removeEventListener("visibilitychange", onVisibility);
  };
}
