// Cursor paging for every list (server side: core/paging.py). A response carries `next_cursor`; null = that was all.
// The next page loads when the end of the list scrolls into view; the "load more" button does the same by keyboard.
//
//   const list = pager({
//     after: listEl,                                          // the button row goes right after this element
//     load: (cursor, signal) => api(`/api/things?limit=50${cursorParam(cursor)}`, { signal }),
//     render: (data, first) => { if (first) clear(listEl); listEl.append(...data.things.map(row)); },
//   });
//   list.reset();     first page (a new filter or search; an older answer still on its way is dropped)
//   list.refresh();   after a change: the same number of pages again, without losing the place
import { errorToast, h, onLeave } from "./core.js";

export const cursorParam = (cursor) => (cursor ? `&cursor=${encodeURIComponent(cursor)}` : "");

const aborted = (err) => !!err && err.name === "AbortError";

export function pager({ after, load, render, auto = true, label = "load more" }) {
  let cursor = null;
  let pages = 0;
  let run = 0; // every reset / refresh starts a new run: late answers of an older one are ignored
  let busy = null;
  let control = null;
  let retry = null; // what the button repeats after a failed reset / refresh
  const button = h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button" }, label);
  const row = h("div", { class: "nyx-pager", hidden: true }, button);
  after.after(row);

  const watcher = auto && "IntersectionObserver" in window
    ? new IntersectionObserver((entries) => { if (entries.some((e) => e.isIntersecting)) more(); }, { rootMargin: "240px", scrollMargin: "240px" })
    : null;

  function settle() {
    button.disabled = false;
    button.textContent = label;
    row.hidden = !cursor;
    if (!watcher) return;
    watcher.unobserve(row); // observing again reports the current state: a short page keeps filling the view
    if (cursor) watcher.observe(row);
  }

  function failed(err) {
    if (aborted(err)) return;
    if (watcher) watcher.unobserve(row); // no automatic retries against a failing server: the button retries
    button.disabled = false;
    button.textContent = "could not load - try again";
    row.hidden = false;
    errorToast(err);
  }

  async function restart(count) {
    run += 1;
    retry = null;
    const mine = run;
    if (control) control.abort();
    control = new AbortController();
    const { signal } = control;
    button.disabled = true;
    const work = (async () => {
      const answers = [];
      let next = null;
      do {
        const data = await load(next, signal);
        if (mine !== run) return;
        answers.push(data);
        next = data.next_cursor || null;
      } while (next && answers.length < count);
      cursor = next;
      pages = answers.length;
      answers.forEach((data, i) => render(data, i === 0));
      settle();
    })();
    busy = work;
    try {
      await work;
    } catch (err) {
      if (mine === run) {
        cursor = null;
        retry = () => restart(count);
        failed(err);
      }
    } finally {
      if (busy === work) busy = null;
    }
  }

  function more() {
    if (busy) return busy;
    if (retry) return retry();
    if (!cursor) return Promise.resolve();
    const mine = run;
    button.disabled = true;
    button.textContent = "loading…";
    const work = load(cursor, control.signal).then((data) => {
      if (mine !== run) return;
      cursor = data.next_cursor || null;
      pages += 1;
      render(data, false);
      settle();
    }).catch((err) => { if (mine === run) failed(err); }).finally(() => { if (busy === work) busy = null; });
    busy = work;
    return work;
  }

  function destroy() {
    run += 1;
    if (control) control.abort();
    if (watcher) watcher.disconnect();
    row.remove();
  }

  button.addEventListener("click", () => more());
  onLeave(destroy);
  return { reset: () => restart(1), refresh: () => restart(Math.max(1, pages)), more, destroy, get done() { return !cursor; } };
}

// Every row, page by page - only where the browser truly needs all of them (decrypting the vault, a picker).
export async function allPages(load, pick, { max = 5000 } = {}) {
  const items = [];
  let cursor = null;
  do {
    const data = await load(cursor);
    items.push(...pick(data));
    cursor = data.next_cursor || null;
  } while (cursor && items.length < max);
  return items;
}
