// The list on the node. It shows and edits the text of the hidden "loras" widget, which is what gets saved.

import { app } from "../../scripts/app.js";
import { coverOf, findCards } from "./backend.js";
import { el, icon, placeBeside } from "./dom.js";
import { loraWidget, withUndo } from "./edit.js";
import { isLinked } from "./graph.js";
import { t } from "./i18n.js";
import { cardPath, findEntry, format, formatNumber, parse } from "./lora_syntax.js";
import { openPicker } from "./picker.js";

const WIDGET_TYPE = "LMP_LORA_LIST";
const HEAD_HEIGHT = 34;
const ROW_HEIGHT = 30;
const VISIBLE_ROWS = 8; // more rows scroll, unless the node is made taller
const MARGIN = 10; // space around the element on the node
const LIMIT = 100; // what ComfyUI's own LoRA loader accepts

const removed = new Map(); // element of a removed node -> node id

export function addLoraList(node) {
  const text = loraWidget(node);
  let widget = null;
  const view = createView({
    getText: () => text.value,
    setText: (value) => { text.value = value; },
    isLinked: () => isLinked(node, text),
    onRender: () => { if (widget) fitHeight(node); },
  });

  widget = node.addDOMWidget("lora_list", WIDGET_TYPE, view.element, {
    serialize: false,
    hideInPanel: true,
    margin: MARGIN,
    getMinHeight: () => view.minHeight() + 2 * MARGIN,
    // The hidden text box has no place of its own: its input dot belongs to the list.
    onDraw: () => { text.y = widget.y; },
  });
  widget.serialize = false; // values are stored by position: this widget is the last one and has none
  if (node.size[0] < 360) node.setSize([360, node.size[1]]);

  chain(text, "callback", view.render);
  chain(node, "onConfigure", view.render);
  chain(node, "onConnectionsChange", view.render);
  chain(node, "onRemoved", () => {
    view.close();
    removed.set(view.element, node.id);
  });
  view.render();
}

const fitted = new WeakMap(); // node -> {height: what fitHeight() gave it, chosen: what it had before}

/**
 * The classic view grows a node only when it draws it, and one frame late: a list that changes while the
 * tab is in the background would hang out of its node. When the list gets shorter, the node goes back to the height that the user chose.
 * In Nodes 2.0 the browser fits the node, and a height that is set there becomes its smallest one.
 */
export function fitHeight(node) {
  if (window.LiteGraph.vueNodesMode || node.flags.collapsed) return;
  const [width, height] = node.size;
  const last = fitted.get(node);
  const chosen = last?.height === height ? last.chosen : height;
  const next = Math.max(chosen, node.computeSize()[1]);
  if (next === height) return;
  node.setSize([width, next]);
  fitted.set(node, { height: next, chosen });
}

/**
 * Undo loads the workflow again with new node objects, but Nodes 2.0 keeps the elements of the old ones
 * on screen when the ids are the same. Put the new lists in their place. Call it after every load.
 */
export function replaceOldLists(graph) {
  for (const [element, id] of removed) {
    const widget = element.isConnected && graph.getNodeById(id)?.widgets?.find(({ type }) => type === WIDGET_TYPE);
    if (widget) element.replaceWith(widget.element);
  }
  removed.clear();
}

function chain(object, name, after) {
  const original = object[name];
  object[name] = function (...args) {
    const result = original?.apply(this, args);
    after();
    return result;
  };
}

function createView({ getText, setText, isLinked, onRender }) {
  let entries = [];
  let wantsClip = false;
  let clipShown = false; // then both strengths are set one by one, else CLIP follows the model
  let wantsText = false;
  let closePicker = null;
  const rows = [];

  // Nodes 2.0 lets a part of a node scroll with the wheel once it has the focus.
  const rowBox = el("div.lmp-rows", { role: "list", tabIndex: -1, "data-capture-wheel": "true" });
  const note = el("div.lmp-note");
  const raw = el("textarea.lmp-raw", { spellcheck: false, hidden: true, "data-capture-wheel": "true" });
  const add = el("button.lmp-button.lmp-add", { type: "button", onclick: pick }, icon("plus"), t("add_lora"));
  const clip = el("button.lmp-button", { type: "button", onclick: toggleClip }, "CLIP");
  const edit = el("button.lmp-button", { type: "button", title: t("edit_text_tip"), onclick: toggleText }, icon("text"), t("edit_text"));
  const element = el("div.lmp-list", {}, el("div.lmp-head", {}, add, el("span.lmp-space"), clip, edit), rowBox, note, raw);

  raw.addEventListener("input", () => setText(raw.value)); // at once, so that a queued prompt has it
  raw.addEventListener("change", () => withUndo(app.canvas, () => setText(raw.value)));
  element.addEventListener("wheel", scrollOrZoom, { passive: false });

  /** `change` edits the parsed entries; the new text comes back through render(). */
  function update(change) {
    const next = parse(getText());
    change(next);
    withUndo(app.canvas, () => setText(format(next)));
  }

  function render() {
    const linked = isLinked();
    const asText = wantsText && !linked;
    entries = linked ? [] : parse(getText());
    if (rows.length > entries.length) hidePreview(); // an element that is removed gets no pointerleave
    while (rows.length > entries.length) rows.pop().element.remove();
    while (rows.length < entries.length) {
      rows.push(createRow(rows.length));
      rowBox.append(rows.at(-1).element);
    }
    const differs = entries.some((entry) => entry.strength_clip !== entry.strength_model);
    clipShown = wantsClip || differs;
    element.classList.toggle("lmp-with-clip", clipShown);
    clip.disabled = differs || linked;
    clip.title = t(differs ? "clip_in_use" : "clip_tip");
    clip.setAttribute("aria-pressed", clipShown);
    entries.forEach((entry, index) => rows[index].show(entry));

    raw.hidden = !asText;
    rowBox.hidden = asText || !entries.length;
    note.hidden = asText || entries.length > 0;
    note.textContent = t(linked ? "linked_list" : "empty_list");
    add.disabled = edit.disabled = linked;
    edit.setAttribute("aria-pressed", asText);
    if (document.activeElement !== raw) raw.value = getText();
    element.style.minHeight = `${minHeight()}px`;
    onRender();
    app.canvas?.setDirty(true, true);
  }

  function minHeight() {
    const count = Math.min(Math.max(entries.length, wantsText ? 3 : 1), VISIBLE_ROWS);
    return HEAD_HEIGHT + count * ROW_HEIGHT;
  }

  function toggleClip() {
    wantsClip = !wantsClip;
    render();
  }

  function toggleText() {
    wantsText = !wantsText;
    render();
    if (wantsText) raw.focus();
  }

  function pick() {
    closePicker?.();
    closePicker = openPicker(add, (card) => update((list) => {
      const known = findEntry(list, card.syntax_name);
      if (known) known.enabled = true;
      else {
        const strength_model = card.strength_model ?? 1;
        list.push({ name: card.syntax_name, strength_model, strength_clip: card.strength_clip ?? strength_model, enabled: true });
      }
    }));
  }

  // ------------------------------------------------------------ one row

  /** Rows belong to a position in the list, not to a LoRA, so that the focus stays while the text changes. */
  function createRow(index) {
    let name = null;
    let card = null;
    let cards; // undefined: not known yet
    const enabled = el("button.lmp-switch", { type: "button", role: "switch", onclick: () => update((list) => { list[index].enabled = !list[index].enabled; }) });
    const grip = el("button.lmp-grip", { type: "button", title: t("row_move") }, icon("grip"));
    const title = el("span.lmp-title");
    const model = strengthField("strength_model", (value) => update((list) => {
      list[index].strength_model = value;
      if (!clipShown) list[index].strength_clip = value;
    }));
    const clipField = strengthField("strength_clip", (value) => update((list) => { list[index].strength_clip = value; }));
    clipField.element.classList.add("lmp-clip");
    const remove = el("button.lmp-icon-button", { type: "button", title: t("row_remove"), onclick: () => update((list) => list.splice(index, 1)) }, icon("close"));
    const row = el("div.lmp-row", { role: "listitem" }, grip, enabled, title, model.element, clipField.element, remove);

    title.addEventListener("pointerenter", () => showPreview(title, card));
    title.addEventListener("pointerleave", hidePreview);
    makeSortable(grip, index);

    function describe() {
      const isMissing = cards?.length === 0;
      card = cards?.length === 1 ? cards[0] : null;
      title.textContent = (card ? [card.title, card.version_name] : [name, cards?.length > 1 && t("row_several")]).filter(Boolean).join(" · ");
      title.title = [name, ...(isMissing ? [t("row_missing")] : (cards ?? []).map(cardPath))].join("\n");
      row.classList.toggle("lmp-missing", isMissing);
      enabled.setAttribute("aria-label", `${t("row_on")} ${title.textContent}`);
    }

    function show(entry) {
      row.classList.toggle("lmp-off", !entry.enabled);
      enabled.setAttribute("aria-checked", entry.enabled);
      model.show(entry.strength_model);
      clipField.show(entry.strength_clip);
      if (entry.name !== name) {
        name = entry.name;
        cards = undefined;
        hidePreview();
        describe();
      }
      const wanted = name;
      findCards(name).then((found) => {
        if (wanted !== name) return;
        cards = found;
        describe();
      }, () => {}); // the list works without the manager, only titles and pictures are missing
    }

    return { element: row, grip, show };
  }

  function makeSortable(grip, start) {
    let from = null;
    let order = null;
    const redraw = () => order.forEach((entry, index) => {
      rows[index].show(entry);
      rows[index].element.classList.toggle("lmp-dragged", index === from);
    });

    grip.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      grip.setPointerCapture(event.pointerId);
      from = start;
      order = [...entries];
      redraw();
    });
    grip.addEventListener("pointermove", (event) => {
      if (!order) return;
      const over = rows.findIndex((row) => event.clientY < row.element.getBoundingClientRect().bottom);
      const to = over < 0 ? rows.length - 1 : over;
      if (to === from) return;
      order.splice(to, 0, ...order.splice(from, 1));
      from = to;
      redraw();
    });
    grip.addEventListener("lostpointercapture", () => {
      if (!order) return;
      const moved = from !== start;
      const result = order;
      from = order = null;
      rows.forEach((row) => row.element.classList.remove("lmp-dragged"));
      if (moved) update((list) => list.splice(0, list.length, ...result));
    });
    grip.addEventListener("keydown", (event) => {
      const to = start + { ArrowUp: -1, ArrowDown: 1 }[event.key];
      if (!rows[to]) return;
      event.preventDefault();
      event.stopPropagation();
      update((list) => list.splice(to, 0, ...list.splice(start, 1)));
      rows[to].grip.focus();
    });
  }

  // ------------------------------------------------------------ wheel

  function scrollOrZoom(event) {
    if (window.LiteGraph.vueNodesMode) return;
    const box = event.target.closest(".lmp-rows, .lmp-raw");
    if (!event.ctrlKey && box && box.scrollHeight > box.clientHeight) return;
    event.preventDefault();
    app.canvas.processMouseWheel(event);
  }

  function close() {
    hidePreview();
    closePicker?.();
  }

  return { element, render, close, minHeight };
}

/** A number that is changed by dragging sideways, typing, or the up and down keys. */
function strengthField(label, commit) {
  let value = 1;
  let drag = null;
  const input = el("input.lmp-number", { type: "text", inputMode: "decimal", title: t(label), "aria-label": t(label) });

  const show = (next) => {
    value = next;
    input.value = formatNumber(next);
  };
  const set = (next) => {
    const limited = Number(Math.min(Math.max(next, -LIMIT), LIMIT).toFixed(4));
    if (Number.isFinite(limited) && limited !== value) commit(limited);
    input.value = formatNumber(value);
  };
  const typed = () => set(input.value.trim() ? Number(input.value.replace(",", ".")) : NaN);
  const step = (event) => (event.shiftKey ? 0.01 : 0.05);

  input.addEventListener("change", typed);
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      typed();
      input.select();
    } else if (event.key === "ArrowUp" || event.key === "ArrowDown") {
      event.preventDefault();
      set(value + (event.key === "ArrowUp" ? 1 : -1) * step(event));
    } else if (event.key === "Escape") {
      input.value = formatNumber(value);
      input.blur();
    }
  });
  input.addEventListener("pointerdown", (event) => {
    if (event.button !== 0 || document.activeElement === input) return;
    event.preventDefault(); // a drag must not select text; a plain click focuses below
    input.setPointerCapture(event.pointerId);
    drag = { x: event.clientX, start: value, moved: false };
  });
  input.addEventListener("pointermove", (event) => {
    if (!drag) return;
    const distance = event.clientX - drag.x;
    if (Math.abs(distance) > 3) drag.moved = true;
    if (drag.moved) input.value = formatNumber(drag.start + Math.round(distance / 6) * step(event));
  });
  input.addEventListener("lostpointercapture", () => {
    if (!drag) return;
    const { moved } = drag;
    drag = null;
    if (moved) typed();
    else {
      input.focus();
      input.select();
    }
  });
  return { element: input, show };
}

// ---------------------------------------------------------------- picture on hover

let preview = null;

function showPreview(anchor, card) {
  hidePreview();
  if (!card) return;
  preview = el("div.lmp-preview", {}, coverOf(card),
    el("strong", {}, card.title),
    el("span", {}, [card.version_name, card.base_model].filter(Boolean).join(" · ")),
    el("span", {}, card.file_name),
    card.trigger_words.length ? el("em", {}, card.trigger_words.join(", ")) : null);
  document.body.append(preview);
  placeBeside(preview, anchor.closest(".lmp-list"));
}

function hidePreview() {
  preview?.remove();
  preview = null;
}
