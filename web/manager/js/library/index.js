// 模型庫: the installed models of one category.
//
// Address: #library with the parameters of state.js, for example
//   #library?category=loras&search=detail · #library?category=loras&updates=1 · #library?view=duplicates
// #library alone shows what was open before. Sort order, card size and the last category are kept in the browser.

import { downloads, openModel, sendLoras, showError, startDownloads, startRepair } from "../actions.js";
import { get, isAbort, post } from "../api.js";
import { canWrite, categoryLabel, config } from "../config.js";
import { h, icon } from "../dom.js";
import { num, t } from "../i18n.js";
import "../i18n/library.js";
import { copyWords, replaceLoras } from "../items.js";
import { emit, on, ui } from "../store.js";
import { button } from "../ui/button.js";
import { segmented } from "../ui/chips.js";
import { createGrid, createPager, skeleton } from "../ui/grid.js";
import { moreButton } from "../ui/menu.js";
import { createSelection, createSelectionBar } from "../ui/selection.js";
import { slider } from "../ui/slider.js";
import { errorState, stateBox } from "../ui/state.js";
import { leaveTo, setAddress } from "../ui/steps.js";
import { toast } from "../ui/toast.js";
import { CARD_SIZES, cardSize, examplesLine, modelCard, modelMenu, saveCardSize } from "./cards.js";
import { editTags, setBaseModel } from "./data.js";
import { createDuplicates } from "./duplicates.js";
import { deleteModels, moveModels } from "./files.js";
import { createFilterPanel } from "./filter.js";
import { createFolders, levelName } from "./folders.js";
import { createJobs } from "./jobs.js";
import { report } from "./report.js";
import { countFilters, filtersOf, FLAGS, GROUPINGS, isBelow, NO_FILTERS, readState, writeState } from "./state.js";

const MAIN_CATEGORIES = ["loras", "checkpoints", "embeddings"];
const SORTS = [
  ["published", "desc"], ["published", "asc"], ["added", "desc"], ["added", "asc"], ["title", "asc"], ["title", "desc"],
  ["name", "asc"], ["size", "desc"], ["size", "asc"],
];
const SCAN_PAUSE = 1000;
const REPAIR_PAUSE = 3000;

function createLibrary(root, ctx) {
  let state = null;
  let active = false;
  // The last answer of GET models; null until there is one, and after an error.
  let answer = null;
  let problem = null;
  let request = null;
  let loud = false;
  let timer = 0;
  let loadedAt = 0;
  let unfinished = 0;
  let repairing = false;
  let filterPanel = null;
  // id → the card that is drawn; its fields follow hearts and example images.
  const cards = new Map();

  const currentSort = () => ui.get("library.sort", SORTS[0].join("."));

  // ---------------------------------------------------------------- parts

  const selection = createSelection();
  const grid = createGrid({
    key: (card) => card.id,
    selection,
    card(card) {
      cards.set(card.id, card);
      return modelCard(card, {
        open: () => open(card),
        menu: () => (selection.has(card.id) ? selectionMenu(true) : modelMenu(card)),
      });
    },
  });
  grid.setCardWidth(cardSize());
  const pager = createPager({ onPage: (page) => go({ page }) });
  const jobs = createJobs({
    show: (patch) => leaveTo(address({ ...state, page: 1, view: "", folder: "", search: "", ...NO_FILTERS, ...patch })),
    onEnd: refresh,
  });
  const folders = createFolders({
    // Without a chosen folder the models stay the same, and so does the place in them.
    onGroup: (by) => go({ by, folder: "", view: state.view, page: state.folder ? 1 : state.page }),
    onSelect: (folder) => go({ folder }),
    // An author or a kind is no place on the disk. 重新整理 completes its models too.
    menu: (folder) => (folder && state.by !== "folder" ? [] : [
      { label: t("repair"), icon: "images", write: true, run: () => startRepair({ category: state.category, folder }) },
      { label: t("library.updates.check"), icon: "update", write: true, run: () => jobs.checkUpdates({ category: state.category, folder }) },
    ]),
    onRenamed(from, to) {
      if (isBelow(state.folder, from)) go({ folder: to + state.folder.slice(from.length) });
    },
    onRemoved(folder) {
      if (isBelow(state.folder, folder)) go({ folder: folder.split("/").slice(0, -1).join("/") });
    },
  });
  const duplicates = createDuplicates({
    open: (card) => openModel(place(card)),
    close: () => go({}),
    running: () => jobs.running("duplicates"),
    compare: jobs.compareFiles,
  });

  const folderButton = button("", { icon: "folder", class: "library-folder", onClick: () => folders.openSheet(folderButton) });
  const keys = config.categories.map((category) => category.key);
  const option = (key) => ({ value: key, label: categoryLabel(key) });
  const category = segmented({
    label: t("category"),
    options: MAIN_CATEGORIES.map(option),
    more: { label: t("more"), options: keys.filter((key) => !MAIN_CATEGORIES.includes(key)).map(option) },
    onChange: openCategory,
  });
  const categoryButton = moreButton(() => [...new Set([...MAIN_CATEGORIES, ...keys])].map((key) => ({
    label: categoryLabel(key), checked: key === state.category, run: () => openCategory(key),
  })), { label: t("category"), icon: "library", kind: "plain", iconOnly: false, class: "library-kind" });
  const sortButton = moreButton(() => SORTS.map(([sort, order]) => ({
    label: t(`library.sort.${sort}.${order}`), checked: `${sort}.${order}` === currentSort(), run: () => setSort(`${sort}.${order}`),
  })), { label: t("library.sort"), icon: "sort", kind: "plain", iconOnly: false, class: "library-sort" });
  const size = slider({ label: t("library.card.size"), ...CARD_SIZES, value: cardSize(), onInput: grid.setCardWidth, onChange: saveCardSize });
  const refreshButton = button(t("library.refresh"), {
    icon: "refresh", write: true, class: "library-refresh", title: t("library.refresh.hint"), onClick: () => jobs.renew(state.category),
  });
  const more = moreButton(() => [
    { label: t("library.updates.check"), icon: "update", write: true, run: () => jobs.checkUpdates({ category: state.category }) },
    { label: t("library.duplicates.find"), icon: "duplicates", write: true, run: findDuplicates },
  ], { kind: "plain", iconOnly: false, class: "library-more" });
  const banner = h("div", { class: "banner", hidden: true });
  const count = h("span", { class: "muted", aria: { live: "polite" } });
  const conditions = h("div", { class: "conditions", hidden: true });
  const scroll = h("div", { class: "scroll" });
  const bar = createSelectionBar(selection, {
    grid, actions: selectionActions, menu: () => selectionMenu(false), onSelectAll: selectAll, total: () => answer?.total || 0,
  });
  root.append(folders.el, h("div", { class: "pane library" },
    h("div", { class: "toolbar" }, folderButton, category, categoryButton, sortButton, size, h("div", { class: "spacer" }), refreshButton, more),
    jobs.el, banner, conditions, bar, scroll));
  showSort();

  // ---------------------------------------------------------------- state and address

  const address = (of = state) => `#library?${new URLSearchParams(writeState(of))}`;

  /** Another place in the library; the back button returns from it. Everything that is not named starts anew. */
  function go(patch) {
    ctx.navigate("library", writeState({ ...state, page: 1, view: "", ...patch }));
  }

  function activate(params) {
    active = true;
    const next = state && !Object.keys(params).length ? state : readState(params);
    if (!keys.includes(next.category)) next.category = ui.get("library.category", keys[0]);
    if (!next.by) next.by = GROUPINGS.find((by) => by === ui.get("library.by")) || GROUPINGS[0];
    const same = state !== null && JSON.stringify(state) === JSON.stringify(next);
    apply(next);
    setAddress(address());
    ctx.setSearch(state.search);
    jobs.resume();
    followDownloads(downloads);
    if (same && (answer || state.view)) refresh();
    else load();
  }

  function apply(next) {
    const before = state;
    state = next;
    if (before?.category !== state.category) {
      ui.set("library.category", state.category);
      category.set(state.category);
      categoryButton.querySelector(".btn-label").textContent = categoryLabel(state.category);
      if (before) selection.clear();
      answer = null;
    }
    if (before?.by !== state.by) ui.set("library.by", state.by);
    // Duplicates are looked for in the whole category.
    const folder = state.view ? "" : state.folder;
    folders.show(state.category, state.by, folder);
    const levels = folder.split("/");
    folderButton.querySelector(".btn-label").textContent =
      levelName(state.by, levels.at(-1), levels.length) || t("library.folder.all", { name: categoryLabel(state.category) });
    sortButton.hidden = size.hidden = Boolean(state.view);
    ctx.setFilterCount(countFilters(state));
    if (filterPanel?.el.isConnected) filterPanel.refresh();
    scroll.replaceChildren(...(state.view ? [duplicates.el] : [grid.el, pager.el]));
    if (state.view) selection.clear();
    drawConditions();
    drawBanner();
  }

  function openCategory(key) {
    go({ ...NO_FILTERS, category: key, folder: "" });
  }

  function setSort(value) {
    ui.set("library.sort", value);
    showSort();
    startAgain({});
  }

  function showSort() {
    sortButton.querySelector(".btn-label").textContent = t(`library.sort.${currentSort()}`);
  }

  /** From the first page, in the same place of the browser's history: while typing, and for another order. */
  function startAgain(patch) {
    apply({ ...state, page: 1, view: "", ...patch });
    setAddress(address());
    load();
  }

  // ---------------------------------------------------------------- loading

  async function load() {
    if (state.view) {
      clearTimeout(timer);
      await duplicates.load(state.category);
      return;
    }
    loud = true;
    problem = null;
    grid.loading();
    await ask();
    grid.toTop();
  }

  /** The same place with fresh data: nothing fades and nothing jumps. */
  function refresh() {
    if (!active) return;
    folders.load();
    if (state.view) duplicates.load(state.category);
    else if (!loud) ask();
  }

  async function ask() {
    try {
      show(await getPage(state.page));
      if (!loud) dropGone();
    } catch (err) {
      if (isAbort(err)) return;
      // An old page is better than none; the header says that ComfyUI does not answer.
      if (loud || !answer) showProblem(err);
    }
    loud = false;
  }

  function getPage(page) {
    const [sort, order] = currentSort().split(".");
    return newest("models", { ...filtersOf(state), sort, order, page });
  }

  /** One question at a time: a newer one ends the older. */
  async function newest(path, params) {
    request?.abort();
    clearTimeout(timer);
    const mine = new AbortController();
    request = mine;
    try {
      return await get(path, params, { signal: mine.signal });
    } finally {
      if (request === mine) request = null;
    }
  }

  /**
   * New data for the cards on the screen, where they are: 補齊 gives models a date, and in the usual order they would
   * jump away. The next load() puts them where they belong.
   */
  async function renew() {
    if (!active || request || state.view) return;
    if (!answer?.items.length) {
      refresh();
      return;
    }
    try {
      const found = await newest("models/cards", { category: state.category, id: answer.items.map((card) => card.id) });
      show({ ...answer, ...found });
      if (state.by !== "folder") folders.load(); // the new data may name another author or kind
    } catch {
      // The next refresh tries again.
    }
  }

  /** A heart, or example images that arrive: the card stays and only the part changes. */
  function change(card, fields) {
    if (Object.keys(fields).every((name) => JSON.stringify(card[name]) === JSON.stringify(fields[name]))) return;
    Object.assign(card, fields);
    grid.update(card.id, { status: examplesLine(card), favorite: card.favorite });
  }

  function show(found) {
    const scanned = answer?.scanning && !found.scanning;
    answer = found;
    problem = null;
    loadedAt = Date.now();
    if (found.page !== state.page) {
      state = { ...state, page: found.page };
      setAddress(address());
    }
    // The grid keeps a card when its data is what it was drawn with. What changed in place since then is set right here.
    for (const { id, examples, favorite } of found.items) if (cards.has(id)) change(cards.get(id), { examples, favorite });
    if (found.items.length) grid.show(found.items);
    else if (found.scanning) grid.state(skeleton());
    else grid.state(emptyState());
    const shown = new Set(found.items.map((card) => card.id));
    for (const id of cards.keys()) if (!shown.has(id)) cards.delete(id);
    pager.update(found);
    count.textContent = t("library.conditions.count", { n: num(found.total) });
    drawBanner();
    if (scanned) folders.load();
    if (found.scanning) {
      jobs.resume();
      timer = setTimeout(refresh, SCAN_PAUSE);
    }
  }

  /** A model that was deleted elsewhere is not chosen any more. */
  async function dropGone() {
    const { category: asked } = state;
    if (answer.scanning || !selection.offPage()) return;
    try {
      const present = new Set((await get("models/ids", { category: asked })).ids);
      if (state.category !== asked) return;
      for (const id of selection.keys()) if (!present.has(id)) selection.toggle(id);
    } catch {
      // The next refresh tries again.
    }
  }

  function showProblem(err) {
    problem = err;
    answer = null;
    cards.clear();
    grid.state(errorState(err, load));
    pager.update({ page: 1, pages: 1 });
  }

  function emptyState() {
    if (state.search || countFilters(state)) {
      return stateBox({
        icon: "search", title: t("library.empty.filtered"), text: t("library.empty.filteredText"),
        actions: [{ label: t("library.empty.clear"), icon: "close", run: clearConditions }],
      });
    }
    const name = categoryLabel(state.category);
    if (state.folder) {
      const onDisk = state.by === "folder";
      return stateBox({
        icon: "folder", title: t(onDisk ? "library.empty.folder" : "library.empty.group"), text: onDisk && t("library.empty.folderText"),
        actions: [{ label: t("library.empty.showAll", { name }), run: () => go({ folder: "" }) }],
      });
    }
    const { roots } = config.categories.find((item) => item.key === state.category);
    return stateBox({
      icon: "download", title: t("library.empty.library", { name }), text: t("library.empty.libraryText", { path: roots[0]?.path || "" }),
      actions: [
        { label: t("tab.browse"), icon: "globe", kind: "primary", run: () => ctx.navigate("browse") },
        { label: t("library.refresh"), icon: "refresh", write: true, run: () => jobs.renew(state.category) },
      ],
    });
  }

  // ---------------------------------------------------------------- lines above the cards

  function clearConditions() {
    ctx.setSearch("");
    go({ search: "", ...NO_FILTERS });
  }

  function drawConditions() {
    const { base_models: bases, tags } = state;
    const items = [
      ...FLAGS.filter((name) => state[name]).map((name) => [t(`library.filter.${name}`), { [name]: false }]),
      ...bases.map((name) => [name, { base_models: bases.filter((other) => other !== name) }]),
      ...tags.map((name) => [name, { tags: tags.filter((other) => other !== name) }]),
    ];
    conditions.hidden = Boolean(state.view) || (!items.length && !state.search);
    if (conditions.hidden) return;
    const focused = conditions.contains(document.activeElement);
    conditions.replaceChildren(
      count,
      ...items.map(([label, patch]) => h("button", {
        class: "chip", type: "button", title: t("removeItem", { name: label }), aria: { pressed: "true" }, on: { click: () => go(patch) },
      }, h("span", { class: "chip-label" }, label), icon("close"))),
      button(t("library.empty.clear"), { kind: "quiet", onClick: clearConditions }));
    if (focused) conditions.querySelector("button").focus();
  }

  /** Models that ComfyUI-Lora-Manager has left, else files without data that nobody has asked CivitAI about.
      ✕ hides the line until there are more of them. */
  function drawBanner() {
    const lines = [["to_import", "library.banner.older"], ["unmatched", "library.banner.text"]].map(([choice, text]) => {
      const key = `library.seen.${choice === "unmatched" ? "" : `${choice}.`}${state.category}`;
      const n = answer?.[choice] || 0;
      if (answer && n < ui.get(key, 0)) ui.set(key, n);
      return { choice, text, key, n, isNew: n > ui.get(key, 0) };
    });
    const line = lines.find(({ isNew }) => isNew);
    banner.hidden = Boolean(state.view) || !canWrite() || repairing || !line;
    if (banner.hidden) return;
    banner.replaceChildren(icon("images"), h("span", {}, t(line.text, { n: num(line.n) })),
      button(t("repair"), { kind: "primary", write: true, onClick: () => startRepair({ category: state.category, [line.choice]: true }) }),
      button(t("library.banner.hide"), {
        kind: "quiet", icon: "close", iconOnly: true,
        onClick() {
          ui.set(line.key, line.n);
          drawBanner();
        },
      }));
  }

  // ---------------------------------------------------------------- one model, several models

  const place = (card) => ({ modelId: card.model_id, versionId: card.version_id, entryId: card.id });

  function open(card) {
    const from = location.hash;
    // While another category is on its way, the cards of the one before are still there.
    const items = answer?.items || [card];
    openModel({
      ...place(card),
      list: items.map(place),
      pages: answer && {
        has: (step) => answer !== null && answer.page + step >= 1 && answer.page + step <= answer.pages,
        // The wall below turns its page too, so the model is there when the window closes.
        async open(step) {
          const found = await getPage(state.page + step);
          state = { ...state, page: found.page };
          show(found);
          grid.toTop();
          return found.items.map(place);
        },
      },
      onClosed({ entryId }) {
        if (location.hash !== from) return;
        setAddress(address());
        grid.focus(entryId, { scroll: true });
      },
    });
  }

  function findDuplicates() {
    duplicates.compare(state.category);
    go({ view: "duplicates" });
  }

  async function selectAll() {
    const { category: asked } = state;
    try {
      const { ids } = await get("models/ids", filtersOf(state));
      // Another category has begun a new choice.
      if (state.category !== asked || state.view) return;
      const others = ids.filter((id) => !selection.has(id));
      selection.add(others.map((id) => ({ key: id, item: cards.get(id) || { id, category: asked } })));
    } catch (err) {
      showError(err);
    }
  }

  // Moving and deleting may go on in the background, where a new choice begins: the event "library" takes out what is gone.
  function selectionActions() {
    return [
      state.category === "loras" && {
        label: t("send"), short: t("library.send.short"), icon: "send", kind: "primary", run: () => sendLoras(selection.items()),
      },
      { label: t("repair"), short: t("library.repair.short"), icon: "images", write: true, run: () => startRepair({ ids: selection.keys() }) },
      {
        label: t("move"), short: t("library.move.short"), icon: "move", write: true,
        run() { moveModels(selection.items()); },
      },
      { label: t("favorite"), short: t("favorite"), icon: "heart", write: true, run: () => setFavorite(true) },
      {
        label: t("delete"), short: t("library.delete.short"), icon: "trash", write: true,
        run() { deleteModels(selection.items()); },
      },
    ].filter(Boolean);
  }

  /** whole: also the actions of the bar, for the right click on a selected card. */
  function selectionMenu(whole) {
    const items = selection.items();
    // Models chosen with 選取全部 are known by id only: copying the words of some of them would mislead.
    const words = items.every((item) => item.trigger_words) ? [...new Set(items.flatMap((item) => item.trigger_words))] : [];
    return [
      ...(whole ? selectionActions().map(({ label, icon: name, write, run }) => ({ label, icon: name, write, run })) : []),
      "-",
      state.category === "loras" && replaceLoras(items),
      copyWords(words),
      "-",
      { label: t("library.tags.edit"), icon: "tag", write: true, run: () => editTags(items) },
      { label: t("library.base.edit"), icon: "library", write: true, run: () => setBaseModel(items) },
      { label: t("favorite.remove"), icon: "heart", write: true, run: () => setFavorite(false) },
      "-",
      { label: t("library.updates.check"), icon: "update", write: true, run: () => jobs.checkUpdates({ ids: selection.keys() }, state.category) },
      { label: t("library.update.downloadAll"), icon: "download", write: true, run: downloadUpdates },
    ];
  }

  async function setFavorite(favorite) {
    const items = selection.items();
    try {
      const { errors } = await post("models/bulk", { ids: selection.keys(), favorite });
      for (const { id, model_id: modelId = null } of items) emit("favorite", { id, model_id: modelId, favorite });
      if (errors.length) report("", errors);
      refresh();
    } catch (err) {
      showError(err);
    }
  }

  /** The server is asked which of the chosen models have an update: some are known by id only. */
  async function downloadUpdates() {
    try {
      const newer = [];
      for (let page = 1, pages = 1; page <= pages; page += 1) {
        const found = await get("models", { category: state.category, updates: true, page });
        newer.push(...found.items.filter((card) => selection.has(card.id)));
        pages = found.pages;
      }
      if (newer.length) await startDownloads(newer.map((card) => ({ model_id: card.model_id, version_id: card.update.version_id })));
      else toast(t("library.updates.noneSelected"), { kind: "info" });
    } catch (err) {
      showError(err);
    }
  }

  // ---------------------------------------------------------------- what happens elsewhere

  function followDownloads({ rows, offline }) {
    if (!active) return;
    for (const { status, version_id: version, examples } of rows) {
      if (status !== "running" || !examples) continue;
      for (const card of cards.values()) if (card.version_id === version) change(card, { examples });
    }
    const repair = rows.find((row) => row.kind === "repair" && row.status === "running" && row.count > 1);
    jobs.showRepair(repair);
    if (repairing !== Boolean(repair)) {
      repairing = Boolean(repair);
      drawBanner();
    }
    const now = rows.filter((row) => row.status === "running" || row.status === "queued").length;
    // A finished row changes its card. A run over many models tells only its number, so the cards are asked for.
    if (now < unfinished || (repair && Date.now() - loadedAt > REPAIR_PAUSE)) renew();
    unfinished = now;
    if (!offline && problem?.code === "unreachable") load();
  }
  on("downloads", followDownloads);

  on("favorite", ({ id, model_id: modelId, favorite }) => {
    for (const card of cards.values()) if (card.id === id || (modelId && card.model_id === modelId)) change(card, { favorite });
  });
  on("library", ({ category: changed, moved = [], deleted = [] }) => {
    if (changed !== state?.category) return;
    // These ids are gone.
    for (const id of [...moved.map((item) => item.old_id), ...deleted]) if (selection.has(id)) selection.toggle(id);
    refresh();
  });
  on("config", refresh);

  return {
    activate,
    deactivate() {
      active = false;
      request?.abort();
      loud = false;
      clearTimeout(timer);
    },
    onSearch: (search) => startAgain({ search }),
    filterPanel() {
      filterPanel = createFilterPanel({ state: () => state, change: go });
      return filterPanel.el;
    },
  };
}

let library = null;

export default {
  mount(root, ctx) { library = createLibrary(root, ctx); },
  activate: (params) => library.activate(params),
  deactivate: () => library.deactivate(),
  onSearch: (text) => library.onSearch(text),
  filterPanel: () => library.filterPanel(),
};
