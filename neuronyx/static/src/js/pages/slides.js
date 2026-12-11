// PowerPoint app: 16:9 slide previews in the deck's own design, per-slide editing, AI edits (all-or-nothing op
// batches + versions), the design dialog (themes / colours / FLUX or attached background), a fullscreen
// presenter, right-click menus and keyboard shortcuts.
import { api, clear, confirmDialog, errorToast, h, onLeave, promptDialog, toast } from "../core.js";
import { closeMenu, contextMenu, openMenu } from "../contextmenu.js";
import { register, withHint } from "../shortcuts.js";
import {
  applyAppearance, enableAi, fileListMenu, loadFileList, loadSuggestions, openDesign, renderVersions, setHeader, wireAiForm, wireGenerate, wireNew,
} from "../office-common.js";

function slideCard(slide, total) {
  const isTitle = slide.kind === "title";
  const card = h("div", { class: `nyx-slide ${isTitle ? "is-title" : ""}`, role: "img", "aria-label": `slide ${slide.number}: ${slide.title}` });
  if (isTitle) card.append(h("div", { class: "nyx-slide-kicker" }, "NEURONYX // DECK"));
  else card.append(h("div", { class: "nyx-slide-mark" }));
  card.append(h("div", { class: "nyx-slide-title" }, slide.title || "(untitled)"));
  const list = h("ul", { class: "nyx-slide-body" });
  for (const bullet of slide.bullets || []) {
    const sub = bullet.startsWith("  ");
    list.append(h("li", { class: sub ? "is-sub" : "" }, bullet.trim()));
  }
  card.append(list);
  if (!isTitle) card.append(h("div", { class: "nyx-slide-num" }, `${String(slide.number).padStart(2, "0")} / ${String(total).padStart(2, "0")}`));
  return card;
}

// ------------------------------------------------------------- presenter
function presentDeck(slides, startIndex, look) {
  let index = Math.max(0, Math.min(startIndex, slides.length - 1));
  let typed = "";
  let idleTimer = null;
  let startX = null;
  const frame = h("div", { class: "nyx-present-frame" });
  const counter = h("div", { class: "nyx-present-counter", "aria-live": "polite" });
  const bar = h("div", { class: "nyx-present-bar" }, h("span"));
  const notes = h("div", { class: "nyx-present-notes", hidden: true });
  const blank = h("div", { class: "nyx-present-blank", hidden: true });
  const hint = h("div", { class: "nyx-present-hint" }, "← → / space to move · B black · W white · S notes · G go to · Esc end");
  const stage = h("div", { class: "nyx-present", tabindex: "-1", role: "dialog", "aria-label": "presenting" }, frame, notes, counter, bar, blank, hint);
  applyAppearance(stage, look, "pptx");

  function show(next) {
    index = Math.max(0, Math.min(next, slides.length - 1));
    frame.replaceChildren(slideCard(slides[index], slides.length));
    counter.textContent = `${index + 1} / ${slides.length}`;
    bar.firstChild.style.width = `${((index + 1) / slides.length) * 100}%`;
    notes.textContent = slides[index].notes || "(no speaker notes)";
  }
  function screen(color) {
    if (!blank.hidden && blank.dataset.color === color) {
      blank.hidden = true;
      return;
    }
    blank.dataset.color = color;
    blank.style.background = color;
    blank.hidden = false;
  }
  function end() {
    document.removeEventListener("keydown", onKey, true);
    document.removeEventListener("fullscreenchange", onFullscreen);
    clearTimeout(idleTimer);
    closeMenu(false);
    stage.remove();
    if (document.fullscreenElement === stage) document.exitFullscreen().catch(() => null);
  }
  function goTo() {
    const number = Number(typed);
    typed = "";
    if (number >= 1 && number <= slides.length) show(number - 1);
  }
  function onKey(event) {
    // the presenter owns the keyboard: nothing reaches the page shortcuts behind it
    const key = event.key;
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    event.stopImmediatePropagation();
    if (["ArrowRight", "ArrowDown", "PageDown", " ", "Enter", "n", "N"].includes(key)) {
      if (key === "Enter" && typed) goTo();
      else if (!blank.hidden) blank.hidden = true;
      else show(index + 1);
    } else if (["ArrowLeft", "ArrowUp", "PageUp", "Backspace", "p", "P"].includes(key)) show(index - 1);
    else if (key === "Home") show(0);
    else if (key === "End") show(slides.length - 1);
    else if (key === "b" || key === "B" || key === ".") screen("#000");
    else if (key === "w" || key === "W" || key === ",") screen("#fff");
    else if (key === "s" || key === "S") notes.hidden = !notes.hidden;
    else if (key === "g" || key === "G") {
      promptDialog({ title: "go to slide", label: `slide number (1-${slides.length})`, value: String(index + 1) }).then((value) => {
        const number = Number(value);
        if (number >= 1 && number <= slides.length) show(number - 1);
        stage.focus();
      });
    } else if (key === "Escape") end();
    else if (key.length === 1 && key >= "0" && key <= "9") typed += key;
    else return;
    event.preventDefault();
  }
  function onFullscreen() {
    if (!document.fullscreenElement && stage.isConnected) end();
  }
  stage.addEventListener("click", (event) => {
    if (event.target.closest(".nyx-menu")) return;
    if (!blank.hidden) blank.hidden = true;
    else show(index + 1);
  });
  stage.addEventListener("contextmenu", (event) => {
    event.preventDefault();
    openMenu([
      { label: "next", hint: "arrowright", action: () => show(index + 1) },
      { label: "previous", hint: "arrowleft", action: () => show(index - 1) },
      { label: "go to slide…", hint: "g", action: () => onKey(new KeyboardEvent("keydown", { key: "g" })) },
      "-",
      { label: "black screen", hint: "b", action: () => screen("#000") },
      { label: "white screen", hint: "w", action: () => screen("#fff") },
      { label: notes.hidden ? "show speaker notes" : "hide speaker notes", hint: "s", action: () => {
        notes.hidden = !notes.hidden;
      } },
      "-",
      { label: "end show", hint: "escape", danger: true, action: end },
    ], event.clientX, event.clientY, { title: `slide ${index + 1} of ${slides.length}` });
  });
  stage.addEventListener("pointerdown", (event) => {
    startX = event.clientX;
  });
  stage.addEventListener("pointerup", (event) => {
    if (startX === null) return;
    const dx = event.clientX - startX;
    startX = null;
    if (Math.abs(dx) > 60) {
      event.preventDefault();
      show(index + (dx < 0 ? 1 : -1));
    }
  });
  stage.addEventListener("mousemove", () => {
    stage.classList.remove("is-idle");
    clearTimeout(idleTimer);
    idleTimer = setTimeout(() => stage.classList.add("is-idle"), 2500);
  });
  document.addEventListener("keydown", onKey, true);
  document.addEventListener("fullscreenchange", onFullscreen);
  document.body.append(stage);
  show(index);
  stage.focus();
  stage.requestFullscreen({ navigationUI: "hide" }).catch(() => null); // the overlay still covers the window
  return end;
}

export async function init(main, data) {
  const els = {
    list: main.querySelector("#file-list"),
    thumbs: main.querySelector("#thumbs"),
    view: main.querySelector("#slide-view"),
    notes: main.querySelector("#slide-notes"),
    empty: main.querySelector("#slide-empty"),
    form: main.querySelector("#slide-form"),
    edit: main.querySelector("#slide-edit"),
    add: main.querySelector("#slide-add"),
    del: main.querySelector("#slide-delete"),
    present: main.querySelector("#slide-present"),
    design: main.querySelector("#slide-design"),
    versions: main.querySelector("#versions"),
  };
  const state = { file: null, outline: null, look: null, index: 0, busy: false };
  let endShow = null;
  onLeave(() => endShow && endShow());

  const has = () => !!(state.file && state.outline);
  const current = () => state.outline.slides[state.index];

  function select(index, { focusThumb = false } = {}) {
    const slides = state.outline.slides;
    state.index = Math.max(0, Math.min(index, slides.length - 1));
    const slide = slides[state.index];
    clear(els.view).append(slideCard(slide, slides.length));
    els.view.hidden = false;
    els.notes.hidden = false;
    clear(els.notes).append(h("div", { class: "nyx-section-title" }, `speaker notes · slide ${slide.number}`), h("p", { class: "whitespace-pre-wrap" }, slide.notes || "—"));
    for (const [i, thumb] of Array.from(els.thumbs.children).entries()) {
      thumb.classList.toggle("is-active", i === state.index);
      thumb.setAttribute("aria-selected", String(i === state.index));
    }
    const active = els.thumbs.children[state.index];
    if (active) {
      active.scrollIntoView({ block: "nearest" });
      if (focusThumb || els.thumbs.contains(document.activeElement)) active.focus({ preventScroll: true });
    }
    els.form.hidden = true;
  }

  function renderThumbs() {
    clear(els.thumbs);
    const slides = state.outline.slides;
    slides.forEach((slide, index) => {
      const thumb = h("li", { class: "nyx-thumb", tabindex: "0", role: "option", title: slide.title, dataset: { index: String(index) } },
        slideCard(slide, slides.length), h("div", { class: "mt-0.5 truncate text-[10.5px] text-mute" }, `${slide.number}. ${slide.title}`));
      thumb.addEventListener("click", () => select(index));
      thumb.addEventListener("dblclick", () => {
        select(index);
        startEdit();
      });
      thumb.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          select(index);
          startEdit();
        }
      });
      els.thumbs.append(thumb);
    });
  }

  async function open(id, keepIndex = false) {
    try {
      const result = await api(`/api/office/files/${id}`);
      state.file = result.file;
      state.outline = result.preview;
      state.look = result.preview.appearance;
      setHeader(main, result.file);
      applyAppearance(main, state.look, "pptx");
      els.empty.hidden = true;
      for (const button of [els.edit, els.add, els.del, els.present, els.design]) button.disabled = false;
      enableAi(main, result.file);
      renderThumbs();
      select(keepIndex ? state.index : 0);
      renderVersions(els.versions, result.file, result.versions, () => open(id, true));
    } catch (err) {
      errorToast(err, "cannot open presentation");
    }
  }

  async function applyOps(ops, note) {
    if (state.busy) return false;
    state.busy = true;
    try {
      const result = await api(`/api/office/files/${state.file.id}/ops`, { method: "POST", body: { ops, note, expect_version: state.file.versions } });
      toast(`saved as v${result.version}`, "ok");
      return true;
    } catch (err) {
      const problems = err.data && err.data.detail && err.data.detail.problems;
      errorToast(problems ? new Error(problems.slice(0, 3).join("; ")) : err, "nothing was saved");
      return false;
    } finally {
      state.busy = false;
    }
  }

  function startEdit() {
    if (!has()) return;
    const slide = current();
    els.form.elements.title.value = slide.title;
    els.form.elements.bullets.value = (slide.bullets || []).join("\n");
    els.form.elements.notes.value = slide.notes || "";
    els.form.hidden = false;
    els.form.elements.title.focus();
  }

  async function addAfter(slide, spec = { title: "New slide", bullets: ["First point"], notes: "" }, note = `added a slide after ${slide.number}`) {
    if (await applyOps([{ op: "add_slide", after: slide.number, ...spec }], note)) {
      state.index = slide.number; // the new slide sits right after it
      await open(state.file.id, true);
      return true;
    }
    return false;
  }

  async function addSlide() {
    if (!has()) return;
    if (await addAfter(current())) startEdit();
  }

  async function duplicate(slide = current()) {
    if (!has()) return;
    await addAfter(slide, { title: slide.title || "Untitled", bullets: (slide.bullets || []).slice(0, 12), notes: slide.notes || "" }, `duplicated slide ${slide.number}`);
  }

  async function move(slide, direction) {
    const total = state.outline.slides.length;
    if (direction < 0 && slide.number <= 1) return;
    if (direction > 0 && slide.number >= total) return;
    const after = direction < 0 ? slide.number - 2 : slide.number + 1;
    if (await applyOps([{ op: "move_slide", slide: slide.number, after }], `moved slide ${slide.number} ${direction < 0 ? "up" : "down"}`)) {
      state.index = slide.number - 1 + direction;
      await open(state.file.id, true);
    }
  }

  async function removeSlide(slide = current()) {
    if (!has()) return;
    if (!(await confirmDialog({ title: "delete slide", text: `Delete slide ${slide.number} “${slide.title}”? (Restorable from the versions panel.)`, confirm: "delete", danger: true }))) return;
    if (await applyOps([{ op: "delete_slide", slide: slide.number }], `deleted slide ${slide.number}`)) await open(state.file.id, true);
  }

  function present(from = state.index) {
    if (!has()) return;
    if (endShow) endShow();
    endShow = presentDeck(state.outline.slides, from, state.look);
  }

  function design() {
    if (!has()) return;
    openDesign({ kind: "pptx", file: state.file, look: state.look, onSaved: () => open(state.file.id, true) });
  }

  els.edit.addEventListener("click", startEdit);
  main.querySelector("#slide-form-cancel").addEventListener("click", () => {
    els.form.hidden = true;
  });
  els.form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const slide = current();
    const bullets = els.form.elements.bullets.value.split("\n").filter((line) => line.trim()).slice(0, 12);
    const ok = await applyOps([
      { op: "set_title", slide: slide.number, text: els.form.elements.title.value.trim() || slide.title },
      { op: "set_bullets", slide: slide.number, bullets },
      { op: "set_notes", slide: slide.number, text: els.form.elements.notes.value },
    ], `edited slide ${slide.number}`);
    if (ok) await open(state.file.id, true);
  });
  els.add.addEventListener("click", addSlide);
  els.del.addEventListener("click", () => removeSlide());
  els.present.addEventListener("click", () => present());
  els.design.addEventListener("click", design);

  // right-click: thumbnails and the big slide
  const slideMenu = (index) => {
    const slide = state.outline.slides[index];
    const total = state.outline.slides.length;
    return [
      { label: "present from this slide", icon: "presentation", hint: "p", action: () => present(index) },
      { label: "edit slide", icon: "edit", hint: "e", action: () => {
        select(index);
        startEdit();
      } },
      { label: "duplicate", icon: "duplicate", hint: "shift+d", action: () => duplicate(slide) },
      { label: "add a slide after", icon: "plus-math", hint: "n", action: () => {
        select(index);
        addSlide();
      } },
      "-",
      { label: "move up", icon: "move-up", hint: "alt+arrowup", disabled: slide.number <= 1, action: () => move(slide, -1) },
      { label: "move down", icon: "move-down", hint: "alt+arrowdown", disabled: slide.number >= total, action: () => move(slide, 1) },
      "-",
      { label: "design…", icon: "color-palette", hint: "d", action: design },
      { label: "download .pptx", icon: "download", href: `/api/office/files/${state.file.id}/download` },
      "-",
      { label: "delete slide", icon: "trash", hint: "delete", danger: true, disabled: total <= 1, action: () => removeSlide(slide) },
    ];
  };
  onLeave(contextMenu(els.thumbs, "li.nyx-thumb", (li) => (has() ? slideMenu(Number(li.dataset.index)) : null),
    { title: (li) => `slide ${Number(li.dataset.index) + 1}` }));
  onLeave(contextMenu(els.view, null, () => (has() ? slideMenu(state.index) : null), { title: () => `slide ${state.index + 1}` }));

  const formOpen = () => !els.form.hidden;
  const idle = () => has() && !formOpen();
  onLeave(register("PowerPoint", [
    { keys: ["p", "shift+f5"], label: "present from the current slide", when: has, action: () => present() },
    { keys: "e", label: "edit the current slide", when: idle, action: startEdit },
    { keys: "n", label: "add a slide after the current one", when: idle, action: addSlide },
    { keys: "shift+d", label: "duplicate the current slide", when: idle, action: () => duplicate() },
    { keys: "delete", label: "delete the current slide", when: idle, action: () => removeSlide() },
    { keys: "alt+arrowup", label: "move the slide up", when: idle, action: () => move(current(), -1) },
    { keys: "alt+arrowdown", label: "move the slide down", when: idle, action: () => move(current(), 1) },
    { keys: ["arrowdown", "pagedown", "j"], label: "next slide", when: idle, repeat: true, action: () => select(state.index + 1) },
    { keys: ["arrowup", "pageup", "k"], label: "previous slide", when: idle, repeat: true, action: () => select(state.index - 1) },
    { keys: "home", label: "first slide", when: idle, action: () => select(0) },
    { keys: "end", label: "last slide", when: idle, action: () => select(state.outline.slides.length - 1) },
    { keys: "d", label: "design: theme, colours, background picture", when: has, action: design },
    { keys: "mod+s", label: "save the slide being edited", allowInInput: true, when: formOpen, action: () => els.form.requestSubmit() },
    { keys: "escape", label: "close the slide editor", allowInInput: true, when: formOpen, action: () => {
      els.form.hidden = true;
    } },
    { keys: ["arrowright", "space"], label: "while presenting: next slide", when: () => false, action: () => null },
    { keys: ["arrowleft", "backspace"], label: "while presenting: previous slide", when: () => false, action: () => null },
    { keys: ["b", "w"], label: "while presenting: black / white screen", when: () => false, action: () => null },
    { keys: "s", label: "while presenting: speaker notes", when: () => false, action: () => null },
    { keys: "g", label: "while presenting: go to slide (or type the number + Enter)", when: () => false, action: () => null },
    { keys: "escape", label: "while presenting: end the show", when: () => false, action: () => null },
  ]));
  els.present.title = withHint("present fullscreen", "p");
  els.design.title = withHint("design", "d");
  els.edit.title = withHint("edit slide", "e");
  els.add.title = withHint("add slide", "n");
  els.del.title = withHint("delete slide", "delete");

  wireNew(main.querySelector("#file-new"), "pptx");
  wireAiForm(main, () => state.file, () => open(state.file.id, true));
  wireGenerate(main, "pptx", main.querySelector("#gen-status"));
  loadSuggestions(main.querySelector("#ai-suggestions"), main.querySelector("#ai-instruction"));
  const reloadList = () => loadFileList(els.list, "pptx", data.file_id);
  await reloadList();
  fileListMenu(els.list, "pptx", { currentId: data.file_id, reload: reloadList });
  if (data.file_id) await open(data.file_id);
  else enableAi(main, null);
}
