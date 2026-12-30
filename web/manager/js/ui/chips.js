// Small choices.
//
// chip(label, {on, onToggle(on), icon, count, title}) → button that remembers its state
// segmented({label, options:[{value, label}], value, more:{label, options}, onChange(value)}) → element with set(value)
//   one of a few; `more` puts the rare ones into a menu at the end
// facetList({items:[{name, count}], selected, onChange(names), limit, placeholder}) → element with set(items, selected)
//   several of many: chosen ones first, a search box and 顯示全部 when there are more than `limit`
// tagEditor({values, placeholder, label, onChange(values)}) → element
//   Enter or a comma adds, ✕ or Backspace removes; pasted lists are split at commas and line ends

import { h, icon as drawIcon, setAria } from "../dom.js";
import { num, t } from "../i18n.js";
import { button } from "./button.js";
import { openMenu } from "./menu.js";

export function chip(label, { on = false, onToggle, icon, count, title } = {}) {
  const el = h("button", {
    class: "chip", type: "button", title, aria: { pressed: String(on) },
    on: {
      click() {
        const next = el.getAttribute("aria-pressed") !== "true";
        el.setAttribute("aria-pressed", String(next));
        onToggle?.(next);
      },
    },
  }, icon && drawIcon(icon), h("span", { class: "chip-label" }, label), count !== undefined && h("small", {}, num(count)));
  return el;
}

export function segmented({ label, options, value, more, onChange }) {
  const el = h("div", { class: "segmented", role: "group", aria: { label } });
  const buttons = options.map((option) => h("button", {
    type: "button", on: { click: () => choose(option.value) },
  }, option.label));
  const moreEl = more && h("button", {
    type: "button", class: "segmented-more", aria: { haspopup: "menu", expanded: "false" },
    on: {
      click: () => openMenu(moreEl, more.options.map((option) => ({
        label: option.label, checked: option.value === value, run: () => choose(option.value),
      })), more.label),
    },
  });
  el.append(...buttons, ...(more ? [moreEl] : []));

  function choose(next) {
    if (next === value) return;
    el.set(next);
    onChange(next);
  }
  el.set = (next) => {
    value = next;
    options.forEach((option, i) => setAria(buttons[i], { pressed: String(option.value === value) }));
    if (!more) return;
    const rare = more.options.find((option) => option.value === value);
    moreEl.replaceChildren(rare ? rare.label : more.label, drawIcon("chevron-down"));
    setAria(moreEl, { pressed: String(Boolean(rare)) });
  };
  el.set(value);
  return el;
}

export function facetList({ items, selected = [], onChange, limit = 14, placeholder = t("facet.search") }) {
  let chosen = new Set(selected);
  let all = false;
  const search = h("input", {
    class: "input", type: "search", placeholder, aria: { label: placeholder }, on: { input: () => draw() },
  });
  const list = h("div", { class: "chips" });
  const toggleAll = button("", { kind: "quiet", onClick: () => { all = !all; draw(); } });
  const el = h("div", { class: "facets" }, search, list, toggleAll);

  function draw() {
    const words = search.value.trim().toLowerCase();
    const matching = items.filter((item) => item.name.toLowerCase().includes(words));
    const ordered = [...matching.filter((item) => chosen.has(item.name)), ...matching.filter((item) => !chosen.has(item.name))];
    const shown = all || words ? ordered : ordered.slice(0, Math.max(limit, chosen.size));
    list.replaceChildren(...shown.map((item) => chip(item.name, {
      on: chosen.has(item.name),
      count: item.count,
      onToggle(on) {
        if (on) chosen.add(item.name);
        else chosen.delete(item.name);
        onChange([...chosen]);
      },
    })));
    if (!shown.length) list.append(h("span", { class: "hint" }, t("facet.none")));
    search.hidden = items.length <= limit;
    toggleAll.hidden = items.length <= limit || Boolean(words);
    toggleAll.querySelector(".btn-label").textContent = all ? t("facet.less") : t("facet.all", { n: items.length });
  }
  el.set = (nextItems, nextSelected = [...chosen]) => {
    items = nextItems;
    chosen = new Set(nextSelected);
    draw();
  };
  draw();
  return el;
}

export function tagEditor({ values, placeholder, label, onChange }) {
  let tags = [...values];
  const input = h("input", { type: "text", placeholder, autocomplete: "off", spellcheck: false, aria: { label } });
  const el = h("div", { class: "tag-editor input", on: { click: (event) => event.target === el && input.focus() } });

  function draw() {
    el.replaceChildren(...tags.map((tag) => h("span", { class: "tag" }, h("span", {}, tag), h("button", {
      type: "button", aria: { label: t("removeItem", { name: tag }) }, on: { click: () => change(tags.filter((item) => item !== tag)) },
    }, drawIcon("close")))), input);
  }
  function change(next) {
    tags = next;
    draw();
    input.focus();
    onChange([...tags]);
  }
  function add(text) {
    const fresh = text.split(/[,，\n]/).map((part) => part.trim()).filter((part) => part && !tags.includes(part));
    input.value = "";
    if (fresh.length) change([...tags, ...new Set(fresh)]);
  }
  input.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    if (event.key === "Enter" || event.key === ",") {
      event.preventDefault();
      add(input.value);
    } else if (event.key === "Backspace" && !input.value && tags.length) {
      change(tags.slice(0, -1));
    }
  });
  input.addEventListener("paste", (event) => {
    const text = event.clipboardData.getData("text");
    if (!/[,，\n]/.test(text)) return;
    event.preventDefault();
    add(text);
  });
  input.addEventListener("blur", () => { if (input.value.trim()) add(input.value); });
  draw();
  return el;
}
