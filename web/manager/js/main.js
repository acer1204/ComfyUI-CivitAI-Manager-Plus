// The frame of the page: header, tabs, search box, read-only line, login, and one view per tab.
//
// A view is the default export of its module:
//   mount(root, ctx)       once, before the first activate; root is an empty element that fills the page below the header
//   activate(params)       the tab was opened or its address changed: #library?folder=a → {folder: "a"}. May be async.
//   deactivate()           another tab was opened. The DOM stays (hidden): stop timers and running requests.
//   onSearch(text, {submitted})   from the search box: submitted is false while typing, true for Enter and ✕
//   filterPanel()          optional: content of the filter panel; without it the filter button is hidden
// ctx = {navigate(view, params), setSearch(text), setFilterCount(n), closeFilter()}

import { downloads, loadParts, openSettings, pollDownloads, stopPolling } from "./actions.js";
import { config, localAddress, reloadConfig } from "./config.js";
import { h, icon, setAria } from "./dom.js";
import { getLang, num, pickLang, setLang, t } from "./i18n.js";
import "./i18n/common.js";
import { on, ui } from "./store.js";
import { button } from "./ui/button.js";
import { openDialog, openPanel } from "./ui/dialog.js";
import { skeleton } from "./ui/grid.js";
import { showKeys } from "./ui/keys.js";
import { anyLayer, openLayer } from "./ui/layers.js";
import { brand, createLogin } from "./ui/login.js";
import { createSearchBox } from "./ui/searchbox.js";
import { goTo } from "./ui/steps.js";
import { errorState, stateBox } from "./ui/state.js";

const VIEWS = {
  library: { icon: "library", load: () => import("./library/index.js") },
  browse: { icon: "globe", load: () => import("./browse/index.js") },
  favorites: { icon: "heart", load: () => import("./library/favorites.js") },
  downloads: { icon: "download", load: () => import("./downloads/index.js") },
};

// The rest of the page waits until the first view has had time to show its pictures.
const LOAD_REST = 1500;

let shell;
// Config is known and nobody has to log in: views may run.
let ready = false;
let current = null;
let filter = null;
let login = null;

// ---------------------------------------------------------------- frame

function createShell() {
  const search = createSearchBox({
    onSearch(text, info) {
      current.search = text;
      if (current.active) current.view.onSearch(text, info);
    },
    onFilter: toggleFilter,
  });
  const tabs = Object.fromEntries(Object.entries(VIEWS).map(([name, view]) => [name, {
    name,
    load: view.load,
    search: "",
    filters: 0,
    view: null,
    active: false,
    root: h("section", { class: "view", dataset: { view: name }, aria: { label: t(`tab.${name}`) }, hidden: true }),
    link: h("a", { class: "tab", href: `#${name}` }, icon(view.icon), h("span", { class: "tab-label" }, t(`tab.${name}`))),
  }]));
  const badge = h("span", { class: "count" });
  tabs.downloads.link.append(badge);

  const theme = button("", { kind: "quiet", iconOnly: true, icon: "moon", onClick: switchTheme });
  const lang = button(t("lang.short"), { kind: "quiet", class: "lang", title: t("lang.switch"), aria: { label: t("lang.switch") }, onClick: switchLang });
  const readonly = h("div", { class: "notice", hidden: true }, icon("lock"),
    h("strong", {}, t("readonly.short")),
    h("span", { class: "notice-more" }),
    h("button", { class: "link notice-how", type: "button", on: { click: explainReadonly } }, t("readonly.why")));
  const offline = h("div", { class: "notice notice-bad", role: "alert", hidden: true }, icon("offline"), t("offline.line"));
  const problem = h("div", { class: "view", hidden: true });
  const app = h("div", { class: "app" },
    h("header", { class: "topbar" },
      h("a", { class: "brand-link", href: "#library", title: "LoRA Manager Plus" }, brand()),
      h("nav", { class: "tabs", aria: { label: t("tabs") } }, Object.values(tabs).map((tab) => tab.link)),
      search.el,
      h("div", { class: "topbar-tools" }, lang, theme,
        button(t("settings"), { kind: "quiet", iconOnly: true, icon: "settings", onClick: () => openSettings() }))),
    readonly, offline,
    h("main", { class: "views" }, Object.values(tabs).map((tab) => tab.root), problem));
  return { app, search, tabs, badge, theme, readonly, offline, problem };
}

function draw() {
  shell?.app.remove();
  shell = createShell();
  current = null;
  document.body.prepend(shell.app);
  paintTheme();
  openTab(shell.tabs[readAddress().name]);
}

function paintTheme() {
  const dark = document.documentElement.dataset.theme === "dark";
  shell.theme.replaceChildren(icon(dark ? "moon" : "sun"));
  const label = dark ? t("theme.light") : t("theme.dark");
  shell.theme.title = label;
  setAria(shell.theme, { label });
}

function switchTheme() {
  const root = document.documentElement;
  root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
  ui.set("theme", root.dataset.theme);
  paintTheme();
}

/** Each browser remembers its own, also one that may only look. The address says where to go on. */
function switchLang() {
  ui.set("lang", getLang() === "en" ? "zh-TW" : "en");
  location.reload();
}

function showReadonly() {
  shell.readonly.hidden = config.access !== "readonly";
  shell.readonly.querySelector(".notice-more").textContent = t("readonly.how", { url: localAddress() });
}

function explainReadonly() {
  openDialog({ title: t("readonly.why"), size: "s", body: h("p", {}, t("readonly.how", { url: localAddress() })) });
}

function toggleFilter() {
  const view = current.view;
  if (!current.active || !view.filterPanel) return;
  filter = openPanel(shell.search.filter, { title: t("filter"), body: view.filterPanel(), onClose: () => { filter = null; } });
}

on("downloads", ({ totals, offline }) => {
  const { unfinished, attention } = totals;
  shell.offline.hidden = !offline;
  shell.badge.textContent = unfinished ? num(unfinished) : "";
  shell.badge.classList.toggle("is-bad", attention > 0);
  setAria(shell.tabs.downloads.link, {
    label: unfinished ? t(attention ? "downloads.badgeAttention" : "downloads.badge", { n: num(unfinished), attention }) : null,
  });
});

on("config", () => {
  showReadonly();
  if (config.access === "login") askLogin();
});

// ---------------------------------------------------------------- tabs

function readAddress() {
  const [name, query] = location.hash.slice(1).split("?");
  return { name: Object.hasOwn(VIEWS, name) ? name : "library", params: Object.fromEntries(new URLSearchParams(query)) };
}

function navigate(name, params = {}) {
  const query = new URLSearchParams(params).toString();
  goTo(`#${name}${query ? `?${query}` : ""}`, route);
}

function openTab(tab) {
  if (current === tab) return;
  filter?.close();
  if (current?.active) current.view.deactivate();
  if (current) current.active = false;
  current = tab;
  for (const item of Object.values(shell.tabs)) {
    item.root.hidden = item !== tab;
    setAria(item.link, { current: item === tab ? "page" : null });
  }
  document.title = `${t(`tab.${tab.name}`)} · LoRA Manager Plus`;
  if (!tab.view) tab.root.replaceChildren(...waiting(tab.name));
  showSearch(tab);
}

/** The outline of a view until its module is here, so nothing jumps when it arrives. */
function waiting(name) {
  if (name === "downloads") return [];
  const pane = h("div", { class: "pane" }, h("div", { class: "toolbar is-blank" }), h("div", { class: "scroll" }, skeleton()));
  return name === "library" ? [h("div", { class: "side" }), pane] : [pane];
}

function showSearch(tab) {
  shell.search.set({
    text: tab.search, placeholder: t(`search.${tab.name}`), count: tab.filters, filters: Boolean(tab.view?.filterPanel),
  });
}

async function mountView(tab) {
  const { default: view } = await tab.load();
  if (tab.view) return;
  tab.root.replaceChildren();
  view.mount(tab.root, {
    navigate,
    setSearch(text) {
      tab.search = text;
      if (current === tab) shell.search.set({ text });
    },
    setFilterCount(count) {
      tab.filters = count;
      if (current === tab) shell.search.set({ count });
    },
    closeFilter: () => filter?.close(),
  });
  tab.view = view;
}

async function route() {
  const { name, params } = readAddress();
  const tab = shell.tabs[name];
  openTab(tab);
  // What was written into the search box while the view was on its way.
  let typed = "";
  try {
    if (!tab.view) {
      await mountView(tab);
      if (current !== tab) return;
      typed = shell.search.text;
      showSearch(tab);
    }
    tab.active = true;
    await tab.view.activate(params);
    if (typed && current === tab) shell.search.type(typed);
  } catch (err) {
    // The login page is open; the view is activated again after it.
    if (err.code === "login_needed") return;
    console.error(err);
    tab.active = false;
    tab.root.replaceChildren(stateBox({
      icon: "warning", role: "alert", title: t("view.failed"), text: t("view.failedText"),
      actions: [{ label: t("reload"), icon: "refresh", kind: "primary", run: () => location.reload() }],
    }));
  }
}

// ---------------------------------------------------------------- start and login

async function start() {
  shell.problem.hidden = true;
  current.root.hidden = false;
  try {
    await reloadConfig();
  } catch (err) {
    current.root.hidden = true;
    shell.problem.replaceChildren(errorState(err, start));
    shell.problem.hidden = false;
    return;
  }
  if (config.access === "login") return;
  ready = true;
  pollDownloads();
  await route();
  setTimeout(loadRest, LOAD_REST);
}

/** From now on every tab and window opens at once, and also when ComfyUI no longer answers. */
function loadRest() {
  for (const view of Object.values(VIEWS)) view.load().catch(() => {});
  loadParts();
}

function askLogin() {
  if (login) return;
  ready = false;
  stopPolling();
  const page = createLogin(async () => {
    login.close();
    login = null;
    await start();
  });
  login = openLayer(page, { kind: "login", closable: false });
  page.querySelector("input").focus();
}

on("login", askLogin);
addEventListener("hashchange", () => {
  if (ready) route();
  else openTab(shell.tabs[readAddress().name]);
});

document.addEventListener("keydown", (event) => {
  if (event.isComposing || event.defaultPrevented || anyLayer()) return;
  // Pressed again inside the box, Ctrl+F is the browser's own search.
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "f" && !shell.search.focused) {
    event.preventDefault();
    shell.search.focus();
  }
  if (event.ctrlKey || event.metaKey || event.altKey || event.target.closest("input, textarea, select, [contenteditable]")) return;
  if (event.key === "/") {
    event.preventDefault();
    shell.search.focus();
  } else if (event.key === "?") {
    showKeys();
  }
});

// The module of the first tab loads while the server answers; route() reports it when that fails.
VIEWS[readAddress().name].load().catch(() => {});
setLang(pickLang(ui.get("lang"), navigator.languages));
draw();
start();
