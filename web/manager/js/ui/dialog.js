// Dialogs inside the page. On phones large ones fill the screen and small ones come up from the bottom.
//
// openDialog({title, body, actions, size, onClose}) → {el, body, close(result), result: Promise}
//   size: "s" | "m" | "l"      actions: [{label, kind, icon, write, value, run}]
//   run() may be async: the dialog closes when it is done; when it throws, the error is shown inside and it stays open.
//   Without run the dialog closes with `value`. Esc, ✕ and a click beside it give undefined.
// confirmDialog({title, text, body, confirm, danger, run}) → Promise<boolean>
// promptDialog({title, label, value, hint, confirm, run(text)}) → Promise<string|undefined>
// chooseDialog({title, text, options:[{label, detail, badge, icon, value}]}) → Promise<value|undefined>
// openPanel(anchor, {title, body, onClose}) → {el, close}    beside a button on a PC, a sheet on phones

import { h, icon } from "../dom.js";
import { t } from "../i18n.js";
import { errorText } from "../api.js";
import { button } from "./button.js";
import { openLayer } from "./layers.js";

let ids = 0;

export function openDialog({ title, body, actions = [], size = "m", onClose, class: extra }) {
  const id = `dialog-${++ids}`;
  const problem = h("p", { class: "dialog-error", role: "alert", hidden: true });
  const content = h("div", { class: "dialog-body" }, body);
  let result;
  let settle;
  const closed = new Promise((resolve) => { settle = resolve; });

  const buttons = actions.map(({ label, kind, icon: name, write, value, run }) => button(label, {
    kind,
    icon: name,
    write,
    async onClick() {
      if (!run) return close(value);
      problem.hidden = true;
      try {
        const answer = await run();
        close(answer === undefined ? value : answer);
      } catch (err) {
        problem.textContent = errorText(err);
        problem.hidden = false;
      }
    },
  }));

  const el = h("div", {
    class: ["dialog", `dialog-${size}`, extra], role: "dialog", tabindex: -1, aria: { modal: "true", labelledby: id },
  },
  h("header", { class: "dialog-head" },
    h("h2", { id }, title),
    button(t("close"), { icon: "close", kind: "quiet", iconOnly: true, onClick: () => close() })),
  content,
  problem,
  buttons.length > 0 && h("footer", { class: "dialog-foot" }, buttons));

  const layer = openLayer(el, {
    onClose() {
      settle(result);
      onClose?.(result);
    },
  });
  function close(value) {
    result = value;
    layer.close();
  }
  return { el, body: content, buttons, close, result: closed };
}

export async function confirmDialog({ title, text, body, confirm = t("ok"), danger = false, write = false, run }) {
  const dialog = openDialog({
    title,
    size: "s",
    body: [text && h("p", {}, text), body],
    actions: [
      { label: t("cancel"), value: false },
      { label: confirm, kind: danger ? "danger" : "primary", write, value: true, run: run && (async () => { await run(); }) },
    ],
  });
  dialog.buttons[danger ? 0 : 1].focus();
  return (await dialog.result) === true;
}

export function promptDialog({ title, label, value = "", hint, confirm = t("ok"), run }) {
  const input = h("input", { class: "input", type: "text", value, "data-autofocus": "", autocomplete: "off", spellcheck: false });
  const dialog = openDialog({
    title,
    size: "s",
    body: h("label", { class: "field" }, h("span", { class: "field-label" }, label), input, hint && h("span", { class: "hint" }, hint)),
    actions: [
      { label: t("cancel") },
      { label: confirm, kind: "primary", run: async () => { await run?.(input.value.trim()); return input.value.trim(); } },
    ],
  });
  input.select();
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing) dialog.buttons[1].click();
  });
  return dialog.result;
}

export function chooseDialog({ title, text, options }) {
  const dialog = openDialog({
    title,
    size: "s",
    body: [
      text && h("p", {}, text),
      h("div", { class: "choices" }, options.map((option) => h("button", {
        class: "choice", type: "button", on: { click: () => dialog.close(option.value) },
      },
      option.icon && icon(option.icon),
      h("span", { class: "choice-text" }, h("strong", {}, option.label), option.detail && h("small", {}, option.detail)),
      option.badge && h("span", { class: "tag tag-accent" }, option.badge)))),
    ],
  });
  dialog.el.querySelector(".choice")?.focus();
  return dialog.result;
}

export function openPanel(anchor, { title, body, onClose }) {
  const el = h("div", { class: "panel", role: "dialog", tabindex: -1, aria: { label: title } },
    h("header", { class: "panel-head" },
      h("h2", {}, title),
      button(t("close"), { icon: "close", kind: "quiet", iconOnly: true, onClick: () => layer.close() })),
    h("div", { class: "panel-body" }, body));
  const layer = openLayer(el, { kind: "panel", onClose });
  placeBelow(el, anchor);
  return { el, close: layer.close };
}

/** Puts an element of a layer next to its button; the style sheet turns it into a sheet on phones. */
export function placeBelow(el, anchor) {
  const gap = 6;
  const edge = 8;
  const from = anchor.getBoundingClientRect();
  const { offsetWidth: width, offsetHeight: height } = el;
  const left = Math.min(from.left + width > innerWidth - edge ? from.right - width : from.left, innerWidth - width - edge);
  const below = innerHeight - from.bottom - gap - edge;
  const above = from.top - gap - edge;
  const up = height > below && above > below;
  el.style.setProperty("--x", `${Math.max(edge, left)}px`);
  el.style.setProperty("--y", `${up ? Math.max(edge, from.top - gap - height) : from.bottom + gap}px`);
  el.style.setProperty("--room", `${up ? above : below}px`);
}
