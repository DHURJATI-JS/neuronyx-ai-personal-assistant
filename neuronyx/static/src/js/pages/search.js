import { api, clear, copyText, download, fmtTime, h, toast } from "../core.js";
import { contextMenu } from "../contextmenu.js";
import { navigate } from "../app.js";
import { cursorParam, pager } from "../pager.js";

function highlight(text, query) {
  const out = h("span");
  const lower = text.toLowerCase();
  const terms = query.toLowerCase().split(" ").filter((t) => t.length > 2);
  let i = 0;
  while (i < text.length) {
    let hit = -1;
    let len = 0;
    for (const term of terms) {
      const at = lower.indexOf(term, i);
      if (at >= 0 && (hit < 0 || at < hit)) {
        hit = at;
        len = term.length;
      }
    }
    if (hit < 0) {
      out.append(text.slice(i));
      break;
    }
    out.append(text.slice(i, hit), h("mark", { class: "bg-arch/30 text-fg" }, text.slice(hit, hit + len)));
    i = hit + len;
  }
  return out;
}

export async function init(main, data) {
  const form = main.querySelector("#search-form");
  const input = main.querySelector("#search-q");
  const results = main.querySelector("#search-results");
  const meta = main.querySelector("#search-meta");
  const notes = main.querySelector("#search-notes");
  const facts = main.querySelector("#search-facts");

  const hits = []; // the results shown so far, best first
  let query = "";
  let started = 0;
  const copied = (text) => copyText(text).then(() => toast("copied", "ok", 1200));
  // a result holds the beginning of a long message: the rest is loaded when it is needed
  async function fullText(hit) {
    if (!hit.truncated) return hit.content;
    const data = await api(`/api/conversations/${hit.conversation_id}/messages?before=${hit.message_id + 1}&limit=1`);
    return data.messages[0].content;
  }
  const offMenus = [
    contextMenu(results, "li[data-hit]", (li) => {
      const hit = hits[Number(li.dataset.hit)];
      if (!hit) return [];
      const link = `/chat/${hit.conversation_id}`;
      return [
        { label: "open the conversation", icon: "chat-message", href: link },
        { label: "open in new tab", icon: "expand", href: link, newTab: true },
        "-",
        { label: "copy message", icon: "copy", action: async () => copied(await fullText(hit)) },
        { label: "copy link to the conversation", icon: "copy", action: () => copied(new URL(link, location.href).href) },
        { label: "ask NYX about this", icon: "sparkling", action: () => navigate(`/chat?prompt=${encodeURIComponent(`Earlier ${hit.role === "user" ? "I said" : "you said"} (in "${hit.conversation_title}"):\n\n> ${hit.content.slice(0, 3000).split("\n").join("\n> ")}\n\n`)}`) },
        { label: "download the conversation (.md)", icon: "download", action: () => download(`/api/conversations/${hit.conversation_id}/export?format=md`) },
      ];
    }, { title: (li) => (hits[Number(li.dataset.hit)] || {}).conversation_title || "result" }),
    contextMenu(facts, "li[data-fact]", (li) => [{ label: "copy", icon: "copy", action: () => copied(li.dataset.fact) }], { title: "memory" }),
  ];

  const list = pager({
    after: results,
    label: "more results",
    load: async (cursor, signal) => {
      started = performance.now();
      try {
        return await api(`/api/search?q=${encodeURIComponent(query)}&limit=30${cursorParam(cursor)}`, { signal });
      } catch (err) {
        if (!signal.aborted) meta.textContent = "";
        throw err;
      }
    },
    render: (res, first) => {
      if (first) {
        clear(results);
        hits.length = 0;
      }
      const known = new Set(hits.map((hit) => hit.message_id));
      for (const hit of res.results.filter((item) => !known.has(item.message_id))) {
        const snippet = hit.content.length > 420 ? hit.content.slice(0, 420) + "…" : hit.content;
        hits.push(hit);
        results.append(h("li", { class: "nyx-card", dataset: { hit: String(hits.length - 1) } },
          h("div", { class: "mb-1 flex flex-wrap items-center gap-2 text-[11px] text-mute" },
            h("span", { class: "nyx-badge" }, hit.mode), h("span", { class: hit.role === "user" ? "text-violet" : "text-arch2" }, hit.role),
            h("a", { href: `/chat/${hit.conversation_id}` }, hit.conversation_title), h("span", {}, fmtTime(hit.created_at)),
            hit.similarity !== null ? h("span", { class: "ml-auto" }, `cos ${hit.similarity.toFixed(3)}`) : null),
          h("p", { class: "whitespace-pre-wrap text-[12.5px]" }, highlight(snippet, query))));
      }
      meta.textContent = `${hits.length}${res.next_cursor ? "+" : ""} hits · engine: ${res.engine} · ${Math.round(performance.now() - started)} ms`;
      if (!first) return; // notes and memories come with the first page
      if (!hits.length) results.append(h("li", { class: "nyx-empty" }, "no matches in your history"));
      clear(notes);
      for (const n of res.notes) notes.append(h("li", {}, h("a", { href: "/tasks#notes" }, n.title), h("div", { class: "text-mute" }, n.body.slice(0, 120))));
      if (!res.notes.length) notes.append(h("li", { class: "text-mute" }, "-"));
      clear(facts);
      for (const f of res.facts) facts.append(h("li", { dataset: { fact: f.text } }, h("span", { class: "nyx-badge" }, f.kind), " ", f.text));
      if (!res.facts.length) facts.append(h("li", { class: "text-mute" }, "-"));
    },
  });

  function run(q) {
    if (!q.trim()) return;
    query = q;
    meta.textContent = "searching…";
    list.reset();
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    history.replaceState({}, "", `/search?q=${encodeURIComponent(input.value)}`);
    run(input.value);
  });
  if (data.query) run(data.query);
  return () => offMenus.forEach((off) => off());
}
