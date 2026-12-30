// Choosing several cards; the choice survives paging.
//
// createSelection() → selection
//   size · has(key) · items() · keys() · active()
//   toggle(key, item) · range(key, item) from the last toggled card on this page to this one
//   setPage([{key, item}]) which cards are on screen (the grid does this) · selectPage() · add([{key, item}]) · clear()
//   offPage() how many chosen cards are not on this page · wholePage() true when all cards of this page are chosen ·
//   onChange(fn) · last: the key that was toggled last
// createSelectionBar(selection, {grid, actions, menu, onSelectAll, total}) → element for the pane, before the cards: it lies
//                                                                     above them, but the Tab key reaches it first
//   actions(): [{label, short, icon, kind, write, run}] · menu(): items for ⋯
//   onSelectAll() with total(): offers 選取全部 N 個 when more match than are chosen
//   While something is chosen: Esc clears it, Ctrl+A takes the whole page.

import { h, icon } from "../dom.js";
import { num, t } from "../i18n.js";
import { button } from "./button.js";
import { anyLayer, onEscape } from "./layers.js";
import { moreButton } from "./menu.js";

export function createSelection() {
  const chosen = new Map();
  const listeners = new Set();
  let page = [];
  let last = null;
  const changed = () => listeners.forEach((fn) => fn());

  return {
    get size() { return chosen.size; },
    get last() { return last; },
    active: () => chosen.size > 0,
    has: (key) => chosen.has(key),
    keys: () => [...chosen.keys()],
    items: () => [...chosen.values()],
    offPage: () => chosen.size - page.filter(({ key }) => chosen.has(key)).length,
    wholePage: () => page.every(({ key }) => chosen.has(key)),
    onChange: (fn) => listeners.add(fn),
    setPage(entries) {
      page = entries;
      // Fresh data for cards that are chosen and visible again.
      for (const { key, item } of page) if (chosen.has(key)) chosen.set(key, item);
      changed();
    },
    toggle(key, item) {
      if (!chosen.delete(key)) chosen.set(key, item);
      last = key;
      changed();
    },
    range(key, item) {
      const from = page.findIndex((entry) => entry.key === last);
      const to = page.findIndex((entry) => entry.key === key);
      if (from < 0 || to < 0) {
        this.toggle(key, item);
        return;
      }
      for (const entry of page.slice(Math.min(from, to), Math.max(from, to) + 1)) chosen.set(entry.key, entry.item);
      last = key;
      changed();
    },
    selectPage() {
      this.add(page);
    },
    add(entries) {
      for (const entry of entries) chosen.set(entry.key, entry.item);
      changed();
    },
    clear() {
      chosen.clear();
      changed();
      last = null;
    },
  };
}

export function createSelectionBar(selection, { grid, actions, menu, onSelectAll, total }) {
  const count = h("strong", { aria: { live: "polite" } });
  const note = h("small");
  const all = button("", { kind: "quiet", onClick: () => onSelectAll() });
  const tools = h("div", { class: "selbar-tools" });
  const bar = h("div", { class: "selbar", role: "toolbar", aria: { label: t("select.bar") }, hidden: true },
    h("div", { class: "selbar-info" }, count, note, all,
      button(t("select.clear"), { icon: "close", kind: "quiet", iconOnly: true, onClick: () => selection.clear() })),
    tools);

  selection.onChange(() => {
    const appears = bar.hidden && selection.active();
    const focused = bar.contains(document.activeElement);
    bar.hidden = !selection.active();
    if (bar.hidden) {
      if (focused) grid.focus(selection.last);
      return;
    }
    count.textContent = t("select.count", { n: num(selection.size) });
    const away = selection.offPage();
    note.textContent = away ? t("select.offPage", { n: num(away) }) : "";
    // The chosen ones may be from other folders.
    all.hidden = !onSelectAll || (total() <= selection.size && selection.wholePage());
    if (!all.hidden) all.querySelector(".btn-label").textContent = t("select.all", { n: num(total()) });
    if (!appears) return;
    tools.replaceChildren(...actions().map(({ label, short, run, ...options }) => {
      const el = button(label, { ...options, title: label, onClick: run });
      el.append(h("span", { class: "btn-short", aria: { hidden: "true" } }, short || label));
      return el;
    }));
    if (menu) tools.append(moreButton(menu));
  });

  const visible = () => bar.getClientRects().length > 0;
  onEscape(() => {
    if (!visible()) return false;
    selection.clear();
    return true;
  });
  document.addEventListener("keydown", (event) => {
    const typing = event.target.closest?.("input, textarea, select, [contenteditable]");
    if (event.key.toLowerCase() !== "a" || !(event.ctrlKey || event.metaKey) || typing || anyLayer() || !visible()) return;
    event.preventDefault();
    selection.selectPage();
  });
  return bar;
}
