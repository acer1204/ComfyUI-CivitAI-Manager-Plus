// Menus. The same list serves the ⋯ button and the right click, so nothing is hidden behind a right click.
//
// An item is null (left out), "-" (line) or
//   {label, icon, run, write, danger, disabled, reason, checked, hint}
//   checked: true/false makes it one of a set (sort order, period…); reason: why it is disabled
// openMenu(at, items, label)       at: an element or {x, y}
// moreButton(items, opts)          ⋯ ; items: a function that returns the list, called when the menu opens
// menuButton(label, items, opts)   a button with a text and an arrow; opts as for button()
// contextMenu(el, items)           right click and the menu key; a long touch is left to the selection

import { h, icon } from "../dom.js";
import { t } from "../i18n.js";
import { canWrite, readOnlyReason } from "../config.js";
import { button } from "./button.js";
import { placeBelow } from "./dialog.js";
import { openLayer } from "./layers.js";
import { toast } from "./toast.js";

export function openMenu(at, items, label = t("more")) {
  const anchor = at instanceof Element ? at : null;
  const list = h("div", { class: "menu", role: "menu", tabindex: -1, aria: { label } });
  const layer = openLayer(list, { kind: "menu", onClose: () => anchor?.setAttribute("aria-expanded", "false") });
  list.append(...withoutStrayLines(items).map((item) => item === "-"
    ? h("div", { class: "menu-line", role: "separator" })
    : drawItem(item, layer)));
  list.addEventListener("keydown", (event) => onKey(event, list, layer));
  anchor?.setAttribute("aria-expanded", "true");
  placeBelow(list, anchor || { getBoundingClientRect: () => new DOMRect(at.x, at.y, 0, 0) });
  (list.querySelector('[aria-checked="true"]') || list.querySelector(".menu-item"))?.focus();
}

/** A line stands only between two entries. */
function withoutStrayLines(items) {
  const kept = [];
  let line = false;
  for (const item of items.filter(Boolean)) {
    if (item !== "-") kept.push(...(line ? ["-", item] : [item]));
    line = item === "-" && kept.length > 0;
  }
  return kept;
}

function drawItem(item, layer) {
  const blocked = item.disabled || (item.write && !canWrite());
  const choice = typeof item.checked === "boolean";
  return h("button", {
    type: "button",
    class: ["menu-item", item.danger && "is-danger"],
    role: choice ? "menuitemradio" : "menuitem",
    tabindex: -1,
    aria: { disabled: blocked ? "true" : null, checked: choice ? String(item.checked) : null },
    on: {
      click() {
        if (blocked) {
          const reason = item.disabled ? item.reason : readOnlyReason();
          if (reason) toast(reason, { kind: "info" });
          return;
        }
        // Closed first, so a dialog opened by run() gives the focus back to the button behind the menu.
        layer.close();
        item.run();
      },
    },
  },
  choice ? icon("check") : item.icon && icon(item.icon),
  h("span", { class: "menu-label" }, item.label),
  item.hint && h("span", { class: "menu-hint" }, item.hint));
}

function onKey(event, list, layer) {
  const items = [...list.querySelectorAll(".menu-item")];
  const at = items.indexOf(document.activeElement);
  const targets = {
    ArrowDown: () => items[(at + 1) % items.length],
    ArrowUp: () => items[(at <= 0 ? items.length : at) - 1],
    Home: () => items[0],
    End: () => items[items.length - 1],
  };
  if (event.key === "Tab") {
    event.preventDefault();
    layer.close();
  } else if (targets[event.key]) {
    event.preventDefault();
    targets[event.key]().focus();
  } else if (event.key.length === 1 && event.key !== " " && !event.ctrlKey && !event.metaKey) {
    const letter = event.key.toLowerCase();
    const starts = (item) => item.textContent.toLowerCase().startsWith(letter);
    (items.slice(at + 1).find(starts) || items.find(starts))?.focus();
  }
}

function opener(el, items, label) {
  el.setAttribute("aria-haspopup", "menu");
  el.setAttribute("aria-expanded", "false");
  el.addEventListener("click", () => openMenu(el, items(), label));
  return el;
}

export function moreButton(items, { label = t("more"), ...options } = {}) {
  return opener(button(label, { icon: "more", kind: "quiet", iconOnly: true, ...options }), items, label);
}

export function menuButton(label, items, options = {}) {
  const el = opener(button(label, options), items, label);
  el.append(icon("chevron-down"));
  return el;
}

export function contextMenu(el, items) {
  el.addEventListener("contextmenu", (event) => {
    event.preventDefault();
    if (event.pointerType === "touch") return;
    // The menu key has no pointer position.
    const at = event.clientX || event.clientY ? { x: event.clientX, y: event.clientY } : document.activeElement;
    openMenu(at, items());
  });
}
