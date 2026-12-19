// Office hub: app tiles, create-with-AI (parallel background jobs), recent files.
import { api, clear, errorToast, fmtRelative, h, promptDialog, toast } from "../core.js";
import { APP, KIND_LABEL, go, kindIcon, loadSuggestions, wireGenerate } from "../office-common.js";
import { cursorParam, pager } from "../pager.js";

export async function init(main) {
  const form = main.querySelector("#gen-form");
  const slidesWrap = main.querySelector("#gen-slides-wrap");
  form.addEventListener("change", () => {
    const kind = new FormData(form).get("kind");
    slidesWrap.hidden = kind !== "pptx";
  });
  wireGenerate(main, "docx", main.querySelector("#gen-jobs"));
  loadSuggestions(main.querySelector("#gen-suggestions"), main.querySelector("#gen-request"));

  for (const button of main.querySelectorAll("[data-new]")) {
    button.addEventListener("click", async () => {
      const kind = button.dataset.new;
      const name = await promptDialog({ title: `new ${KIND_LABEL[kind]}`, label: "file name", value: "Untitled" });
      if (!name) return;
      try {
        const result = await api("/api/office/new", { method: "POST", body: { kind, filename: name } });
        toast(`created ${result.file.name}`, "ok");
        go(result.link);
      } catch (err) {
        errorToast(err, "create failed");
      }
    });
  }

  const recent = main.querySelector("#recent");
  await pager({
    after: recent,
    auto: false, // a short box on a start page: it grows only when asked to
    load: (cursor, signal) => api(`/api/office/recent?kind=all&limit=20${cursorParam(cursor)}`, { signal }),
    render: (data, first) => {
      if (first) clear(recent);
      for (const file of data.files) {
        recent.append(h("li", {}, h("a", { href: `/office/${APP[file.kind]}/${file.id}`, class: "flex items-center gap-2 text-fg no-underline hover:text-arch2", title: file.rel_path },
          kindIcon(file.kind, 16), h("span", { class: "min-w-0 flex-1 truncate" }, file.name),
          h("span", { class: "nyx-badge" }, `v${file.versions}`), h("span", { class: "text-[11px] text-mute" }, fmtRelative(file.updated_at)))));
      }
      if (!recent.childElementCount) recent.append(h("li", { class: "text-mute" }, "nothing yet — create a file above or upload one in Files."));
    },
  }).reset();
}
