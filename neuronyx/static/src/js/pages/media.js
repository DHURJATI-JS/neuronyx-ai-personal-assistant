// Media library: tabs, filters, cards, rights-confirmed streaming upload (XHR progress), AI DJ, edit/delete/undo.
import { api, clear, confirmDialog, copyText, csrfToken, debounce, download, errorToast, fmtBytes, fmtDuration, h, icon, modal, toast } from "../core.js";
import { player } from "../player.js";
import { contextMenu, moreButton } from "../contextmenu.js";
import { cursorParam, pager } from "../pager.js";
import { register } from "../shortcuts.js";

const VIDEO_WORDS = ["movie", "video", "film", "show", "episode", "clip", "series", "trailer", "documentary", "watch"];
const AUDIO_WORDS = ["music", "song", "track", "playlist", "album", "listen", "tune"];
const QUEUE_AHEAD = 5;

// The player goes through the whole list, not just the pages on screen: when its queue runs low, the next page of the
// list it was started from is added. Lives outside the page, like the player itself (playback survives navigation).
let source = null; // { queue, query, cursor }

async function topUpQueue() {
  const from = source;
  if (!from || !from.cursor || from.busy || player.queue !== from.queue || player.index < from.queue.length - QUEUE_AHEAD) return;
  from.busy = true;
  try {
    const data = await api(`/api/media?${from.query}${cursorParam(from.cursor)}`);
    const queued = new Set(from.queue.map((item) => item.id));
    from.queue.push(...data.items.filter((item) => !queued.has(item.id)));
    from.cursor = data.next_cursor;
  } catch (err) {
    console.debug("queue not extended", err); // the next track change tries again
    return;
  } finally {
    from.busy = false;
  }
  topUpQueue();
}
player.onChange(topUpQueue);

function uploadFile(url, file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", url);
    xhr.setRequestHeader("X-CSRF-Token", csrfToken());
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.setRequestHeader("Accept", "application/json");
    xhr.upload.addEventListener("progress", (event) => {
      if (event.lengthComputable) onProgress(event.loaded / event.total);
    });
    xhr.addEventListener("load", () => {
      let body = {};
      try {
        body = JSON.parse(xhr.responseText || "{}");
      } catch {
        body = {};
      }
      if (xhr.status >= 200 && xhr.status < 300) resolve(body);
      else reject(new Error(typeof body.detail === "string" ? body.detail : `upload failed (${xhr.status})`));
    });
    xhr.addEventListener("error", () => reject(new Error("network error during upload")));
    xhr.send(file);
  });
}

export async function init(main, data) {
  const els = {
    grid: main.querySelector("#media-grid"),
    search: main.querySelector("#media-search"),
    category: main.querySelector("#media-category"),
    moods: main.querySelector("#media-moods"),
    count: main.querySelector("#media-count"),
    datalist: main.querySelector("#media-categories"),
    upload: main.querySelector("#media-upload"),
    form: main.querySelector("#media-upload-form"),
    picker: main.querySelector("#media-mood-picker"),
    progress: main.querySelector("#media-upload-progress"),
    error: main.querySelector("#media-upload-error"),
    dj: main.querySelector("#media-dj"),
    reason: main.querySelector("#media-dj-reason"),
  };
  const state = { tab: data.tab || "audio", mood: "", items: [], query: "", cursor: null, picked: new Set() };

  // ------------------------------------------------------------- filters
  function markTab() {
    for (const btn of main.querySelectorAll("[data-tab]")) btn.classList.toggle("nyx-btn-ghost", btn.dataset.tab !== state.tab);
  }

  async function loadFacets() {
    const f = await api(`/api/media/facets?kind=${state.tab}`);
    const current = els.category.value;
    clear(els.category).append(h("option", { value: "" }, "all categories"));
    clear(els.datalist);
    for (const c of f.categories) {
      els.category.append(h("option", { value: c.name, selected: c.name === current }, `${c.name} (${c.count})`));
      els.datalist.append(h("option", { value: c.name }));
    }
    if (current && !f.categories.some((c) => c.name === current)) els.category.append(h("option", { value: current, selected: true }, current));
    clear(els.moods);
    const moods = f.moods.slice(0, 14).map((m) => m.name);
    if (state.mood && !moods.includes(state.mood)) moods.push(state.mood);
    for (const mood of ["", ...moods]) {
      els.moods.append(h("button", {
        type: "button",
        class: `nyx-chip !py-0.5 ${state.mood === mood ? "is-memory" : ""}`,
        onclick: () => {
          state.mood = mood;
          loadFacets().catch(console.error);
          list.reset();
        },
      }, mood || "any mood"));
    }
    clear(els.picker);
    for (const mood of f.presets) {
      els.picker.append(h("button", {
        type: "button",
        class: `nyx-chip !py-0.5 ${state.picked.has(mood) ? "is-memory" : ""}`,
        "aria-pressed": state.picked.has(mood) ? "true" : "false",
        onclick: (event) => {
          if (state.picked.has(mood)) state.picked.delete(mood);
          else state.picked.add(mood);
          event.currentTarget.classList.toggle("is-memory", state.picked.has(mood));
          event.currentTarget.setAttribute("aria-pressed", state.picked.has(mood) ? "true" : "false");
        },
      }, mood));
    }
  }

  function query() {
    const params = new URLSearchParams({ kind: state.tab, limit: "50" });
    if (els.category.value) params.set("category", els.category.value);
    if (state.mood) params.set("mood", state.mood);
    if (els.search.value.trim()) params.set("q", els.search.value.trim());
    return params.toString();
  }

  const list = pager({
    after: els.grid,
    load: (cursor, signal) => {
      if (!cursor) state.query = query();
      return api(`/api/media?${state.query}${cursorParam(cursor)}`, { signal });
    },
    render: (data, first) => {
      if (first) {
        state.items = [];
        clear(els.grid);
      }
      state.items.push(...data.items);
      state.cursor = data.next_cursor;
      els.count.textContent = `${state.items.length}${state.cursor ? "+" : ""} ${state.tab === "video" ? "video(s)" : "track(s)"}`;
      for (const item of data.items) els.grid.append(card(item));
      if (!state.items.length) {
        els.grid.append(h("div", { class: "nyx-empty col-span-full" }, icon(state.tab === "video" ? "film-reel" : "musical-notes", { size: 40, color: "566373" }),
          h("p", {}, "Nothing here yet. Upload music or videos you own — the AI DJ picks from them by category and mood.")));
      }
    },
  });
  const reload = () => Promise.all([loadFacets(), list.refresh()]); // after a change: the place in the list stays

  // play one item and go on with the list it is in (``queue``: another order of it, or only a part)
  function playFrom(item, queue = state.items, cursor = state.cursor) {
    source = { queue: [...queue], query: state.query, cursor };
    player.play(item, { queue: source.queue });
  }

  function mediaItems(item) {
    const isCurrent = player.current && player.current.id === item.id && player.current.kind === item.kind;
    return [
      { label: isCurrent ? "play / pause" : item.kind === "video" ? "watch" : "play", icon: "play", hint: isCurrent ? "space" : "", action: () => (isCurrent ? player.toggle() : playFrom(item)) },
      { label: "play next", icon: "next", action: () => player.enqueue(item, { next: true }) },
      { label: "add to queue", icon: "plus-math", action: () => player.enqueue(item) },
      "-",
      { label: "edit details…", icon: "edit", action: () => edit(item) },
      { label: "download", icon: "download", action: () => download(item.stream_url) },
      { label: "copy title", icon: "copy", action: () => copyText([item.title, item.artist].filter(Boolean).join(" — ")).then(() => toast("copied", "ok", 1200)) },
      "-",
      { label: "move to recycle bin…", icon: "trash", danger: true, action: () => remove(item) },
    ];
  }

  function card(item) {
    const isVideo = item.kind === "video";
    return h("article", { class: "nyx-card flex flex-col gap-2", dataset: { mediaId: String(item.id) } },
      h("div", { class: "flex items-start gap-3" },
        h("button", {
          type: "button",
          class: "grid h-12 w-12 shrink-0 place-items-center border border-line2 bg-void hover:border-arch",
          "aria-label": `play ${item.title}`,
          onclick: () => playFrom(item),
        }, icon(isVideo ? "circled-play" : "play", { size: 24, color: "3fb2ef" })),
        h("div", { class: "min-w-0 flex-1" },
          h("div", { class: "truncate font-bold", title: item.title }, item.title),
          h("div", { class: "truncate text-[11.5px] text-dim" }, item.artist || "unknown artist"),
          h("div", { class: "mt-1 flex flex-wrap gap-1" }, h("span", { class: "nyx-badge nyx-badge-arch" }, item.category),
            ...(item.moods || []).map((m) => h("span", { class: "nyx-badge" }, m))))),
      item.description ? h("p", { class: "line-clamp-2 text-[11.5px] text-mute" }, item.description) : null,
      h("div", { class: "mt-auto flex items-center gap-2 text-[11px] text-mute" },
        h("span", {}, fmtDuration(item.duration_s)), h("span", {}, fmtBytes(item.size)), h("span", {}, `${item.play_count} plays`),
        h("span", { class: "ml-auto flex gap-1" },
          h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm", "aria-label": "edit details", onclick: () => edit(item) }, icon("edit", { size: 13 })),
          h("button", { type: "button", class: "nyx-btn nyx-btn-ghost nyx-btn-sm", "aria-label": "move to recycle bin", onclick: () => remove(item) }, icon("trash", { size: 13 })),
          moreButton(() => mediaItems(item), { title: item.title, label: `more options for ${item.title}`, cls: "nyx-more-inline" }))));
  }
  const offMenu = contextMenu(els.grid, "article[data-media-id]", (el) => {
    const item = state.items.find((i) => String(i.id) === el.dataset.mediaId);
    return item ? mediaItems(item) : [];
  }, { title: (el) => (state.items.find((i) => String(i.id) === el.dataset.mediaId) || {}).title || "media" });

  async function edit({ id }) {
    let item;
    try {
      item = await api(`/api/media/${id}`); // the list shortens the description
    } catch (err) {
      errorToast(err);
      return;
    }
    const make = (name, value, attrs = {}) => {
      const input = h("input", { class: "nyx-input", name, ...attrs });
      input.value = value || "";
      return h("label", { class: "block" }, h("span", { class: "nyx-label" }, name), input);
    };
    const body = h("div", { class: "space-y-2" }, make("title", item.title, { maxlength: "200" }), make("artist", item.artist, { maxlength: "200" }),
      make("category", item.category, { maxlength: "80" }), make("moods", (item.moods || []).join(", ")), make("tags", (item.tags || []).join(", ")),
      make("description", item.description, { maxlength: "4000" }));
    const result = await modal({
      title: `edit — ${item.title}`,
      body,
      actions: [{ label: "cancel", cls: "nyx-btn-ghost", value: null }, { label: "save", cls: "nyx-btn-primary", value: () => true }],
    });
    if (!result) return;
    const value = (name) => body.querySelector(`[name="${name}"]`).value;
    try {
      await api(`/api/media/${item.id}`, {
        method: "PATCH",
        body: { title: value("title"), artist: value("artist"), category: value("category"), moods: value("moods").split(",").map((s) => s.trim()).filter(Boolean), tags: value("tags"), description: value("description") },
      });
      toast("details saved", "ok");
      await reload();
    } catch (err) {
      errorToast(err);
    }
  }

  async function remove(item) {
    if (!(await confirmDialog({ title: "move to recycle bin", text: `Move "${item.title}" to the recycle bin? You can restore it later; only you can delete it permanently.`, confirm: "move to bin", danger: true }))) return;
    try {
      await api(`/api/media/${item.id}`, { method: "DELETE" });
      const note = toast(`"${item.title}" moved to the recycle bin — click to undo`, "warn", 8000);
      if (note) {
        note.classList.add("cursor-pointer");
        note.addEventListener("click", async () => {
          await api(`/api/media/${item.id}/restore`, { method: "POST" }).catch(errorToast);
          note.remove();
          toast("restored", "ok");
          await reload();
        });
      }
      await reload();
    } catch (err) {
      errorToast(err);
    }
  }

  // --------------------------------------------------------------- upload
  main.querySelector("#media-upload-toggle").addEventListener("click", () => {
    els.upload.hidden = !els.upload.hidden;
    if (!els.upload.hidden) els.upload.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  main.querySelector("#media-upload-cancel").addEventListener("click", () => {
    els.upload.hidden = true;
    els.form.reset();
    state.picked.clear();
    loadFacets().catch(() => null);
  });
  els.form.addEventListener("submit", async (event) => {
    event.preventDefault();
    els.error.textContent = "";
    const form = els.form;
    const file = form.elements.namedItem("file").files[0];
    const extra = form.elements.namedItem("extra_moods").value.split(",").map((s) => s.trim()).filter(Boolean);
    const moods = [...state.picked, ...extra];
    const meta = {
      filename: file ? file.name : "",
      size: file ? file.size : 0,
      kind: form.elements.namedItem("kind").value || null,
      title: form.elements.namedItem("title").value.trim(),
      artist: form.elements.namedItem("artist").value.trim(),
      category: form.elements.namedItem("category").value.trim(),
      moods,
      tags: form.elements.namedItem("tags").value,
      description: form.elements.namedItem("description").value.trim(),
      rights_confirmed: form.elements.namedItem("rights_confirmed").checked,
    };
    if (!file) return void (els.error.textContent = "choose an audio or video file");
    if (!meta.title || !meta.category || !moods.length) return void (els.error.textContent = "title, category and at least one mood are required");
    if (!meta.rights_confirmed) return void (els.error.textContent = "you must confirm you own this content or have the rights to it");
    const submit = main.querySelector("#media-upload-submit");
    submit.disabled = true;
    els.progress.classList.remove("hidden");
    const bar = els.progress.querySelector("span");
    bar.style.width = "0%";
    try {
      const ticket = await api("/api/media/uploads", { method: "POST", body: meta });
      const item = await uploadFile(`/api/media/uploads/${ticket.upload_id}`, file, (fraction) => {
        bar.style.width = `${Math.round(fraction * 100)}%`;
      });
      toast(`"${item.title}" added (scanned clean)`, "ok");
      form.reset();
      state.picked.clear();
      els.upload.hidden = true;
      state.tab = item.kind;
      markTab();
      await Promise.all([loadFacets(), list.reset()]); // the new one is at the top
    } catch (err) {
      els.error.textContent = err.message;
    } finally {
      submit.disabled = false;
      els.progress.classList.add("hidden");
    }
  });

  // ------------------------------------------------------------------ DJ
  els.dj.addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = els.dj.elements.namedItem("text").value.trim();
    const lower = text.toLowerCase();
    let kind = state.tab;
    if (VIDEO_WORDS.some((w) => lower.includes(w))) kind = "video";
    else if (AUDIO_WORDS.some((w) => lower.includes(w))) kind = "audio";
    try {
      const res = await api("/api/media/pick", { method: "POST", body: { text, kind } });
      els.reason.classList.remove("hidden");
      if (!res.item) {
        els.reason.textContent = res.message || "nothing to play yet";
        return;
      }
      els.reason.textContent = `▶ ${res.item.title}${res.item.artist ? " — " + res.item.artist : ""} · ${res.reason}`;
      if (res.item.kind === state.tab) playFrom(res.item, [res.item, ...state.items.filter((i) => i.id !== res.item.id)]);
      else playFrom(res.item, [res.item], null);
    } catch (err) {
      errorToast(err);
    }
  });

  for (const btn of main.querySelectorAll("[data-tab]")) {
    btn.addEventListener("click", () => {
      state.tab = btn.dataset.tab;
      state.mood = "";
      els.category.value = "";
      history.replaceState({}, "", `/media?tab=${state.tab}`);
      markTab();
      Promise.all([loadFacets(), list.reset()]).catch(errorToast);
    });
  }
  els.category.addEventListener("change", () => list.reset());
  els.search.addEventListener("input", debounce(() => list.reset(), 250));
  markTab();
  const playing = () => !!player.current;
  // keys stay native on a focused button, link or slider (Space presses it, arrows move the volume)
  const free = () => {
    const el = document.activeElement;
    return !(el && el !== document.body && el.closest && el.closest("button, a, input, select, textarea, summary, [role='button'], [role='slider']"));
  };
  const offKeys = register("Media", [
    { keys: "space", label: "play / pause (starts the first item if nothing plays)", when: free, action: () => (playing() ? player.toggle() : state.items[0] && playFrom(state.items[0])) },
    { keys: "arrowright", label: "forward 5 s", repeat: true, when: () => playing() && free(), action: () => player.seekBy(5) },
    { keys: "arrowleft", label: "back 5 s", repeat: true, when: () => playing() && free(), action: () => player.seekBy(-5) },
    { keys: "n", label: "next in queue", when: playing, action: () => player.next() },
    { keys: "p", label: "previous / restart", when: playing, action: () => player.prev() },
    { keys: "m", label: "mute / unmute", when: playing, action: () => player.toggleMute() },
    { keys: "f", label: "expand / shrink the video", when: () => playing() && player.current.kind === "video", action: () => player.toggleExpand() },
    { keys: "u", label: "show the upload form", action: () => main.querySelector("#media-upload-toggle").click() },
  ]);
  await Promise.all([loadFacets(), list.reset()]).catch(errorToast);
  return () => {
    offKeys();
    offMenu();
  };
}
