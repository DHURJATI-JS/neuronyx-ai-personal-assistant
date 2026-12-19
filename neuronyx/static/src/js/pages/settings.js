// /settings - system status, parallel self-test, API keys, models & routing, memory, sessions, about.
import { JobStream, api, clear, confirmDialog, copyText, errorToast, fmtRelative, fmtTime, h, icon, on, toast } from "../core.js";
import { renderMarkdown } from "../md.js";
import { cursorParam, pager } from "../pager.js";
import { currentTheme, onThemeChange, setTheme } from "../theme.js";

const TABS = ["system", "apikeys", "models", "memory", "security", "appearance", "about"];

function dot(cls) {
  return h("span", { class: `nyx-dot ${cls}` });
}

function badge(text, tone = "") {
  return h("span", { class: `nyx-badge ${tone}` }, text);
}

// A table that loads page by page. auto: false keeps what follows the table in reach (a button loads the next page).
function table(main, rowsId, { url, rows, empty, auto = false, seen = null }) {
  const body = main.querySelector(rowsId);
  const list = pager({
    after: body.closest("table").parentElement,
    auto,
    load: (cursor, signal) => api(`${url()}${cursorParam(cursor)}`, { signal }),
    render: (data, first) => {
      if (first) clear(body);
      if (seen) seen(data);
      body.append(...rows(data));
      list.noteEmpty();
    },
  });
  list.noteEmpty = () => {
    if (!body.childElementCount && list.done) body.append(h("tr", {}, h("td", { colspan: String(body.closest("table").tHead.rows[0].cells.length), class: "text-mute" }, empty)));
  };
  return list;
}

function snippets(origin) {
  const base = `${origin}/v1`;
  return [
    ["curl", "bash", [
      `curl ${base}/chat/completions \\`,
      '  -H "Authorization: Bearer $NYX_API_KEY" \\',
      '  -H "Content-Type: application/json" \\',
      `  -d '{"model": "neuronyx-agent", "messages": [{"role": "user", "content": "Hey NYX, plan my evening"}]}'`,
    ].join("\n")],
    ["Python (openai SDK)", "python", [
      "from openai import OpenAI",
      "",
      `client = OpenAI(base_url="${base}", api_key="nyx_your_key_here")`,
      "",
      "reply = client.chat.completions.create(",
      '    model="neuronyx-auto",  # Gemma for chat, Qwen3 Coder for code - picked automatically',
      '    messages=[{"role": "user", "content": "Write a Python function that validates an IBAN"}],',
      ")",
      "print(reply.choices[0].message.content)",
      "",
      "# streaming",
      'for chunk in client.chat.completions.create(model="neuronyx-agent", stream=True,',
      '                                            messages=[{"role": "user", "content": "Tell me a story"}]):',
      '    print(chunk.choices[0].delta.content or "", end="", flush=True)',
    ].join("\n")],
    ["JavaScript (fetch)", "js", [
      `const resp = await fetch("${base}/chat/completions", {`,
      '  method: "POST",',
      '  headers: { Authorization: "Bearer " + NYX_API_KEY, "Content-Type": "application/json" },',
      '  body: JSON.stringify({ model: "neuronyx-agent", messages: [{ role: "user", content: "Hi NYX!" }] }),',
      "});",
      "const data = await resp.json();",
      'console.log(data.choices[0].message.content, "answered by", resp.headers.get("x-neuronyx-provider"));',
    ].join("\n")],
  ];
}

export async function init(main) {
  const loaded = new Set();
  const stops = [];
  let lastStatus = null;

  // ------------------------------------------------------------------ tabs
  function activate(name, push = true) {
    if (!TABS.includes(name)) name = "system";
    for (const tab of main.querySelectorAll("[data-tab]")) tab.setAttribute("aria-selected", tab.dataset.tab === name ? "true" : "false");
    for (const panel of main.querySelectorAll("[data-panel]")) panel.hidden = panel.dataset.panel !== name;
    if (push && location.hash !== `#${name}`) history.replaceState(history.state, "", `#${name}`);
    if (!loaded.has(name)) {
      loaded.add(name);
      LOADERS[name]().catch(errorToast);
    }
  }
  for (const tab of main.querySelectorAll("[data-tab]")) tab.addEventListener("click", () => activate(tab.dataset.tab));

  // ---------------------------------------------------------------- system
  function renderStatus(status) {
    lastStatus = status;
    const body = clear(main.querySelector("#sys-units"));
    for (const p of status.providers) {
      const state = !p.configured ? ["", "not configured"] : p.circuit_open ? ["is-warn", "cooling down"] : p.online ? ["is-ok", "active (running)"] : ["is-bad", "inactive (dead)"];
      body.append(h("tr", {}, h("td", {}, h("span", { class: "flex items-center gap-2" }, dot(state[0]), `${p.name}.service`)),
        h("td", { class: state[0] === "is-ok" ? "text-ok" : state[0] === "is-bad" ? "text-bad" : "text-dim" }, state[1]),
        h("td", { class: "text-dim" }, `${p.label} · ${p.model} · ${p.local ? "local" : "cloud"}`)));
    }
    const names = { embeddings: "EmbeddingGemma", kokoro: "Kokoro TTS", voice_clone: "voice cloning", stt: "speech-to-text", clamav: "ClamAV", postgres: "PostgreSQL + pgvector", redis: "Redis", smtp: "SMTP", imap: "IMAP" };
    for (const [svc, label] of Object.entries(names)) {
      const ok = status.services[svc];
      body.append(h("tr", {}, h("td", {}, h("span", { class: "flex items-center gap-2" }, dot(ok ? "is-ok" : ""), `${svc}.service`)),
        h("td", { class: ok ? "text-ok" : "text-mute" }, ok ? "active (running)" : "inactive / not configured"), h("td", { class: "text-dim" }, label)));
    }
    const summary = clear(main.querySelector("#sys-summary"));
    summary.append(
      h("div", { class: "nyx-card" }, h("div", { class: "nyx-section-title" }, "general chain"), status.routing.general.join(" → ")),
      h("div", { class: "nyx-card" }, h("div", { class: "nyx-section-title" }, "coding chain"), status.routing.code.join(" → ")),
      h("div", { class: "nyx-card" }, h("div", { class: "nyx-section-title" }, "workers"),
        `${status.workers.active}/${status.workers.count} busy · up ${Math.floor(status.uptime_s / 3600)}h ${Math.floor((status.uptime_s % 3600) / 60)}m · v${status.version}`));
    main.querySelector("#sys-updated").textContent = `updated ${new Date().toLocaleTimeString()}`;
    if (loaded.has("models")) renderModels(status, null);
  }

  async function loadSystem(fresh = false) {
    renderStatus(await api(`/api/system/status${fresh ? "?fresh=true" : ""}`));
  }
  main.querySelector("#sys-refresh").addEventListener("click", () => loadSystem(true).catch(errorToast));
  stops.push(on("status", (status) => renderStatus(status)));

  main.querySelector("#selftest-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = new FormData(event.target);
    const count = Math.max(1, Math.min(16, Number(form.get("count")) || 6));
    const seconds = Math.max(0.1, Math.min(10, Number(form.get("seconds")) || 2));
    const rows = clear(main.querySelector("#selftest-rows"));
    const summary = main.querySelector("#selftest-summary");
    summary.textContent = "";
    summary.className = "mt-2 text-[12px]";
    let res;
    try {
      res = await api("/api/jobs/selftest", { method: "POST", body: { count, seconds, fail_times: form.get("fail") ? 1 : 0 } });
    } catch (err) {
      errorToast(err);
      return;
    }
    const started = performance.now();
    let remaining = res.jobs.length;
    let ok = 0;
    res.jobs.forEach((jobId, index) => {
      const fill = h("span", { style: { width: "0%" } });
      const note = h("span", { class: "w-36 shrink-0 text-right text-[11px] text-mute" }, "queued");
      rows.append(h("div", { class: "flex items-center gap-2 text-[12px]" },
        h("span", { class: "w-28 shrink-0 text-dim" }, `#${index + 1} · ${jobId.slice(0, 7)}`), h("div", { class: "nyx-progress flex-1" }, fill), note));
      const stream = new JobStream(jobId, {
        start: (d) => {
          note.textContent = `running · try ${d.attempt}`;
          note.className = "w-36 shrink-0 text-right text-[11px] text-arch2";
        },
        progress: (d) => {
          fill.style.width = `${d.pct}%`;
        },
        retry: (d) => {
          note.textContent = `retry in ${d.in_seconds}s`;
          note.className = "w-36 shrink-0 text-right text-[11px] text-warn";
          fill.style.width = "0%";
        },
        end: (d) => {
          remaining -= 1;
          const success = d && d.status === "succeeded";
          if (success) {
            ok += 1;
            fill.style.width = "100%";
          }
          note.textContent = success ? "✓ done" : `✗ ${d ? d.status : "?"}`;
          note.className = `w-36 shrink-0 text-right text-[11px] ${success ? "text-ok" : "text-bad"}`;
          if (!remaining) {
            const wall = (performance.now() - started) / 1000;
            const sequential = count * seconds;
            summary.textContent = `${ok}/${count} jobs finished in ${wall.toFixed(1)}s wall-clock — sequentially ≈${sequential.toFixed(1)}s ` +
              `(×${(sequential / Math.max(wall, 0.01)).toFixed(1)} speed-up from parallel workers)`;
            summary.className = `mt-2 text-[12px] ${ok === count ? "text-ok" : "text-warn"}`;
          }
        },
      });
      stops.push(() => stream.close());
    });
  });

  // -------------------------------------------------------------- api keys
  function keyRow(k) {
    const revoked = !!k.revoked_at;
    const revoke = revoked ? null : h("button", {
      class: "nyx-btn nyx-btn-danger nyx-btn-sm",
      type: "button",
      onclick: async () => {
        if (!(await confirmDialog({ title: "revoke API key", text: `Revoke "${k.name}" (${k.prefix}…)? Apps using it stop working immediately.`, confirm: "revoke", danger: true }))) return;
        try {
          await api(`/api/apikeys/${k.id}`, { method: "DELETE" });
          toast(`revoked ${k.name}`, "ok");
          keys.refresh();
        } catch (err) {
          errorToast(err);
        }
      },
    }, "revoke");
    return h("tr", { class: revoked ? "text-mute" : "" },
      h("td", {}, k.name), h("td", {}, h("code", {}, `${k.prefix}…`)), h("td", {}, String(k.request_count)),
      h("td", {}, k.last_used_at ? fmtRelative(k.last_used_at) : "never"), h("td", {}, fmtTime(k.created_at)),
      h("td", {}, revoked ? badge("revoked", "nyx-badge-bad") : badge("active", "nyx-badge-ok")), h("td", {}, revoke));
  }
  const keys = table(main, "#key-rows", {
    url: () => "/api/apikeys?limit=50",
    rows: (data) => data.keys.map(keyRow),
    empty: "no keys yet — create one above",
  });

  main.querySelector("#key-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const field = event.target.querySelector("input[name=name]");
    const name = field.value.trim();
    if (!name) return;
    try {
      const created = await api("/api/apikeys", { method: "POST", body: { name } });
      field.value = "";
      const reveal = clear(main.querySelector("#key-reveal"));
      reveal.hidden = false;
      reveal.append(
        h("p", { class: "flex items-center gap-2 font-bold text-warn" }, icon("key", { size: 15, color: "e3b341" }), `API key "${created.record.name}" created`),
        h("code", {}, created.key),
        h("p", { class: "text-[12px] text-warn" }, "Copy it now — this is the only time the full key is shown. Store it in a password manager; NEURONYX keeps only a hash."),
        h("div", { class: "flex gap-2" },
          h("button", { class: "nyx-btn nyx-btn-primary nyx-btn-sm", type: "button", onclick: () => copyText(created.key).then(() => toast("key copied", "ok", 1500)) }, icon("copy", { size: 13, color: "06080c" }), "copy key"),
          h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", onclick: () => { clear(reveal); reveal.hidden = true; } }, "I've stored it — hide")));
      keys.refresh();
    } catch (err) {
      errorToast(err);
    }
  });

  function renderSnippets() {
    main.querySelector("#api-base").textContent = `${location.origin}/v1`;
    const box = clear(main.querySelector("#api-snippets"));
    for (const [title, lang, code] of snippets(location.origin)) {
      const block = h("div", { class: "nyx-md" });
      block.append(renderMarkdown("```" + lang + "\n" + code + "\n```"));
      box.append(h("div", {}, h("div", { class: "nyx-section-title" }, title), block));
    }
  }

  // ---------------------------------------------------------------- models
  function renderModels(status, overview) {
    const body = clear(main.querySelector("#model-rows"));
    const endpoints = overview ? Object.fromEntries(overview.providers.map((p) => [p.name, p.endpoint])) : {};
    for (const p of status.providers) {
      body.append(h("tr", {},
        h("td", {}, h("span", { class: "flex items-center gap-2" }, dot(p.configured ? (p.online ? "is-ok" : p.circuit_open ? "is-warn" : "is-bad") : ""), p.label)),
        h("td", {}, h("code", {}, p.model)), h("td", {}, p.local ? "local" : "cloud"),
        h("td", {}, p.configured ? badge("yes", "nyx-badge-ok") : badge("no")),
        h("td", {}, p.online ? badge("online", "nyx-badge-ok") : badge(p.configured ? "offline" : "-", p.configured ? "nyx-badge-bad" : "")),
        h("td", { class: "tabular-nums" }, `${Math.round(p.context_tokens / 1024)}k`),
        h("td", { class: "max-w-[260px] truncate text-dim", title: endpoints[p.name] || "" }, endpoints[p.name] || "—")));
    }
  }

  async function loadModels() {
    const [status, overview] = await Promise.all([lastStatus ? Promise.resolve(lastStatus) : api("/api/system/status"), api("/api/settings/overview")]);
    renderModels(status, overview);
    const chains = clear(main.querySelector("#routing-chains"));
    chains.append(h("div", { class: "nyx-section-title" }, "chains"),
      h("p", {}, h("span", { class: "text-arch2" }, "general: "), overview.routing.general.join(" → ")),
      h("p", {}, h("span", { class: "text-arch2" }, "coding:  "), overview.routing.code.join(" → ")),
      h("p", { class: "mt-2 text-dim" }, `LLM tie-breaker: ${overview.routing.llm_classifier ? "on" : "off"} · circuit cool-down ${overview.routing.circuit_cooldown_s}s · ` +
        `local slots ${overview.routing.local_slots} · timeout ${overview.routing.timeout_s}s`));
    const extras = clear(main.querySelector("#model-extras"));
    const row = (label, value) => h("div", { class: "flex gap-2" }, h("span", { class: "w-40 shrink-0 text-arch2" }, label), h("span", { class: "min-w-0 break-all text-dim" }, value));
    extras.append(
      h("div", { class: "nyx-section-title" }, "memory, voice & safety"),
      row("embeddings", `${overview.embeddings.model} · ${overview.embeddings.dim} dims · ${overview.embeddings.endpoint}`),
      row("default voice", `Kokoro ${overview.speech.kokoro_default_voice} · ${overview.speech.kokoro_endpoint}`),
      row("voice cloning", `${overview.speech.clone_flavor} · ${overview.speech.clone_endpoint} · sample ${overview.speech.voice_sample_seconds.join("-")}s`),
      row("speech-to-text", `${overview.speech.stt_flavor} · ${overview.speech.stt_endpoint}`),
      row("live task wait", `${overview.speech.live_action_wait_s}s of silence before a spoken task runs`),
      row("antivirus", overview.antivirus.enabled ? `ClamAV ${overview.antivirus.host}:${overview.antivirus.port} + heuristics` : "heuristics only"),
      row("mail", `SMTP ${overview.mail.smtp ? "configured" : "not set"} · IMAP ${overview.mail.imap ? "configured" : "not set"}`),
      row("workers", `${overview.jobs.workers} parallel · ${overview.jobs.max_attempts} attempts · heartbeat ${overview.jobs.heartbeat_s}s`),
      row("upload limits", `files ${overview.limits.max_upload_mb} MB · media ${overview.limits.max_media_upload_mb} MB · images ${overview.limits.max_image_mb} MB`));
  }

  // ---------------------------------------------------------------- memory
  let memStats = null;
  function showMemStats() {
    clear(main.querySelector("#mem-stats")).append(badge(`${memStats.messages} messages`, "nyx-badge-arch"), badge(`${memStats.embedded} embedded`, "nyx-badge-ok"),
      badge(`${memStats.facts} active facts`, "nyx-badge-warn"));
  }
  const showsDismissed = () => main.querySelector("#mem-dismissed").checked;

  function factRow(fact) {
    const dismiss = fact.dismissed ? badge("dismissed") : h("button", {
      class: "nyx-btn nyx-btn-ghost nyx-btn-sm",
      type: "button",
      onclick: async () => {
        try {
          await api(`/api/memory/facts/${fact.id}/dismiss`, { method: "POST" });
          toast("NYX won't bring that up again", "ok");
          if (showsDismissed()) tr.replaceWith(factRow({ ...fact, dismissed: true }));
          else tr.remove();
          facts.noteEmpty();
          memStats.facts -= 1;
          showMemStats();
        } catch (err) {
          errorToast(err);
        }
      },
    }, "dismiss");
    const tr = h("tr", { class: fact.dismissed ? "text-mute" : "" },
      h("td", {}, badge(fact.kind)), h("td", { class: "text-arch2" }, fact.topic), h("td", { class: "max-w-[420px]" }, fact.text),
      h("td", { class: "text-dim" }, fmtRelative(fact.created_at)), h("td", { class: "text-dim" }, fact.expires_at ? fmtRelative(fact.expires_at) : "never"), h("td", {}, dismiss));
    return tr;
  }
  const facts = table(main, "#mem-rows", {
    url: () => `/api/memory/facts?limit=50${showsDismissed() ? "&include_dismissed=true" : ""}`,
    rows: (data) => data.facts.map(factRow),
    empty: "nothing remembered yet — chat with NYX and life events show up here",
    auto: true,
    seen: (data) => {
      if (!data.stats) return; // only the first page has them
      memStats = data.stats;
      showMemStats();
    },
  });
  main.querySelector("#mem-dismissed").addEventListener("change", () => facts.reset());

  // -------------------------------------------------------------- security
  function sessionRow(s) {
    const action = h("button", {
      class: "nyx-btn nyx-btn-ghost nyx-btn-sm",
      type: "button",
      onclick: async () => {
        if (!(await confirmDialog({ title: "sign out session", text: s.current ? "This is the browser you are using now — you will be signed out." : `Sign out the session from ${s.ip}?`, confirm: "sign out", danger: true }))) return;
        try {
          const res = await api(`/api/settings/sessions/${s.id}`, { method: "DELETE" });
          if (res.signed_out_current) location.assign("/login");
          else sessions.refresh();
        } catch (err) {
          errorToast(err);
        }
      },
    }, "sign out");
    return h("tr", {}, h("td", {}, h("code", {}, s.id), s.current ? h("span", { class: "nyx-badge nyx-badge-ok ml-2" }, "this browser") : null),
      h("td", {}, s.ip), h("td", { class: "text-dim" }, fmtTime(s.created_at)), h("td", { class: "text-dim" }, fmtRelative(s.last_seen)), h("td", {}, action));
  }
  const sessions = table(main, "#session-rows", {
    url: () => "/api/settings/sessions?limit=50",
    rows: (data) => data.sessions.map(sessionRow),
    empty: "no sessions",
  });
  main.querySelector("#logout-all").addEventListener("click", async () => {
    if (!(await confirmDialog({ title: "sign out everywhere", text: "Every browser and device (including this one) will be signed out.", confirm: "sign out everywhere", danger: true, typed: "SIGN OUT" }))) return;
    try {
      await api("/api/auth/logout-all", { method: "POST" });
    } finally {
      location.assign("/login");
    }
  });

  // ------------------------------------------------------------ appearance
  function showTheme(theme) {
    for (const input of main.querySelectorAll('#theme-options input[name="theme"]')) input.checked = input.value === theme;
  }
  for (const input of main.querySelectorAll('#theme-options input[name="theme"]')) {
    input.addEventListener("change", () => {
      if (input.checked) setTheme(input.value);
    });
  }
  stops.push(onThemeChange(({ theme }) => showTheme(theme)));

  const LOADERS = {
    system: () => loadSystem(),
    apikeys: async () => {
      renderSnippets();
      await keys.reset();
    },
    models: () => loadModels(),
    memory: () => facts.reset(),
    security: () => sessions.reset(),
    appearance: async () => showTheme(currentTheme()), // theme.js keeps it in sync with the server
    about: async () => {},
  };

  activate((location.hash || "#system").slice(1), false);
  return () => stops.forEach((stop) => stop());
}
