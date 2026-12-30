// The wall of cards of one page, with its skeleton, empty and error states.
//
// createGrid({key(item), card(item) → props of card.js, selection, selectable(item)}) → grid
//   grid.el              put it into the scrolling part of the view (class "scroll")
//   grid.loading()       skeleton at first, later the old cards stay visible and faded
//   grid.show(items)     unchanged cards are kept, so a refresh does not flicker
//   grid.state(node)     a stateBox() or errorState() instead of the cards
//   grid.update(key, patch)   changes one card in place (progress, heart)
//   grid.toTop()         after a change of page or filter
//   grid.focus(key, {scroll})   the keyboard goes on at this card; scroll: also bring it into sight
//   grid.setCardWidth(px)
// createPager({onPage(page)}) → {el, update({page, pages, hasNext, total})}
//   With pages: a list to jump. Without (CivitAI gives only a next page): 第 N 頁, back and forth.

import { h } from "../dom.js";
import { num, t } from "../i18n.js";
import { on } from "../store.js";
import { button } from "./button.js";
import { createCard } from "./card.js";

const SKELETONS = 24;
// This much of a card, in px, is enough to find it.
const IN_SIGHT = 60;

export function createGrid({ key, card, selection, selectable = () => true }) {
  const wall = h("div", { class: "grid" });
  const el = h("div", { class: "grid-box" }, wall);
  // key → {item, text, card}
  let shown = new Map();

  function build(item) {
    const id = key(item);
    const select = selection && selectable(item) && {
      active: selection.active,
      toggle: (range) => (range ? selection.range(id, item) : selection.toggle(id, item)),
    };
    return createCard({ ...card(item), select: select || null });
  }

  function markSelected() {
    el.classList.toggle("is-selecting", selection.active());
    for (const [id, entry] of shown) entry.card.setSelected(selection.has(id));
  }
  selection?.onChange(markSelected);

  function show(items) {
    const next = new Map();
    for (const item of items) {
      const id = key(item);
      const text = JSON.stringify(item);
      const old = shown.get(id);
      next.set(id, old?.text === text ? old : { item, text, card: build(item) });
    }
    shown = next;
    place([...shown.values()].map((entry) => entry.card));
    // Taking the wall out and putting it back would lose the focus.
    if (el.firstChild !== wall) el.replaceChildren(wall);
    el.removeAttribute("aria-busy");
    selection?.setPage(items.filter(selectable).map((item) => ({ key: key(item), item })));
  }

  // Only what changed is touched: kept cards do not load their pictures again and keep the focus.
  function place(cards) {
    const nodes = cards.map((entry) => entry.el);
    const active = document.activeElement;
    const focused = [...wall.children].findIndex((node) => node.contains(active));
    const keep = new Set(nodes);
    for (const node of [...wall.children]) if (!keep.has(node)) node.remove();
    nodes.forEach((node, i) => {
      if (wall.children[i] !== node) wall.insertBefore(node, wall.children[i] || null);
    });
    if (focused < 0 || wall.contains(document.activeElement)) return;
    const next = wall.contains(active) ? active : nodes[Math.min(focused, nodes.length - 1)]?.querySelector(".card-title");
    next?.focus({ preventScroll: true });
  }

  // Blur and the grey buttons depend on the settings.
  on("config", () => {
    if (!shown.size) return;
    const items = [...shown.values()].map((entry) => entry.item);
    shown = new Map();
    show(items);
  });

  return {
    el,
    show,
    loading() {
      el.setAttribute("aria-busy", "true");
      if (shown.size && wall.isConnected) return;
      el.replaceChildren(skeleton());
    },
    state(node) {
      shown = new Map();
      wall.replaceChildren();
      el.removeAttribute("aria-busy");
      el.replaceChildren(node);
      selection?.setPage([]);
    },
    update(id, patch) {
      shown.get(id)?.card.update(patch);
    },
    toTop() {
      el.closest(".scroll")?.scrollTo({ top: 0 });
    },
    focus(id, { scroll = false } = {}) {
      const node = shown.get(id)?.card.el;
      if (!node) return;
      const view = el.closest(".scroll").getBoundingClientRect();
      const { top, bottom } = node.getBoundingClientRect();
      if (scroll && (bottom < view.top + IN_SIGHT || top > view.bottom - IN_SIGHT)) node.scrollIntoView({ block: "center" });
      node.querySelector(".card-title").focus({ preventScroll: true });
    },
    setCardWidth(px) {
      el.style.setProperty("--card", `${px}px`);
    },
  };
}

export function skeleton(count = SKELETONS) {
  return h("div", { class: "grid", aria: { hidden: "true" } }, Array.from({ length: count }, () => h("div", { class: "card is-skeleton" },
    h("div", { class: "card-pic" }), h("div", { class: "card-body" }, h("i"), h("i"), h("i")))));
}

export function createPager({ onPage }) {
  const el = h("nav", { class: "pager", aria: { label: t("page.nav") }, hidden: true });

  function update({ page, pages = null, hasNext = page < pages, total = null }) {
    el.hidden = page === 1 && !hasNext;
    const jump = pages > 2 ? h("select", {
      class: "input", value: page, aria: { label: t("page.jump") }, on: { change: (event) => onPage(Number(event.target.value)) },
    }, Array.from({ length: pages }, (_, i) => h("option", { value: i + 1 }, i + 1))) : page;
    const [before, after] = t(pages ? "page.ofPages" : "page.number", { pages: num(pages) }).split("{page}");
    el.replaceChildren(
      button(t("page.previous"), { icon: "chevron-left", disabled: page === 1, onClick: () => onPage(page - 1) }),
      h("span", { class: "pager-place" }, before, jump, after, total !== null && h("small", {}, t("page.total", { n: num(total) }))),
      button(t("page.next"), { icon: "chevron-right", class: "btn-end", disabled: !hasNext, onClick: () => onPage(page + 1) }));
  }
  return { el, update };
}
