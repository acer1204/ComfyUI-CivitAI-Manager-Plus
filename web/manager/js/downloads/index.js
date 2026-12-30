// 下載: every download and every 補齊 run, one row each. What needs a decision stands on top.

import { downloads, pollDownloads, showError } from "../actions.js";
import { post } from "../api.js";
import { config } from "../config.js";
import { h } from "../dom.js";
import { bytes, num, t } from "../i18n.js";
import "../i18n/downloads.js";
import { on } from "../store.js";
import { button } from "../ui/button.js";
import { confirmDialog } from "../ui/dialog.js";
import { moreButton } from "../ui/menu.js";
import { errorState, stateBox } from "../ui/state.js";
import { createRow } from "./row.js";

const isActive = (row) => row.status === "running" || row.status === "queued";

// In this order. Running rows are the oldest ones that wait, so nothing moves when the next one starts.
const GROUPS = [
  { name: "attention", pick: (rows) => rows.filter((row) => row.status === "attention") },
  { name: "active", pick: (rows) => rows.filter(isActive).reverse() },
  { name: "done", pick: (rows) => rows.filter((row) => row.status === "done").sort((a, b) => b.finished_at - a.finished_at) },
];

let ctx;
let content;
let summary;
let retryAll;
let clearDone;
let sections;
let active = false;
let words = "";
// The list that is drawn: the server sends a new one only when a row changed its state.
let shown = null;
// Was ComfyUI away when it was drawn? An empty list says so.
let offline = false;
// row id → {el, update}
let views = new Map();

function draw() {
  drawSummary();
  if (downloads.rows === shown && downloads.offline === offline) {
    for (const row of shown) if (row.status === "running") views.get(row.id)?.update(row);
    return;
  }
  ({ rows: shown, offline } = downloads);
  drawList();
}

function drawSummary() {
  const { unfinished, attention, speed } = downloads.totals;
  summary.textContent = [
    unfinished && t("downloads.unfinished", { n: num(unfinished) }), speed && !downloads.offline && `${bytes(speed)}/s`,
  ].filter(Boolean).join(" · ");
  retryAll.disabled = !attention;
  clearDone.disabled = !downloads.rows.some((row) => row.status === "done");
  content.classList.toggle("is-offline", downloads.offline);
}

function drawList() {
  const rows = downloads.rows.filter(matches);
  const focus = rememberFocus();
  if (!rows.length) {
    views.clear();
    content.replaceChildren(emptyState());
    focus();
    return;
  }
  const old = views;
  views = new Map(rows.map((row) => [row.id, old.get(row.id) || createRow(row)]));
  for (const { name, pick } of GROUPS) {
    const { el, count, list } = sections[name];
    const group = pick(rows);
    el.hidden = !group.length;
    count.textContent = num(group.length);
    for (const row of group) views.get(row.id).update(row);
    place(list, group.map((row) => views.get(row.id).el));
  }
  content.replaceChildren(...GROUPS.map(({ name }) => sections[name].el));
  focus();
}

/** Moves only rows that are not in their place yet, so the others keep the focus and their pictures. */
function place(list, nodes) {
  const keep = new Set(nodes);
  for (const node of [...list.children]) if (!keep.has(node)) node.remove();
  nodes.forEach((node, i) => {
    if (list.children[i] !== node) list.insertBefore(node, list.children[i] || null);
  });
}

/** A row that moves or disappears must not send the keyboard back to the top of the page. */
function rememberFocus() {
  const before = document.activeElement;
  const at = [...content.querySelectorAll(".dl-row")].findIndex((node) => node.contains(before));
  return () => {
    if (at < 0 || document.activeElement === before) return;
    const rows = content.querySelectorAll(".dl-row");
    const target = before.isConnected ? before : (rows[Math.min(at, rows.length - 1)] || content).querySelector(".btn");
    target?.focus({ preventScroll: true });
  };
}

function matches(row) {
  const text = [row.name, row.version_name, row.file_name, row.base_model, row.folder].join(" ").toLowerCase();
  return words.toLowerCase().split(/\s+/).every((word) => text.includes(word));
}

function emptyState() {
  if (downloads.rows.length) return stateBox({ icon: "search", title: t("downloads.noMatch", { words }) });
  if (downloads.offline) return errorState({ code: "unreachable" }, load);
  return stateBox({
    icon: "download", title: t("downloads.empty"), text: t("downloads.emptyText"),
    actions: [{ label: t("tab.browse"), icon: "globe", kind: "primary", run: () => ctx.navigate("browse") }],
  });
}

async function load() {
  await pollDownloads();
  if (active) draw();
}

async function askAll(what) {
  try {
    await post(`downloads/${what}`);
    await pollDownloads();
  } catch (err) {
    showError(err);
  }
}

async function cancelAll() {
  const rows = downloads.rows.filter((row) => row.status !== "done");
  const sure = await confirmDialog({
    title: t("downloads.cancelAllTitle", { n: num(rows.length) }),
    text: t("downloads.cancelAllText"),
    body: h("ul", { class: "filelist" }, rows.map((row) => h("li", {}, h("span", {}, row.name || t("repair")), h("small", {}, row.version_name)))),
    confirm: t("downloads.cancelAll"),
    danger: true,
  });
  if (sure) await askAll("cancel-all");
}

function createSection(name) {
  const count = h("small");
  const list = h("ul", { class: "dl-list" });
  const el = h("section", { class: "dl-group", dataset: { group: name } }, h("h2", {}, t(`downloads.group.${name}`), count), list);
  return { el, count, list };
}

const skeleton = () => h("div", { class: "dl-list", aria: { hidden: "true" } },
  Array.from({ length: 3 }, () => h("div", { class: "dl-row is-skeleton" })));

function mount(root, context) {
  ctx = context;
  sections = Object.fromEntries(GROUPS.map(({ name }) => [name, createSection(name)]));
  summary = h("span", { class: "dl-summary" });
  retryAll = button(t("downloads.retryAll"), { icon: "refresh", write: true, disabled: true, onClick: () => askAll("retry-all") });
  clearDone = button(t("downloads.clearDone"), { icon: "check", write: true, disabled: true, onClick: () => askAll("clear-done") });
  const more = moreButton(() => [{
    label: t("downloads.cancelAll"), icon: "close", danger: true, write: true, run: cancelAll,
    disabled: !downloads.totals.unfinished, reason: t("downloads.nothingToCancel"),
  }]);
  content = h("div", { class: "dl" }, skeleton());
  root.append(h("div", { class: "pane" },
    h("div", { class: "toolbar" }, summary, h("span", { class: "spacer" }), retryAll, clearDone, more),
    h("div", { class: "scroll" }, content)));

  on("downloads", () => { if (active) draw(); });
  on("config", () => {
    if (config.access === "login") return;
    // The key and the setting for adult pictures change what a row shows.
    views.clear();
    shown = null;
    if (active) draw();
  });
}

export default {
  mount,
  activate() {
    active = true;
    return load();
  },
  deactivate() {
    active = false;
  },
  onSearch(text) {
    words = text;
    shown = null;
    draw();
  },
};
