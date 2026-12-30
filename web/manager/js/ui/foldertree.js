// createFolderTree({id, label, rootLabel, look(node, level), onSelect(path), menu(node)})
//   → {el, setData(folders), select(path), rename(from, to)}
//   setData takes the answer of GET folders: {tree:[{path, name, count, children}], total}. The first row stands for
//   everything (path ""). menu(node) returns menu items for ⋯ and the right click (optional; node of the root: path "").
//   look(node, level) → {name, icon} when a row shows something else than a folder; the level of the first ones is 1.
//   Open branches are remembered in the browser under `id`; rename() keeps them open under the new path.
//   Keys: ↑ ↓ move, → ← open and close, Enter selects.

import { h, icon } from "../dom.js";
import { num } from "../i18n.js";
import { ui } from "../store.js";
import { contextMenu, moreButton } from "./menu.js";

const asFolder = ({ name }) => ({ name, icon: "folder" });

export function createFolderTree({ id, label, rootLabel, look = asFolder, onSelect, menu }) {
  const el = h("div", { class: "tree", role: "tree", aria: { label } });
  const open = new Set(ui.get(`tree.${id}`, []));
  let data = { tree: [], total: 0 };
  let selected = "";

  function draw(focusPath = el.contains(document.activeElement) ? document.activeElement.dataset.path : null) {
    const rows = [row({ path: "", name: rootLabel, count: data.total, children: [] }, 1)];
    const add = (nodes, level) => {
      for (const node of nodes) {
        rows.push(row(node, level));
        if (open.has(node.path)) add(node.children, level + 1);
      }
    };
    add(data.tree, 1);
    el.replaceChildren(...rows);
    // One row takes part in the tab order, the arrow keys do the rest.
    const target = rows.find((item) => item.dataset.path === (focusPath ?? selected)) || rows[0];
    target.tabIndex = 0;
    if (focusPath !== null) target.focus();
  }

  function row(node, level) {
    const branch = node.children.length > 0;
    const shown = node.path ? look(node, level) : asFolder(node);
    const item = h("div", {
      class: "tree-row", role: "treeitem", tabindex: -1, dataset: { path: node.path },
      title: node.path ? (look === asFolder ? node.path : shown.name) : null,
      style: { "--level": level - 1 },
      aria: {
        level, selected: String(node.path === selected), expanded: branch ? String(open.has(node.path)) : null,
      },
      on: { click: () => choose(node.path) },
    },
    h("span", { class: "tree-arrow", on: { click: (event) => { event.stopPropagation(); if (branch) toggle(node.path); } } },
      branch && icon("chevron-right")),
    icon(shown.icon),
    h("span", { class: "tree-name" }, shown.name),
    h("span", { class: "tree-count" }, num(node.count)));
    if (menu?.(node).length) {
      const items = () => menu(node);
      const more = moreButton(items, { tabindex: -1 });
      more.addEventListener("click", (event) => event.stopPropagation());
      item.append(more);
      contextMenu(item, items);
    }
    return item;
  }

  function toggle(path) {
    if (open.has(path)) open.delete(path);
    else open.add(path);
    remember();
    draw(path);
  }

  const remember = () => ui.set(`tree.${id}`, [...open]);

  function choose(path) {
    selected = path;
    draw(path);
    onSelect(path);
  }

  el.addEventListener("keydown", (event) => {
    if (!event.target.classList.contains("tree-row")) return;
    const rows = [...el.children];
    const at = rows.indexOf(event.target);
    const path = event.target.dataset.path;
    const expanded = event.target.getAttribute("aria-expanded");
    const steps = {
      ArrowDown: () => rows[at + 1]?.focus(),
      ArrowUp: () => rows[at - 1]?.focus(),
      Home: () => rows[0].focus(),
      End: () => rows[rows.length - 1].focus(),
      ArrowRight: () => (expanded === "false" ? toggle(path) : expanded === "true" && rows[at + 1].focus()),
      ArrowLeft: () => (expanded === "true" ? toggle(path) : rows.find((item) => item.dataset.path === parentOf(path))?.focus()),
      Enter: () => choose(path),
      " ": () => choose(path),
    };
    if (!steps[event.key]) return;
    event.preventDefault();
    steps[event.key]();
  });

  function openParents(path) {
    for (let up = parentOf(path); up; up = parentOf(up)) open.add(up);
  }

  return {
    el,
    setData(folders) {
      data = folders;
      draw();
    },
    rename(from, to) {
      for (const path of [...open]) {
        if (path !== from && !path.startsWith(`${from}/`)) continue;
        open.delete(path);
        open.add(to + path.slice(from.length));
      }
      remember();
    },
    select(path) {
      selected = path;
      openParents(path);
      draw();
    },
  };
}

const parentOf = (path) => path.split("/").slice(0, -1).join("/");
