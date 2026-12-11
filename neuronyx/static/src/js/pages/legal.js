import { api, errorToast } from "../core.js";

export function init(main) {
  const form = main.querySelector("#legal-form");
  if (!form) return;
  const button = form.querySelector("#legal-accept");
  const boxes = Array.from(form.querySelectorAll("input[type=checkbox]"));
  const update = () => {
    button.disabled = !boxes.every((box) => box.checked);
  };
  boxes.forEach((box) => box.addEventListener("change", update));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const result = await api("/api/legal/accept", { method: "POST", body: { accept: true } });
      location.assign(result.next || "/");
    } catch (err) {
      errorToast(err);
    }
  });
}
