// createLogin(onDone) → the login page: one password field, remembered on this device for 90 days.

import { errorText, post } from "../api.js";
import { h } from "../dom.js";
import { t } from "../i18n.js";
import { button, setBusy } from "./button.js";

export function createLogin(onDone) {
  const input = h("input", { class: "input", type: "password", id: "password", autocomplete: "current-password", required: true });
  const problem = h("p", { class: "dialog-error", role: "alert", hidden: true });
  const send = button(t("login.button"), { kind: "primary", icon: "lock", type: "submit" });

  async function submit(event) {
    event.preventDefault();
    if (send.getAttribute("aria-busy") === "true") return;
    setBusy(send, true);
    problem.hidden = true;
    try {
      await post("access/login", { password: input.value });
      await onDone();
    } catch (err) {
      problem.textContent = errorText(err);
      problem.hidden = false;
      input.select();
    } finally {
      setBusy(send, false);
    }
  }

  return h("main", { class: "login" }, h("form", { class: "login-card", on: { submit } },
    brand(),
    h("label", { class: "field" }, h("span", { class: "field-label" }, t("login.password")), input),
    problem, send,
    h("p", { class: "hint" }, t("login.hint"))));
}

export function brand() {
  return h("span", { class: "brand" }, h("span", { class: "brand-mark", aria: { hidden: "true" } }, h("i"), h("i"), h("i"), h("i")),
    h("span", { class: "brand-name" }, "LoRA Manager Plus"));
}
