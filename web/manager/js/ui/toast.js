// Short messages at the bottom of the page. They stay usable while a dialog is open.
//
// toast(text, {kind, action}) → close()
//   kind: "ok" | "info" | "warn" | "error"      action: {label, run}
//   The same text again takes the place of the message that is still there.

import { h, icon } from "../dom.js";
import { t } from "../i18n.js";

const ICON = { ok: "check", info: "info", warn: "warning", error: "warning" };
const MAX = 3;
let box = null;

export function toast(text, { kind = "ok", action = null } = {}) {
  if (!box?.isConnected) {
    box = h("div", { class: "toasts", role: "status", aria: { live: "polite" } });
    document.body.append(box);
  }
  const el = h("div", { class: `toast toast-${kind}`, role: kind === "error" ? "alert" : null },
    icon(ICON[kind]),
    h("span", { class: "toast-text" }, text),
    action && h("button", { class: "toast-action", type: "button", on: { click: () => { close(); action.run(); } } }, action.label),
    h("button", { class: "toast-close", type: "button", aria: { label: t("close") }, on: { click: () => close() } }, icon("close")));

  // Longer texts stay longer; a pointer or the focus on the message stops the clock.
  const time = Math.min(12000, 3500 + text.length * 60 + (action ? 2500 : 0));
  let timer = 0;
  const start = () => { timer = setTimeout(close, time); };
  const stop = () => clearTimeout(timer);
  function close() {
    stop();
    el.remove();
  }
  el.addEventListener("pointerenter", stop);
  el.addEventListener("pointerleave", start);
  el.addEventListener("focusin", stop);
  el.addEventListener("focusout", start);

  [...box.children].find((old) => old.querySelector(".toast-text").textContent === text)?.remove();
  box.append(el);
  while (box.children.length > MAX) box.firstElementChild.remove();
  start();
  return close;
}
