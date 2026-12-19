// Chat: streamed replies (job SSE, resumable), memory suggestions, action popups, drafts that survive closed tabs.
import { JobStream, api, clear, confirmDialog, copyText, debounce, download, errorToast, fmtTime, h, icon, promptDialog, storage, toast } from "../core.js";
import { renderInto } from "../md.js";
import { showAction, watchAction } from "../actions-ui.js";
import { speak } from "../speech.js";
import { contextMenu, moreButton } from "../contextmenu.js";
import { register } from "../shortcuts.js";
import { navigate } from "../app.js";
import { pictureTray, visionStatus, wireDrop, wirePaste } from "../picture-tray.js";
import { allPages, cursorParam, pager } from "../pager.js";

const PAGE = 50; // sessions / messages per request
let leftList = null; // the session list as it was a moment ago, when another session was opened from it

export async function init(main, data) {
  const els = {
    list: main.querySelector("#chat-list"),
    listScroll: main.querySelector("#chat-list-scroll"),
    filter: main.querySelector("#chat-filter"),
    messages: main.querySelector("#chat-messages"),
    older: main.querySelector("#chat-older"),
    scroll: main.querySelector("#chat-scroll"),
    form: main.querySelector("#chat-form"),
    input: main.querySelector("#chat-input"),
    send: main.querySelector("#chat-send"),
    title: main.querySelector("#chat-title"),
    character: main.querySelector("#chat-character"),
    route: main.querySelector("#chat-route"),
    provider: main.querySelector("#chat-provider"),
    suggestions: main.querySelector("#chat-suggestions"),
    sidebar: main.querySelector("#chat-sidebar"),
    attach: main.querySelector("#chat-attach"),
    file: main.querySelector("#chat-file"),
    tray: main.querySelector("#chat-attachments"),
    drop: main.querySelector("#chat-main"),
  };
  const place = leftList && performance.now() - leftList.at < 3000 ? leftList : null;
  leftList = null;
  const state = {
    conversationId: data.conversation_id || null,
    current: null, // the open conversation as the server described it (the list may not have it loaded)
    conversations: [], // the rows loaded so far
    filter: place ? place.filter : "",
    characters: [],
    character: null,
    streams: new Map(),
    nodes: new Map(),
    placeholderTimer: null,
    disposed: false,
  };
  const draftKey = () => `draft:${state.conversationId || "new"}`;

  // ------------------------------------------------------------ characters
  try {
    let activeId = null;
    state.characters = await allPages((cursor) => api(`/api/characters?limit=200${cursorParam(cursor)}`), (chars) => {
      if (chars.active_id !== undefined) activeId = chars.active_id;
      return chars.characters || [];
    });
    clear(els.character);
    for (const c of state.characters) els.character.append(h("option", { value: String(c.id), selected: c.id === activeId }, c.name));
    state.character = state.characters.find((c) => c.id === activeId) || state.characters[0] || null;
  } catch {
    els.character.append(h("option", { value: "" }, "NYX"));
  }
  els.character.addEventListener("change", async () => {
    state.character = state.characters.find((c) => String(c.id) === els.character.value) || null;
    if (state.conversationId && state.character) {
      await api(`/api/conversations/${state.conversationId}`, { method: "PATCH", body: { character_id: state.character.id } }).catch(errorToast);
    }
  });
  els.route.value = storage.get("chat:route", "auto");
  els.provider.value = storage.get("chat:provider", "auto");
  els.route.addEventListener("change", () => storage.set("chat:route", els.route.value));
  els.provider.addEventListener("change", () => storage.set("chat:provider", els.provider.value));

  // --------------------------------------------------------- conversations
  // Opening a session builds this page again: its list starts as long, filtered and scrolled as the old one was.
  const pageSize = Math.min(200, Math.max(PAGE, place ? place.rows : 0));
  els.filter.value = state.filter;
  const sessions = pager({
    after: els.list,
    load: (cursor, signal) => {
      const search = state.filter ? `&q=${encodeURIComponent(state.filter)}` : "";
      return api(`/api/conversations?limit=${pageSize}${search}${cursorParam(cursor)}`, { signal });
    },
    render: (result, first) => {
      if (first) state.conversations = [];
      const known = new Set(state.conversations.map((c) => c.id));
      const rows = result.conversations.filter((c) => !known.has(c.id)); // one that moved between two pages is listed once
      state.conversations.push(...rows);
      drawConversations(rows, first);
    },
  });

  async function firstConversations() {
    await sessions.reset();
    if (!place) return;
    let rows = 0;
    while (state.conversations.length < place.rows && state.conversations.length > rows && !sessions.done) {
      rows = state.conversations.length;
      await sessions.more();
    }
    els.listScroll.scrollTop = place.top;
    els.list.querySelector("[aria-current]")?.scrollIntoView({ block: "nearest" });
  }

  function drawConversations(rows, first) {
    if (first) clear(els.list);
    els.list.append(...rows.map(conversationRow));
    if (!els.list.childElementCount) els.list.append(h("li", { class: "p-2 text-mute" }, state.filter ? "no match" : "no sessions yet"));
  }

  function conversationRow(c) {
    const active = c.id === state.conversationId;
    return h("li", { class: "group relative", dataset: { convId: String(c.id) } }, h("a", {
      href: `/chat/${c.id}`,
      class: `flex items-center gap-2 py-1.5 pr-8 pl-2 text-[12.5px] no-underline ${active ? "bg-panel3 text-arch2" : "text-dim hover:bg-panel2 hover:text-fg"}`,
      "aria-current": active ? "page" : null,
    }, h("span", { class: "nyx-badge !px-1 !text-[9.5px]" }, c.mode),
      c.pinned ? h("span", { class: "flex-none", title: "pinned" }, icon("pin", { size: 11, color: "e3b341" })) : null,
      h("span", { class: "min-w-0 flex-1 truncate" }, c.title),
      h("span", { class: "text-[10px] text-mute" }, String(c.messages))),
    moreButton(() => conversationItems(c), { title: c.title, label: `options for ${c.title}`, cls: "nyx-row-more" }));
  }
  els.filter.addEventListener("input", debounce(() => {
    const term = els.filter.value.trim();
    if (state.disposed || term === state.filter) return;
    state.filter = term;
    sessions.reset().then(() => {
      els.listScroll.scrollTop = 0;
    });
  }, 200));

  function startNewSession() {
    history.pushState({}, "", "/chat");
    state.conversationId = null;
    older.reset(); // there is nothing to load for a new session: this forgets the old one's next page
    dropMessages();
    els.title.value = "new session";
    showGreeting();
    drawConversations(state.conversations, true);
    restoreDraft();
    els.input.focus();
  }
  main.querySelector("#chat-new").addEventListener("click", startNewSession);
  main.querySelector("#chat-toggle-list")?.addEventListener("click", () => {
    els.sidebar.classList.toggle("hidden");
    els.sidebar.classList.toggle("flex");
  });
  main.querySelector("#chat-delete").addEventListener("click", () => {
    const conv = currentConversation();
    if (conv) deleteConversation(conv).catch(errorToast);
  });

  // --------------------------------------------- conversation menu (right click / ⋯)
  const convById = (id) => state.conversations.find((c) => c.id === Number(id));
  function currentConversation() {
    if (!state.conversationId) return null;
    return convById(state.conversationId) || { pinned: false, ...state.current, id: state.conversationId, title: els.title.value };
  }

  async function renameConversation(conv) {
    const title = await promptDialog({ title: "rename session", label: "title", value: conv.title });
    if (title === null || title === undefined) return;
    const clean = title.trim().slice(0, 200);
    if (!clean || clean === conv.title) return;
    await api(`/api/conversations/${conv.id}`, { method: "PATCH", body: { title: clean } });
    if (conv.id === state.conversationId) els.title.value = clean;
    toast("renamed", "ok", 1200);
    await sessions.refresh();
  }

  async function togglePin(conv) {
    await api(`/api/conversations/${conv.id}`, { method: "PATCH", body: { pinned: !conv.pinned } });
    if (state.current && conv.id === state.conversationId) state.current.pinned = !conv.pinned;
    toast(conv.pinned ? "unpinned" : "pinned to the top", "ok", 1200);
    await sessions.refresh();
  }

  function exportConversation(conv, format = "md") {
    download(`/api/conversations/${conv.id}/export?format=${format}`);
    toast(`downloading "${conv.title}" as .${format}`, "ok", 1800);
  }

  async function deleteConversation(conv) {
    const ok = await confirmDialog({ title: "delete session", text: `Delete "${conv.title}" and its messages? (Files are not affected.)`, confirm: "delete", danger: true });
    if (!ok) return;
    await api(`/api/conversations/${conv.id}`, { method: "DELETE" });
    toast("session deleted", "ok", 1500);
    if (conv.id === state.conversationId) startNewSession();
    await sessions.refresh();
  }

  function conversationItems(conv) {
    const link = `/chat/${conv.id}`;
    const isCurrent = conv.id === state.conversationId;
    return [
      { label: isCurrent ? "open (current)" : "open", icon: "chat-message", href: link, disabled: isCurrent },
      { label: "open in new tab", icon: "expand", href: link, newTab: true },
      "-",
      { label: "rename…", icon: "rename", hint: isCurrent ? "f2" : "", action: () => renameConversation(conv) },
      { label: conv.pinned ? "unpin" : "pin to top", icon: "pin", hint: isCurrent ? "alt+p" : "", action: () => togglePin(conv) },
      { header: "download" },
      { label: "as Markdown (.md)", icon: "download", hint: isCurrent ? "alt+shift+e" : "", action: () => exportConversation(conv, "md") },
      { label: "as plain text (.txt)", icon: "download", action: () => exportConversation(conv, "txt") },
      { label: "as JSON (.json)", icon: "download", action: () => exportConversation(conv, "json") },
      "-",
      { label: "copy link", icon: "copy", action: () => copyText(new URL(link, location.href).href).then(() => toast("link copied", "ok", 1200)) },
      { label: "delete…", icon: "trash", danger: true, action: () => deleteConversation(conv) },
    ];
  }
  const offListMenu = contextMenu(els.list, "li[data-conv-id]", (li) => {
    const conv = convById(li.dataset.convId);
    return conv ? conversationItems(conv) : [];
  }, { title: (li) => (convById(li.dataset.convId) || {}).title || "session" });
  main.querySelector("#chat-delete").before(moreButton(() => {
    const conv = currentConversation();
    return conv ? conversationItems(conv) : [{ label: "new session", icon: "plus-math", hint: "alt+n", action: startNewSession }];
  }, { title: () => (currentConversation() || {}).title || "new session", label: "session options" }));
  els.title.addEventListener("change", async () => {
    if (!state.conversationId) return;
    await api(`/api/conversations/${state.conversationId}`, { method: "PATCH", body: { title: els.title.value.slice(0, 200) } }).catch(errorToast);
    sessions.refresh();
  });

  // ------------------------------------------------------------- messages
  function nearBottom() {
    return els.scroll.scrollHeight - els.scroll.scrollTop - els.scroll.clientHeight < 140;
  }
  function scrollDown(force = false) {
    if (force || nearBottom()) els.scroll.scrollTop = els.scroll.scrollHeight;
  }

  function avatar(role) {
    const box = h("div", { class: "nyx-avatar" });
    if (role === "user") box.textContent = "you";
    else if (state.character && state.character.photo_url) box.append(h("img", { src: state.character.photo_url, alt: "" }));
    else box.textContent = (state.character ? state.character.name : "NYX").slice(0, 3);
    return box;
  }

  function messageNode(msg) {
    const content = h("div", { class: "nyx-md" });
    const meta = h("div", { class: "nyx-msg-meta" },
      h("span", { class: "who" }, msg.role === "user" ? "you" : state.character ? state.character.name : "NYX"),
      h("span", {}, fmtTime(msg.created_at)));
    const badges = h("span", { class: "flex gap-1" });
    meta.append(badges);
    const tools = h("div", { class: "mt-1 flex gap-1 opacity-60 transition-opacity hover:opacity-100" });
    const actionsBox = h("div", { class: "mt-2 flex flex-col gap-1.5" });
    const node = h("div", { class: `nyx-msg nyx-msg-${msg.role}`, dataset: { id: String(msg.id) } }, avatar(msg.role),
      h("div", { class: "min-w-0 flex-1" }, meta, content, actionsBox, tools));
    const entry = { msg, node, content, badges, tools, actionsBox, text: msg.content || "", pending: false };
    state.nodes.set(msg.id, entry);
    draw(entry);
    renderTools(entry);
    return entry;
  }

  function setBadges(entry) {
    clear(entry.badges);
    const m = entry.msg;
    if (m.provider) entry.badges.append(h("span", { class: "nyx-badge nyx-badge-arch" }, m.provider));
    if (m.route) entry.badges.append(h("span", { class: "nyx-badge" }, m.route));
    if (m.status === "streaming") entry.badges.append(h("span", { class: "nyx-badge nyx-badge-warn" }, h("span", { class: "nyx-spinner !h-2.5 !w-2.5" }), "generating"));
    if (m.status === "error") entry.badges.append(h("span", { class: "nyx-badge nyx-badge-bad" }, "error"));
    if (m.status === "cancelled") entry.badges.append(h("span", { class: "nyx-badge" }, "stopped"));
    for (const fb of (m.meta && m.meta.fallbacks) || []) entry.badges.append(h("span", { class: "nyx-badge nyx-badge-warn", title: fb.reason }, `${fb.from} ✗`));
  }

  function draw(entry) {
    if (entry.msg.role === "user") {
      clear(entry.content);
      const pictures = (entry.msg.meta && entry.msg.meta.images) || [];
      if (pictures.length) entry.content.append(pictureGrid(pictures));
      if (entry.text) entry.content.append(h("p", { class: "whitespace-pre-wrap" }, entry.text));
    } else {
      renderInto(entry.content, entry.text || "");
      if (entry.msg.status === "streaming") entry.content.classList.add("nyx-cursor");
      else entry.content.classList.remove("nyx-cursor");
    }
    setBadges(entry);
  }

  // a message that changes while it streams in: at most one redraw per frame
  function paint(entry) {
    if (entry.pending) return;
    entry.pending = true;
    requestAnimationFrame(() => {
      entry.pending = false;
      const stick = nearBottom();
      draw(entry);
      if (stick) scrollDown(true);
    });
  }

  function renderTools(entry) {
    clear(entry.tools);
    const m = entry.msg;
    const btn = (name, label, fn) => h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm !px-1.5", type: "button", title: label, "aria-label": label, onclick: fn }, icon(name, { size: 13 }), label);
    entry.tools.append(btn("copy", "copy", () => copyText(entry.text).then(() => toast("copied", "ok", 1200))));
    if (m.role === "assistant") {
      if (m.status === "streaming") entry.tools.append(btn("stop-squared", "stop", () => stopMessage(m)));
      else {
        entry.tools.append(btn("refresh", "regenerate", () => regenerate(entry)));
        entry.tools.append(btn("speaker", "speak", () => readAloud(entry)));
      }
    }
    entry.tools.append(moreButton(() => messageItems(entry, null), { title: m.role === "user" ? "your message" : "reply", label: "more message options", cls: "nyx-more-inline" }));
  }

  function stopMessage(m) {
    return api(`/api/chat/messages/${m.id}/stop`, { method: "POST" }).catch(errorToast);
  }

  function readAloud(entry) {
    return speak(entry.text, { characterId: state.character ? state.character.id : null }).catch(errorToast);
  }

  // messages from the server name their proposals only: the document or mail itself is loaded when it is opened
  async function openAction(action) {
    const full = action.preview ? action : await api(`/api/actions/${action.id}`);
    if (full.status === "preparing") watchAction(full);
    else showAction(full);
  }

  function renderActions(entry, actions) {
    clear(entry.actionsBox);
    for (const action of actions) {
      entry.actionsBox.append(h("button", {
        type: "button",
        class: "nyx-chip is-memory",
        onclick: () => openAction(action).catch(errorToast),
      }, icon("sparkling", { size: 13, color: "3fb2ef" }), `${action.label}: ${action.title}`, h("span", { class: "nyx-badge" }, action.status)));
    }
  }

  function attachStream(entry, from = "0") {
    const m = entry.msg;
    if (!m.job_id || state.streams.has(m.id)) return;
    if (from === "0") entry.text = "";
    const stream = new JobStream(m.job_id, {
      reset: () => {
        entry.text = "";
        paint(entry);
      },
      provider: (d) => {
        m.provider = d.provider;
        m.route = d.route;
        paint(entry);
      },
      fallback: (d) => {
        m.meta = m.meta || {};
        m.meta.fallbacks = [...(m.meta.fallbacks || []), d];
        paint(entry);
      },
      delta: (d) => {
        entry.text += d.text;
        paint(entry);
      },
      error: (d) => {
        m.status = "error";
        if (!entry.text) entry.text = `⚠ ${(d && d.error) || "generation failed"}`;
      },
      end: (d) => {
        m.status = d.status === "succeeded" ? "done" : d.status === "cancelled" ? "cancelled" : "error";
        state.streams.delete(m.id);
        paint(entry);
        renderTools(entry);
        storage.remove(`stream:${m.id}`);
        sessions.refresh();
      },
    }, { from });
    state.streams.set(m.id, stream);
  }

  async function regenerate(entry) {
    try {
      const msg = await api(`/api/chat/messages/${entry.msg.id}/regenerate`, { method: "POST" });
      entry.msg = msg;
      entry.text = "";
      paint(entry);
      renderTools(entry);
      attachStream(entry);
    } catch (err) {
      errorToast(err);
    }
  }

  // ------------------------------------------------ message menu (right click / ⋯)
  function putInComposer(text, { replace = false } = {}) {
    els.input.value = replace || !els.input.value.trim() ? text : `${text}${els.input.value}`;
    autoGrow();
    saveDraft();
    els.input.focus();
    els.input.setSelectionRange(els.input.value.length, els.input.value.length);
  }

  function lastAssistant() {
    let last = null; // by id: older messages are added to the map after newer ones
    for (const entry of state.nodes.values()) if (entry.msg.role === "assistant" && (!last || entry.msg.id > last.msg.id)) last = entry;
    return last;
  }

  function streamingEntry() {
    for (const entry of state.nodes.values()) if (entry.msg.status === "streaming") return entry;
    return null;
  }

  // ------------------------------------------------------------- pictures
  function pictureGrid(pictures) {
    const grid = h("div", { class: `nyx-msg-images ${pictures.length === 1 ? "is-single" : ""}` });
    pictures.forEach((picture, index) => {
      const ratio = picture.width && picture.height ? `${picture.width} / ${picture.height}` : "4 / 3";
      grid.append(h("button", {
        type: "button", class: "nyx-msg-image", title: picture.name, dataset: { index: String(index) },
        "aria-label": `open picture ${picture.name}`, style: { aspectRatio: ratio },
        onclick: () => lightbox(pictures, index),
      }, h("img", { src: `/api/chat/images/${picture.file_id}?w=${pictures.length === 1 ? 720 : 360}`, alt: picture.name, loading: "lazy", decoding: "async" })));
    });
    return grid;
  }

  function lightbox(pictures, start) {
    let index = start;
    const img = h("img", { class: "nyx-lightbox-img", alt: "" });
    const caption = h("div", { class: "nyx-lightbox-caption" });
    const prev = h("button", { type: "button", class: "nyx-lightbox-nav is-prev", "aria-label": "previous picture" }, "‹");
    const next = h("button", { type: "button", class: "nyx-lightbox-nav is-next", "aria-label": "next picture" }, "›");
    const close = h("button", { type: "button", class: "nyx-lightbox-close", "aria-label": "close" }, "✕");
    const box = h("div", { class: "nyx-lightbox", role: "dialog", "aria-modal": "true", "aria-label": "picture", tabindex: "-1" }, img, caption, prev, next, close);
    function show(i) {
      index = (i + pictures.length) % pictures.length;
      const picture = pictures[index];
      img.src = `/api/chat/images/${picture.file_id}`;
      img.alt = picture.name;
      const size = picture.width && picture.height ? ` · ${picture.width}×${picture.height}` : "";
      caption.replaceChildren(h("span", {}, `${picture.name}${size}${pictures.length > 1 ? ` · ${index + 1}/${pictures.length}` : ""}`),
        h("a", { href: `/api/files/download?path=${encodeURIComponent(picture.rel_path || "")}`, download: "", "data-no-pjax": "", class: "nyx-lightbox-link" }, "download"));
      prev.hidden = next.hidden = pictures.length < 2;
    }
    function end() {
      document.removeEventListener("keydown", onKey, true);
      box.remove();
    }
    function onKey(event) {
      if (event.key === "Escape") end();
      else if (event.key === "ArrowLeft") show(index - 1);
      else if (event.key === "ArrowRight") show(index + 1);
      else return;
      event.preventDefault();
      event.stopImmediatePropagation();
    }
    box.addEventListener("click", (event) => {
      if (event.target === box || event.target === close) end();
    });
    prev.addEventListener("click", () => show(index - 1));
    next.addEventListener("click", () => show(index + 1));
    document.addEventListener("keydown", onKey, true);
    document.body.append(box);
    show(index);
    box.focus();
  }

  const tray = pictureTray(els.tray, {
    onChange: () => {
      els.send.title = tray && tray.busy() ? "waiting for the pictures to finish scanning" : "";
    },
  });
  const addFiles = (list) => {
    if (tray.add(list)) els.input.focus();
  };
  try { // a screenshot (or anything else) sent to chat waits here for the next message
    const handed = JSON.parse(sessionStorage.getItem("chat:pending-pictures") || "[]");
    sessionStorage.removeItem("chat:pending-pictures");
    for (const picture of Array.isArray(handed) ? handed : []) tray.addReady(picture);
  } catch {
    sessionStorage.removeItem("chat:pending-pictures");
  }

  function pickFiles() {
    els.file.click();
  }

  function messageItems(entry, event) {
    const m = entry.msg;
    const items = [];
    const target = event && event.target && event.target.closest ? event.target : null;
    const link = target ? target.closest("a[href]") : null;
    if (link && entry.node.contains(link)) {
      items.push({ header: "link" },
        { label: "open link in new tab", icon: "expand", href: link.href, newTab: true },
        { label: "copy link address", icon: "copy", action: () => copyText(link.href).then(() => toast("link copied", "ok", 1200)) }, "-");
    }
    const pictureButton = target ? target.closest(".nyx-msg-image") : null;
    const pictures = (m.meta && m.meta.images) || [];
    if (pictureButton && entry.node.contains(pictureButton) && pictures.length) {
      const picture = pictures[Number(pictureButton.dataset.index) || 0];
      items.push({ header: "picture" },
        { label: "open picture", icon: "image", action: () => lightbox(pictures, Number(pictureButton.dataset.index) || 0) },
        { label: "download picture", icon: "download", href: `/api/files/download?path=${encodeURIComponent(picture.rel_path || "")}` },
        { label: "show in files", icon: "opened-folder", href: `/files?path=${encodeURIComponent((picture.rel_path || "").split("/").slice(0, -1).join("/"))}` }, "-");
    }
    const pre = target ? target.closest("pre") : null;
    if (pre && entry.node.contains(pre)) {
      items.push({ label: "copy code block", icon: "source-code", action: () => copyText((pre.querySelector("code") || pre).textContent).then(() => toast("code copied", "ok", 1200)) });
    }
    const selection = window.getSelection ? window.getSelection() : null;
    const selected = selection ? String(selection).trim() : "";
    if (selected && selection.anchorNode && entry.node.contains(selection.anchorNode)) {
      items.push({ label: "copy selection", icon: "copy", hint: "mod+c", action: () => copyText(selected).then(() => toast("copied", "ok", 1200)) });
    }
    const isLast = lastAssistant() === entry;
    items.push(
      { label: "copy text", icon: "copy", action: () => copyText(entry.content.innerText || entry.text).then(() => toast("copied", "ok", 1200)) },
      m.role === "assistant" ? { label: "copy as Markdown", icon: "document", hint: isLast ? "alt+c" : "", action: () => copyText(entry.text).then(() => toast("Markdown copied", "ok", 1200)) } : null,
      { label: "quote in reply", icon: "reply", action: () => putInComposer(`${entry.text.split("\n").map((line) => `> ${line}`).join("\n")}\n\n`) },
      m.role === "user" ? { label: "edit & send again", icon: "edit", action: () => putInComposer(entry.text, { replace: true }) } : null,
    );
    if (m.role === "assistant") {
      items.push("-");
      if (m.status === "streaming") items.push({ label: "stop generating", icon: "stop-squared", hint: "escape", action: () => stopMessage(m) });
      else {
        items.push({ label: "read aloud", icon: "speaker", action: () => readAloud(entry) },
          { label: "regenerate", icon: "refresh", hint: isLast ? "alt+r" : "", action: () => regenerate(entry) });
      }
    }
    return items;
  }
  const offMessageMenu = contextMenu(els.messages, ".nyx-msg", (node, event) => {
    const entry = state.nodes.get(Number(node.dataset.id));
    return entry ? messageItems(entry, event) : [];
  }, { title: (node) => (node.classList.contains("nyx-msg-user") ? "your message" : "reply") });

  function showGreeting() {
    if (els.messages.childElementCount) return;
    const name = state.character ? state.character.name : "NYX";
    const greeting = (state.character && state.character.greeting) || `Hey, I'm ${name}. What's on your mind?`;
    els.messages.append(h("div", { class: "nyx-empty" },
      h("pre", { class: "nyx-glow text-arch2" }, `[${name.toLowerCase()}@neuronyx ~]$ ./hello`),
      h("p", { class: "max-w-md text-dim" }, greeting),
      h("p", { class: "text-[11px] text-mute" }, "Try: “plan a 3-day trip to Kyoto” · “write a python function to dedupe a list” · “make a 5 slide deck about solar power”")));
  }

  function dropMessages() {
    for (const stream of state.streams.values()) stream.close();
    state.streams.clear();
    state.nodes.clear();
    clear(els.messages);
  }

  function openedConversation(conversation) {
    state.current = conversation;
    els.title.value = conversation.title;
    const found = conversation.character && state.characters.find((c) => c.id === conversation.character.id);
    if (found) {
      state.character = found;
      els.character.value = String(found.id);
    }
  }

  // The newest messages first; scrolling up to the top loads the ones before them.
  const older = pager({
    after: els.older,
    label: "older messages",
    load: async (cursor, signal) => (state.conversationId
      ? api(`/api/conversations/${state.conversationId}/messages?limit=${PAGE}${cursorParam(cursor)}`, { signal })
      : { messages: [] }),
    render: (result, first) => {
      const reading = first ? null : els.messages.firstElementChild;
      const top = reading ? reading.getBoundingClientRect().top : 0;
      if (first) {
        dropMessages();
        state.current = null;
        if (result.conversation) openedConversation(result.conversation);
      }
      const entries = result.messages.map(messageNode);
      els.messages.prepend(...entries.map((entry) => entry.node));
      for (const entry of entries) {
        const ids = (entry.msg.meta && entry.msg.meta.actions) || [];
        if (ids.length) renderActions(entry, ids.map((id) => result.actions[id]).filter(Boolean));
        if (entry.msg.status === "streaming") attachStream(entry, "0");
      }
      showGreeting();
      queueMicrotask(() => { // the pager has shown or hidden its button by then, and nothing is on screen yet
        if (reading) els.scroll.scrollTop += reading.getBoundingClientRect().top - top; // what is being read stays where it is
        else scrollDown(true);
      });
    },
  });
  const opened = older.reset();

  // ------------------------------------------------------------- composer
  function autoGrow() {
    els.input.style.height = "auto";
    els.input.style.height = Math.min(els.input.scrollHeight, window.innerHeight * 0.4) + "px";
  }
  const saveDraft = debounce(() => storage.set(draftKey(), els.input.value), 300);
  function restoreDraft() {
    els.input.value = storage.get(draftKey(), "") || "";
    autoGrow();
  }
  els.input.addEventListener("input", () => {
    autoGrow();
    saveDraft();
  });
  els.input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      els.form.requestSubmit();
    }
  });
  els.form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = els.input.value.trim();
    if (!text && !tray.count()) return;
    els.send.disabled = true;
    try {
      if (tray.busy()) toast("waiting for the pictures to finish scanning…", "info", 2000);
      const ready = await tray.settle();
      if (tray.failed()) toast("pictures that failed were left out", "warn");
      if (!text && !ready.length) return;
      await opened; // the history is drawn first: it would replace a message that is already there
      const result = await api("/api/chat/send", {
        method: "POST",
        body: {
          text,
          conversation_id: state.conversationId,
          character_id: state.character ? state.character.id : null,
          route: els.route.value,
          provider: els.provider.value,
          images: ready,
        },
      });
      storage.remove(draftKey());
      els.input.value = "";
      tray.clear();
      autoGrow();
      if (!state.conversationId) {
        state.conversationId = result.conversation_id;
        history.replaceState({}, "", `/chat/${state.conversationId}`);
        clear(els.messages);
        const firstLine = text ? text.split("\n")[0].trim() : `Picture: ${(result.user_message.meta.images || [{}])[0].name || "image"}`;
        els.title.value = firstLine.length > 60 ? firstLine.slice(0, 59) + "…" : firstLine;
      }
      const userEntry = messageNode(result.user_message);
      const botEntry = messageNode(result.assistant_message);
      els.messages.append(userEntry.node, botEntry.node);
      if (result.actions && result.actions.length) {
        renderActions(botEntry, result.actions);
        for (const action of result.actions) watchAction(action, () => renderActions(botEntry, result.actions));
      }
      attachStream(botEntry, "0");
      scrollDown(true);
      sessions.refresh();
    } catch (err) {
      errorToast(err, "send failed");
    } finally {
      els.send.disabled = false;
      els.input.focus();
    }
  });

  els.attach.addEventListener("click", pickFiles);
  els.file.addEventListener("change", () => {
    addFiles(els.file.files);
    els.file.value = "";
  });
  const offPaste = wirePaste(els.input, addFiles);
  const offDrop = wireDrop(els.drop, addFiles);
  visionStatus().then((info) => {
    if (!info.available) {
      els.attach.classList.add("text-warn");
      els.attach.title = "no model that can see pictures is reachable right now (local Gemma needs a multimodal gateway, or add a cloud key)";
    }
  });

  // ---------------------------------------------------------- suggestions
  async function loadSuggestions() {
    const result = await api("/api/suggestions?context=chat&limit=5");
    clear(els.suggestions);
    const items = result.items || [];
    for (const item of items) {
      els.suggestions.append(h("button", {
        type: "button",
        class: `nyx-chip ${item.source === "memory" ? "is-memory" : ""}`,
        title: item.text,
        onclick: () => {
          els.input.value = item.prompt;
          autoGrow();
          els.input.focus();
        },
      }, icon(item.source === "memory" ? "brain" : "idea", { size: 13, color: item.source === "memory" ? "3fb2ef" : "8b98a8" }),
        h("span", { class: "truncate" }, item.source === "memory" ? item.text : item.text)));
    }
    scrollDown(); // the chips make the composer taller: whoever was reading the end still sees it
    const placeholders = items.map((item) => item.placeholder);
    let index = 0;
    clearInterval(state.placeholderTimer);
    if (placeholders.length) {
      els.input.placeholder = placeholders[0];
      state.placeholderTimer = setInterval(() => {
        index = (index + 1) % placeholders.length;
        if (!els.input.value) els.input.placeholder = placeholders[index];
      }, 6000);
    }
  }

  await Promise.all([firstConversations(), opened]);
  loadSuggestions().catch(console.error);
  restoreDraft();
  const prompt = new URLSearchParams(location.search).get("prompt");
  if (prompt) {
    els.input.value = prompt;
    autoGrow();
  }
  els.input.focus();

  // ------------------------------------------------------------- shortcuts
  async function step(delta) {
    const list = state.conversations;
    if (!list.length) return;
    const index = list.findIndex((c) => c.id === state.conversationId);
    const next = index < 0 ? (delta > 0 ? 0 : list.length - 1) : index + delta;
    if (next === list.length) await sessions.more(); // the last row loaded so far: the next session is on the next page
    if (next >= 0 && next < list.length) navigate(`/chat/${list[next].id}`);
  }
  const offKeys = register("Chat", [
    { keys: "alt+n", label: "new session", allowInInput: true, action: startNewSession },
    { keys: "alt+a", label: "attach pictures (or paste / drop them)", allowInInput: true, action: pickFiles },
    { keys: "i", label: "write a message (focus the box)", action: () => els.input.focus() },
    { keys: "escape", label: "stop generating", allowInInput: true, when: () => !!streamingEntry(), action: () => stopMessage(streamingEntry().msg) },
    { keys: "alt+r", label: "regenerate the last reply", allowInInput: true, when: () => !!lastAssistant() && lastAssistant().msg.status !== "streaming", action: () => regenerate(lastAssistant()) },
    { keys: "alt+c", label: "copy the last reply (Markdown)", allowInInput: true, when: () => !!lastAssistant(), action: () => copyText(lastAssistant().text).then(() => toast("reply copied", "ok", 1200)) },
    { keys: "alt+arrowup", label: "previous session", allowInInput: true, action: () => step(-1) },
    { keys: "alt+arrowdown", label: "next session", allowInInput: true, action: () => step(1) },
    { keys: "f2", label: "rename this session", allowInInput: true, when: () => !!state.conversationId, action: () => renameConversation(currentConversation()).catch(errorToast) },
    { keys: "alt+p", label: "pin / unpin this session", allowInInput: true, when: () => !!state.conversationId, action: () => togglePin(currentConversation()).catch(errorToast) },
    { keys: "alt+shift+e", label: "download this session (Markdown)", allowInInput: true, when: () => !!state.conversationId, action: () => exportConversation(currentConversation(), "md") },
  ]);

  return () => {
    state.disposed = true;
    leftList = { rows: state.conversations.length, top: els.listScroll.scrollTop, filter: state.filter, at: performance.now() };
    clearInterval(state.placeholderTimer);
    for (const stream of state.streams.values()) stream.close();
    offKeys();
    offPaste();
    offDrop();
    tray.clear();
    offListMenu();
    offMessageMenu();
  };
}
