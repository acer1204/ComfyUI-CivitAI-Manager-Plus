// Everything that lies above the page: dialogs, menus, sheets, the full-screen picture.
//
// openLayer(content, {kind, onClose, closable}) → {el, close}
//   kind is a CSS name ("dialog", "menu", "panel", "viewer"). While a layer is open, everything below it is inert.
//   The focus goes to [data-autofocus] in the content, else to the content, and back when it closes.
//   A click beside the content, Esc and "Back" close it; onClose runs once.
//   closable:false keeps it open until close() is called.
// anyLayer()            true while a layer is open
// onEscape(fn) → off()  the newest handler goes first; it returns true when it used the key. For steps
//                       that are no layers, such as an active selection.

import { h } from "../dom.js";
import { followLayers, layersChanged } from "./steps.js";

const DOUBLE_CLICK = 500;
const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), ' +
  'textarea:not([disabled]), summary, video[controls], [tabindex]';

// {el, closable, close}, the top one last
const layers = [];
const escapes = [];
// When a layer was opened or closed last.
let changed = -Infinity;

export const anyLayer = () => layers.length > 0;

export function onEscape(fn) {
  escapes.push(fn);
  return () => {
    const at = escapes.indexOf(fn);
    if (at >= 0) escapes.splice(at, 1);
  };
}

export function openLayer(content, { kind = "dialog", onClose, closable = true } = {}) {
  const opener = document.activeElement;
  const cancel = () => closable && close();
  const el = h("div", { class: `layer layer-${kind}` },
    h("div", { class: "backdrop", on: { click: cancel, contextmenu: (event) => { event.preventDefault(); cancel(); } } }),
    content);
  const offEscape = onEscape(() => {
    cancel();
    return true;
  });

  let open = true;
  function close() {
    if (!open) return;
    open = false;
    offEscape();
    layers.splice(layers.indexOf(layer), 1);
    el.remove();
    syncInert();
    changed = performance.now();
    // Later: what closes a layer often opens the next one, or another place, and needs the same step of the history.
    setTimeout(layersChanged);
    if (opener?.isConnected) opener.focus({ preventScroll: true });
    onClose?.();
  }

  el.addEventListener("keydown", trapFocus);
  const layer = { el, closable, close };
  layers.push(layer);
  document.body.append(el);
  syncInert();
  changed = performance.now();
  layersChanged();
  (content.querySelector("[data-autofocus]") || content).focus({ preventScroll: true });
  return { el, close };
}

function syncInert() {
  const top = layers[layers.length - 1]?.el;
  for (const el of document.body.children) {
    if (el.classList.contains("app") || el.classList.contains("layer")) el.inert = Boolean(top) && el !== top;
  }
}

function trapFocus(event) {
  if (event.key !== "Tab") return;
  const items = [...event.currentTarget.querySelectorAll(FOCUSABLE)].filter((el) => el.tabIndex >= 0 && el.checkVisibility());
  const first = items[0];
  const last = items[items.length - 1];
  const active = document.activeElement;
  const outside = !items.includes(active);
  if (!first) event.preventDefault();
  else if (event.shiftKey ? active === first || outside : active === last) {
    event.preventDefault();
    (event.shiftKey ? last : first).focus();
  }
}

const closable = () => layers.filter((layer) => layer.closable);
followLayers({ count: () => closable().length, close: () => closable().pop().close() });

// The second click of a double click is not meant for what the first one has opened or uncovered.
document.addEventListener("click", (event) => {
  if (event.detail < 2 || performance.now() - changed > DOUBLE_CLICK) return;
  event.preventDefault();
  event.stopPropagation();
}, true);

document.addEventListener("keydown", (event) => {
  // During text composition Esc belongs to the input method.
  if (event.key !== "Escape" || event.isComposing || event.defaultPrevented) return;
  if ([...escapes].reverse().some((fn) => fn())) event.preventDefault();
});
