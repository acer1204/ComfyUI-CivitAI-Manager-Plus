// 瀏覽 CivitAI: search, filters, one-click downloads and batches.
//
// #browse?query=artist&by=user starts a search from elsewhere; by: "name" (default) | "tag" | "user".

import { downloads, openModel, openSettings, pollDownloads, showError, startDownload, startDownloads } from "../actions.js";
import { errorText, get, isAbort } from "../api.js";
import { config } from "../config.js";
import { h } from "../dom.js";
import { num, t } from "../i18n.js";
import "../i18n/browse.js";
import { on } from "../store.js";
import { button } from "../ui/button.js";
import { segmented } from "../ui/chips.js";
import { createGrid, createPager } from "../ui/grid.js";
import { createSelection, createSelectionBar } from "../ui/selection.js";
import { errorState, stateBox } from "../ui/state.js";
import { setAddress } from "../ui/steps.js";
import { blockReason, cardProps, cardState } from "./cards.js";
import { createFilters, filters } from "./filters.js";

const BY = ["name", "tag", "user"];
// CivitAI is asked when typing or ticking has stopped, not for every step.
const PAUSE = 500;
const RATE_LIMIT_WAIT = 60;

let ctx;
let filterSet;
let grid;
let pagers;
let scroll;
let bySwitch;
let selectAll;
const selection = createSelection();

let active = false;
let words = "";
let by = "name";
// The pages seen so far, {cursor, items, next, top}: going back asks nobody.
let pages = [{ cursor: null }];
let at = 0;
// The items of the cards that are shown. They stay, faded, until the next answer is here.
let wall = [];
let problem = null;
let request = null;
let timer = 0;
let basis = "";

// Version ids that were clicked, but are not in the list of downloads yet.
const starting = new Set();
// version id → what its card was drawn from, as text
const drawn = new Map();
// The cards of this page that can be chosen now, as text.
let offered = null;
// version id → its newest row in the list of downloads
let rows = new Map();
// Ids of the rows whose model had already arrived when the list came last.
let arrived = new Set();

// ---------------------------------------------------------------- asking CivitAI

/** Starts again at the first page, `wait` ms after the last call. The pages of the search before end at once. */
function search(wait = 0) {
  clearTimeout(timer);
  request?.abort();
  pages = [{ cursor: null }];
  at = 0;
  timer = setTimeout(() => { if (active) openPage(0); }, wait);
}

/** Remembers how far this page is scrolled. Without items it is not on the wall yet. */
function keepPlace() {
  if (pages[at].items) pages[at].top = scroll.scrollTop;
}

/** Models were added or removed on this computer: the same page again, without losing the place. */
function refresh() {
  if (active) keepPlace();
  for (const page of pages) page.items = null;
  if (active) openPage(at);
}

async function openPage(index) {
  // Asked for by something of the search before.
  if (!pages[index]) return;
  clearTimeout(timer);
  request?.abort();
  problem = null;
  if (index !== at) keepPlace();
  at = index;
  const page = pages[at];
  if (!page.items) {
    request = new AbortController();
    grid.loading();
    try {
      const { types, base_models, category, sort, period } = filters;
      const answer = await get("civitai/search", {
        query: words, by, type: types, base_model: base_models, category, sort, period,
        cursor: page.cursor, limit: config.settings.page_size,
      }, { signal: request.signal });
      page.items = answer.items;
      page.next = answer.next_cursor;
    } catch (err) {
      if (!isAbort(err)) showProblem(err);
      return;
    }
    if (page.next) pages[at + 1] ??= { cursor: page.next };
  }
  showPage(page);
}

function showPage(page) {
  wall = page.items;
  if (page.items.length) grid.show(page.items);
  else grid.state(nothingFound(page));
  offered = null;
  refreshCards();
  drawPagers(page.next);
  scroll.scrollTop = page.top || 0;
}

function drawPagers(next) {
  const used = pagers.some((pager) => pager.el.contains(document.activeElement));
  for (const pager of pagers) pager.update({ page: at + 1, hasNext: Boolean(next) });
  // The buttons are new: the keyboard goes on at the first card.
  if (used) grid.el.querySelector(".card-title, .btn")?.focus({ preventScroll: true });
}

function nothingFound({ next }) {
  if (next) {
    return stateBox({
      icon: "search", title: t("browse.emptyPage"), text: t("browse.emptyPageText"),
      actions: [{ label: t("page.next"), icon: "chevron-right", run: () => { openPage(at + 1); } }],
    });
  }
  const others = words ? BY.filter((value) => value !== by) : [];
  return stateBox({
    icon: "search",
    title: words ? t(`browse.empty.${by}`, { words }) : t("browse.empty"),
    text: config.settings.nsfw_mode === "hide" ? t("browse.emptyHidden") : t("browse.emptyText"),
    actions: [
      ...others.map((value) => ({ label: t(`browse.try.${value}`), run: () => searchBy(value) })),
      ...(filters.types.length || filterSet.count() ? [{ label: t("browse.clear"), run: filterSet.clear }] : []),
    ],
  });
}

function showProblem(err) {
  problem = err;
  wall = [];
  drawPagers(null);
  grid.state(problemBox(err, () => openPage(at)));
  refreshCards();
}

function problemBox(err, retry) {
  if (err.code === "rate_limited") return pauseBox(err.params.retry_after || RATE_LIMIT_WAIT, retry);
  if (err.code !== "key_needed" && err.code !== "key_rejected") return errorState(err, retry);
  return stateBox({
    icon: "key",
    role: "alert",
    title: t("browse.keyTitle"),
    text: err.code === "key_needed" ? t("browse.keyText") : errorText(err),
    actions: [
      { label: t("key.enter"), icon: "key", kind: "primary", write: true, run: () => openSettings("key") },
      { label: t("retry"), icon: "refresh", run: retry },
    ],
  });
}

/** CivitAI wants a pause: count down, then go on without a click. */
function pauseBox(seconds, retry) {
  const text = h("span", {}, t("browse.pause", { n: seconds }));
  const box = stateBox({
    icon: "clock", role: "alert", title: t("browse.pauseTitle"), text,
    actions: [{ label: t("browse.pauseNow"), icon: "refresh", run: retry }],
  });
  const clock = setInterval(() => {
    if (document.hidden || !active) return;
    if (!box.isConnected) {
      clearInterval(clock);
      return;
    }
    seconds -= 1;
    text.textContent = t("browse.pause", { n: seconds });
    if (seconds <= 0) {
      clearInterval(clock);
      retry();
    }
  }, 1000);
  return box;
}

function searchBy(value) {
  by = value;
  bySwitch.set(by);
  search();
}

function searchFor(text, kind) {
  words = text;
  ctx.setSearch(words);
  bySwitch.hidden = !words;
  searchBy(kind);
}

/** Settings that change what CivitAI answers. */
const readBasis = () => JSON.stringify([config.settings.nsfw_mode, config.settings.page_size, config.has_api_key]);

// ---------------------------------------------------------------- cards and downloads

const key = (item) => item.version_id;
const entry = (item) => ({ key: key(item), item });
const isRunning = (item) => (rows.get(key(item))?.status ?? "done") !== "done";
const isFree = (item) => !item.installed_version && !blockReason(item) && !isRunning(item);
const place = (item) => ({ modelId: item.model_id, versionId: item.version_id, entryId: item.installed_ids[0] });

const cardActions = {
  open: (item) => openModel({
    ...place(item),
    list: wall.map(place),
    pages: pages[at].items && {
      has: (step) => Boolean(pages[at + step]),
      async open(step) {
        await openPage(at + step);
        if (problem) throw problem;
        return (pages[at].items || []).map(place);
      },
    },
    onClosed({ modelId }) {
      const shown = active && wall.find((other) => other.model_id === modelId);
      if (shown) grid.focus(key(shown), { scroll: true });
    },
  }),
  byAuthor: (item) => searchFor(item.creator, "user"),
  start: (item) => start([item], () => startDownload(item)),
  showDownloads: () => ctx.navigate("downloads"),
};

const stateOf = (item) => ({
  row: rows.get(key(item)), starting: starting.has(key(item)), showType: filters.types.length !== 1,
});
const asText = (item, state) => JSON.stringify([item.installed_version, item.installed_model, state]);

function drawCard(item) {
  const state = stateOf(item);
  drawn.set(key(item), asText(item, state));
  return cardProps(item, state, cardActions);
}

/** Touches only the cards whose state is another one than a moment ago. */
function refreshCards() {
  for (const item of wall) {
    const state = stateOf(item);
    const text = asText(item, state);
    if (drawn.get(key(item)) === text) continue;
    drawn.set(key(item), text);
    const patch = cardState(item, state, cardActions);
    grid.update(key(item), item.installed_version ? { ...patch, select: null } : patch);
  }
  // A chosen model that is on its way needs no tick any more.
  const chosen = selection.items().filter((item) => !item.installed_version && !isRunning(item));
  if (chosen.length < selection.size) {
    selection.clear();
    selection.add(chosen.map(entry));
  }
  const free = wall.filter(isFree);
  const text = free.map(key).join();
  if (offered === text) return;
  offered = text;
  selection.setPage(free.map(entry));
  selectAll.disabled = !free.length;
}

/** From the click until the list of downloads knows them, the cards say 等待中. */
async function start(items, send) {
  for (const item of items) starting.add(key(item));
  refreshCards();
  await send();
  await pollDownloads();
  for (const item of items) starting.delete(key(item));
  refreshCards();
}

/** The server sent a new list because a row changed its state. */
function takeRows() {
  rows = new Map(downloads.rows.filter((row) => row.kind === "download").reverse().map((row) => [row.version_id, row]));
  const installed = downloads.rows.filter((row) => row.installed_id);
  markInstalled(installed.filter((row) => row.kind === "download" && !arrived.has(row.id)));
  arrived = new Set(installed.map((row) => row.id));
}

/** The pages that are kept, and what is on the wall until the next answer. */
const allItems = () => new Set([...pages.flatMap((page) => page.items || []), ...wall]);

/** Once, when a download has ended. Later answers know it, and also when the model was deleted since. */
function markInstalled(ended) {
  const items = allItems();
  for (const row of ended) {
    for (const item of items) {
      if (item.model_id !== row.model_id) continue;
      item.installed_model = true;
      if (item.version_id !== row.version_id) continue;
      item.installed_version = true;
      item.maybe_installed = false;
      item.installed_ids = [row.installed_id];
    }
  }
}

// ---------------------------------------------------------------- the view

function createBySwitch() {
  return segmented({
    label: t("browse.by"),
    value: by,
    options: BY.map((value) => ({ value, label: t(`browse.by.${value}`) })),
    onChange: searchBy,
  });
}

function createBar() {
  const bar = createSelectionBar(selection, {
    grid,
    actions: () => [{
      label: t("browse.downloadChosen", { n: num(selection.size) }), short: t("download"), icon: "download", kind: "primary", write: true,
      run() {
        const items = selection.items();
        return start(items, () => startDownloads(items));
      },
    }],
  });
  selection.onChange(() => {
    const label = bar.querySelector(".btn-primary .btn-label");
    if (label) label.textContent = t("browse.downloadChosen", { n: num(selection.size) });
  });
  return bar;
}

function mount(root, context) {
  ctx = context;
  basis = readBasis();
  filterSet = createFilters({
    onChange({ several }) {
      ctx.setFilterCount(filterSet.count());
      search(several ? PAUSE : 0);
    },
  });
  ctx.setFilterCount(filterSet.count());
  grid = createGrid({
    key, card: drawCard, selection, selectable: (item) => !item.installed_version && !blockReason(item),
  });
  grid.el.classList.add("always-check");
  pagers = [createPager({ onPage: (page) => { openPage(page - 1); } }), createPager({ onPage: (page) => { openPage(page - 1); } })];
  bySwitch = createBySwitch();
  bySwitch.hidden = true;
  selectAll = button(t("browse.selectAll"), {
    disabled: true, onClick: () => selection.selectPage(),
  });
  scroll = h("div", { class: "scroll" }, grid.el, pagers[1].el);
  root.append(h("div", { class: "pane" },
    h("div", { class: "toolbar browse-bar" },
      h("div", { class: "browse-row" }, filterSet.typeChips, h("span", { class: "spacer" }), filterSet.menus),
      h("div", { class: "browse-row" }, selectAll, createBar(), h("span", { class: "spacer" }), bySwitch, pagers[0].el)),
    scroll));

  let list = downloads.rows;
  takeRows();
  on("downloads", () => {
    if (downloads.rows !== list) {
      list = downloads.rows;
      takeRows();
    }
    refreshCards();
    if (active && problem?.code === "unreachable" && !downloads.offline) openPage(at);
  });
  on("library", () => {
    // A finished download is no news: its row is in the same answer. Everything else is a change by hand.
    if (!downloads.rows.some((row) => row.installed_id && !arrived.has(row.id))) refresh();
  });
  on("favorite", ({ id, model_id, favorite }) => {
    for (const item of allItems()) {
      // Some models of 模型庫 are known by the id of the file only.
      if (item.model_id !== model_id && !item.installed_ids.includes(id)) continue;
      item.favorite = favorite;
      grid.update(key(item), { favorite });
    }
  });
  on("config", () => {
    if (config.access === "login") return;
    const next = readBasis();
    if (next === basis && !problem?.code.startsWith("key_")) return;
    basis = next;
    search();
  });
}

export default {
  mount,
  activate({ query, by: kind = "name" }) {
    active = true;
    filterSet.load().catch(showError);
    if (query !== undefined && BY.includes(kind)) {
      // Taken over once: the address must not bring the old search back later.
      setAddress("#browse");
      searchFor(query, kind);
    } else if (problem?.code === "rate_limited" || pages[at].items) refreshCards();
    else openPage(at);
  },
  deactivate() {
    keepPlace();
    active = false;
    request?.abort();
  },
  onSearch(text, { submitted }) {
    words = text;
    bySwitch.hidden = !words;
    if (!words) {
      by = "name";
      bySwitch.set(by);
    }
    search(submitted ? 0 : PAUSE);
  },
  filterPanel: () => [
    h("div", { class: "field" }, h("span", { class: "field-label" }, t("browse.by")), createBySwitch()),
    ...filterSet.panel(),
    button(t("browse.clear"), { onClick() { ctx.closeFilter(); filterSet.clear(); } }),
  ],
};
