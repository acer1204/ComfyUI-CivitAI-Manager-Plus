// button(label, {icon, kind, onClick, write, title, iconOnly, ...props}) → element
//   kind: "plain" (default) | "primary" | "danger" | "quiet"
//   write:true  the button changes something: see config.guard()
//   When onClick returns a promise the button is busy until it settles, so a second click does nothing.
// runOnce(btn, action)    the same for a button that is made elsewhere
// setBusy(btn, busy)

import { h, icon as drawIcon } from "../dom.js";
import { guard } from "../config.js";

export function button(label, { icon, kind = "plain", onClick, write = false, title, iconOnly = false, class: extra, aria, ...props } = {}) {
  const el = h("button", {
    type: "button",
    class: ["btn", `btn-${kind}`, iconOnly && "btn-icon", extra],
    title: title || (iconOnly ? label : null),
    aria: { ...(iconOnly && { label }), ...aria },
    ...props,
  }, icon && drawIcon(icon), !iconOnly && h("span", { class: "btn-label" }, label));
  if (write) guard(el);
  if (onClick) el.addEventListener("click", (event) => runOnce(el, () => onClick(event)));
  return el;
}

export async function runOnce(el, action) {
  if (el.getAttribute("aria-busy") === "true") return;
  const result = action();
  if (!(result instanceof Promise)) return;
  setBusy(el, true);
  try {
    await result;
  } finally {
    setBusy(el, false);
  }
}

export function setBusy(el, busy) {
  if (busy) el.setAttribute("aria-busy", "true");
  else el.removeAttribute("aria-busy");
}
