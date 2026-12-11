import { api } from "../core.js";

export function init(main) {
  const form = main.querySelector("#login-form");
  const error = main.querySelector("#login-error");
  if (!form) return;
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    error.textContent = "";
    const data = new FormData(form);
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      const result = await api("/api/auth/login", {
        method: "POST",
        body: { username: String(data.get("username") || ""), password: String(data.get("password") || ""), next: String(data.get("next") || "/") },
      });
      location.assign(result.next || "/");
    } catch (err) {
      error.textContent = err.status === 401 ? "Login incorrect" : err.message;
      form.querySelector("input[name=password]").value = "";
      form.querySelector("input[name=password]").focus();
    } finally {
      button.disabled = false;
    }
  });
}
