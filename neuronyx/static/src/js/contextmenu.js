// Custom right-click menus.
//   const off = contextMenu(root, "[data-conv-id]", (el, event) => [items]);   // delegated, returns unbind
//   openMenu(items, x, y, { trigger, title });                                  // anywhere, e.g. from a button
//   moreButton(() => [items], { title })                                         // a "⋯" button for touch / VR
// Item: { label, icon, hint: "mod+s", action, href, newTab, danger, disabled, checked } | "-" | { header }.
// Shift + right-click, and right-click inside a text field, keep the browser's own menu. Keyboard: the
// ContextMenu key or Shift+F10 opens the menu of the focused item; arrows / Home / End / letters move;
// Enter runs; Esc or Tab closes. No innerHTML, no regex.
import { errorToast, h, icon } from "./core.js";
import { formatKeys, isTyping } from "./shortcuts.js";

let current = null; // { el, trigger, onClose }
let menuKeyAt = -1e9; // when the ContextMenu key / Shift+F10 was last pressed

// Browsers report keyboard-opened menus inconsistently (some with the element's coordinates and a "mouse"
// pointer type), so remember the key itself.
document.addEventListener("keydown", (event) => {
  if (event.key === "ContextMenu" || (event.key === "F10" && event.shiftKey)) menuKeyAt = performance.now();
}, true);

function items(menu) {
  return Array.from(menu.querySelectorAll(".nyx-menu-item")).filter((el) => el.getAttribute("aria-disabled") !== "true");
}

function focusItem(menu, index) {
  const list = items(menu);
  if (!list.length) return;
  const i = ((index % list.length) + list.length) % list.length;
  list[i].focus({ preventScroll: false });
}

function onOutside(event) {
  if (current && !current.el.contains(event.target)) closeMenu();
}

function onScroll(event) {
  if (current && !current.el.contains(event.target)) closeMenu();
}

function onKey(event) {
  if (!current) return;
  const menu = current.el;
  const list = items(menu);
  const index = list.indexOf(document.activeElement);
  const key = event.key;
  if (key === "Escape") {
    event.preventDefault();
    event.stopImmediatePropagation();
    closeMenu();
  } else if (key === "Tab") {
    closeMenu(false);
  } else if (key === "ArrowDown") {
    event.preventDefault();
    focusItem(menu, index + 1);
  } else if (key === "ArrowUp") {
    event.preventDefault();
    focusItem(menu, index < 0 ? list.length - 1 : index - 1);
  } else if (key === "Home" || key === "PageUp") {
    event.preventDefault();
    focusItem(menu, 0);
  } else if (key === "End" || key === "PageDown") {
    event.preventDefault();
    focusItem(menu, list.length - 1);
  } else if (key.length === 1 && key !== " " && !event.ctrlKey && !event.metaKey && !event.altKey) {
    const letter = key.toLowerCase();
    for (let step = 1; step <= list.length; step += 1) {
      const candidate = list[(Math.max(index, -1) + step) % list.length];
      if (candidate.textContent.trim().toLowerCase().startsWith(letter)) {
        event.preventDefault();
        candidate.focus();
        break;
      }
    }
  }
}

export function closeMenu(restoreFocus = true) {
  if (!current) return;
  const { el, trigger, onClose } = current;
  current = null;
  el.remove();
  document.removeEventListener("mousedown", onOutside, true);
  document.removeEventListener("keydown", onKey, true);
  document.removeEventListener("scroll", onScroll, true);
  window.removeEventListener("blur", onBlur);
  window.removeEventListener("resize", onBlur);
  if (restoreFocus && trigger && trigger.isConnected && typeof trigger.focus === "function") {
    try {
      trigger.focus({ preventScroll: true });
    } catch {
      /* not focusable */
    }
  }
  if (onClose) onClose();
}

function onBlur() {
  closeMenu(false);
}

function follow(href, newTab) {
  if (newTab) {
    window.open(href, "_blank", "noopener");
    return;
  }
  // a real click on a real link lets the PJAX shell handle in-app navigation
  const link = h("a", { href, class: "hidden" });
  document.body.append(link);
  link.click();
  link.remove();
}

async function run(item) {
  if (item.disabled) return;
  closeMenu(!item.href);
  try {
    if (item.href) follow(item.href, item.newTab);
    if (item.action) await item.action();
  } catch (err) {
    errorToast(err);
  }
}

function render(list, title) {
  const menu = h("div", { class: "nyx-menu", role: "menu", tabindex: "-1", "aria-label": title || "options" });
  if (title) menu.append(h("div", { class: "nyx-menu-title" }, title));
  let lastWasSep = true;
  for (const item of list) {
    if (!item) continue;
    if (item === "-" || item.separator) {
      if (!lastWasSep) menu.append(h("div", { class: "nyx-menu-sep", role: "separator" }));
      lastWasSep = true;
      continue;
    }
    if (item.header) {
      menu.append(h("div", { class: "nyx-menu-head" }, item.header));
      lastWasSep = false;
      continue;
    }
    const checkable = item.checked !== undefined;
    const mark = item.icon
      ? icon(item.icon, { size: 16, color: item.danger ? "f85149" : "c9d1d9" })
      : (checkable && item.checked ? "✓" : "");
    if (mark && typeof mark !== "string") mark.loading = "eager"; // a menu is on screen the moment it exists
    const button = h("button", {
      type: "button",
      class: `nyx-menu-item${item.danger ? " is-danger" : ""}`,
      role: checkable ? "menuitemcheckbox" : "menuitem",
      tabindex: "-1",
      "aria-disabled": item.disabled ? "true" : null,
      "aria-checked": checkable ? String(!!item.checked) : null,
      title: item.title || null,
    },
    h("span", { class: "nyx-menu-icon", "aria-hidden": "true" }, mark),
    h("span", { class: "nyx-menu-label" }, item.label),
    item.hint ? h("span", { class: "nyx-menu-hint", "aria-hidden": "true" }, formatKeys(item.hint)) : null);
    if (item.hint) button.setAttribute("aria-keyshortcuts", formatKeys(item.hint).split(" then ").join(" "));
    button.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      run(item);
    });
    button.addEventListener("mousemove", () => {
      if (document.activeElement !== button && item.disabled !== true) button.focus({ preventScroll: true });
    });
    menu.append(button);
    lastWasSep = false;
  }
  while (menu.lastChild && menu.lastChild.classList.contains("nyx-menu-sep")) menu.lastChild.remove();
  return menu;
}

export function openMenu(list, x, y, { trigger = null, title = "", onClose = null, keyboard = false } = {}) {
  closeMenu(false);
  const clean = (list || []).filter(Boolean);
  if (!clean.some((item) => item !== "-" && !item.separator && !item.header)) return null;
  const menu = render(clean, title);
  menu.style.left = "0px";
  menu.style.top = "0px";
  menu.style.visibility = "hidden";
  document.body.append(menu);
  const rect = menu.getBoundingClientRect();
  const margin = 6;
  const left = Math.max(margin, Math.min(x, window.innerWidth - rect.width - margin));
  const fitsBelow = y + rect.height + margin <= window.innerHeight;
  const top = fitsBelow ? y : Math.max(margin, Math.min(y - rect.height, window.innerHeight - rect.height - margin));
  menu.style.left = `${Math.round(left)}px`;
  menu.style.top = `${Math.round(top)}px`;
  menu.style.visibility = "";
  current = { el: menu, trigger, onClose };
  document.addEventListener("mousedown", onOutside, true);
  document.addEventListener("keydown", onKey, true);
  document.addEventListener("scroll", onScroll, true);
  window.addEventListener("blur", onBlur);
  window.addEventListener("resize", onBlur);
  if (keyboard) focusItem(menu, 0);
  else menu.focus({ preventScroll: true });
  return menu;
}

// Delegated binding. build(el, event) returns the items for the element matched by selector (or root).
export function contextMenu(root, selector, build, { title = "" } = {}) {
  if (!root) return () => {};
  const handler = (event) => {
    // keyboard-opened menus (ContextMenu key, Shift+F10) arrive without a mouse button or position
    const fromKeyboard = performance.now() - menuKeyAt < 800 || (event.button !== 2 && !event.pointerType && !(event.clientX || event.clientY));
    if (event.shiftKey && !fromKeyboard) return; // escape hatch: the browser's own menu
    const target = selector ? event.target.closest(selector) : root;
    if (!target || !root.contains(target)) return;
    if (isTyping(event.target) && !event.target.closest("[data-menu-in-input]")) return; // keep copy / paste
    let list = null;
    try {
      list = build(target, event);
    } catch (err) {
      console.error(err);
      return;
    }
    if (!list || !list.length) return;
    event.preventDefault();
    let x = event.clientX;
    let y = event.clientY;
    if (fromKeyboard || (!x && !y)) {
      const rect = target.getBoundingClientRect();
      x = rect.left + Math.min(24, rect.width / 2);
      y = rect.top + Math.min(rect.height, 30);
    }
    const heading = typeof title === "function" ? title(target) : title;
    openMenu(list, x, y, { trigger: target, title: heading, keyboard: fromKeyboard });
  };
  root.addEventListener("contextmenu", handler);
  return () => root.removeEventListener("contextmenu", handler);
}

// A "⋯" button that opens the same menu (touch screens and the Quest browser have no right click).
export function moreButton(build, { title = "", label = "more options", cls = "" } = {}) {
  const button = h("button", { type: "button", class: `nyx-btn nyx-btn-ghost nyx-btn-sm nyx-more ${cls}`.trim(), "aria-label": label, title: label, "aria-haspopup": "menu" }, "⋯");
  button.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    if (current && current.trigger === button) {
      closeMenu();
      return;
    }
    const rect = button.getBoundingClientRect();
    const list = build(button, event);
    openMenu(list, rect.left, rect.bottom + 4, { trigger: button, title: typeof title === "function" ? title(button) : title, keyboard: event.detail === 0 });
  });
  return button;
}

export function menuOpen() {
  return !!current;
}
