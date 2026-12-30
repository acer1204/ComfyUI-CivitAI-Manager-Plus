// 收藏: installed favourites go into the workflow, the others are one click away from being installed.
//
// Address: #favorites?show=installed|missing&search=…&page=2
// A favourite that was just removed stays on the page with an empty heart until the list is opened again.

import { downloads, openModel, sendLoras, showError, startDownload, startDownloads, toggleFavorite } from "../actions.js";
import { get } from "../api.js";
import { config, typeLabel } from "../config.js";
import { h } from "../dom.js";
import { cardButton, cardStatus } from "../downloads/state.js";
import { num, t } from "../i18n.js";
import "../i18n/library.js";
import { modelOnCivitai, saveElsewhere } from "../items.js";
import { on } from "../store.js";
import { segmented } from "../ui/chips.js";
import { chooseDialog } from "../ui/dialog.js";
import { createGrid, createPager } from "../ui/grid.js";
import { createSelection, createSelectionBar } from "../ui/selection.js";
import { errorState, stateBox } from "../ui/state.js";
import { setAddress } from "../ui/steps.js";
import { toast } from "../ui/toast.js";
import { cardSize } from "./cards.js";

const SHOWS = {
  all: () => true,
  installed: (item) => item.installed.length > 0,
  missing: (item) => !item.installed.length,
};

const loraFiles = (item) => item.installed.filter((file) => file.category === "loras");
const rowOf = (item) => downloads.rows.find((row) => row.kind === "download" && row.status !== "done" && row.model_id === item.model_id);
const rowText = (item) => JSON.stringify(rowOf(item));

function createFavorites(root, ctx) {
  let state = { show: "all", search: "", page: 1 };
  let active = false;
  let items = null;
  let problem = null;
  let removed = new Set();
  // key → the row its card shows, as text
  const drawn = new Map();

  const selection = createSelection();
  const grid = createGrid({ key: (item) => item.key, card: favoriteCard, selection });
  const pager = createPager({ onPage: (page) => go({ page }) });
  // It keeps its height while the list is on its way.
  const toolbar = h("div", { class: "toolbar is-blank" });
  const bar = createSelectionBar(selection, {
    grid,
    actions: () => [
      { label: t("download"), short: t("download"), icon: "download", kind: "primary", write: true, run: downloadSelected },
      { label: t("send"), short: t("library.send.short"), icon: "send", run: sendSelected },
    ],
  });
  root.append(h("div", { class: "pane" }, toolbar, bar, h("div", { class: "scroll" }, grid.el, pager.el)));

  // ---------------------------------------------------------------- state

  function activate(params) {
    active = true;
    if (Object.keys(params).length || !items) {
      state = {
        show: Object.hasOwn(SHOWS, params.show) ? params.show : "all",
        search: params.search || "",
        page: Number.parseInt(params.page, 10) || 1,
      };
    }
    setAddress(address());
    ctx.setSearch(state.search);
    grid.setCardWidth(cardSize());
    if (items) draw();
    load();
  }

  const parameters = (next) => ({
    show: next.show, ...(next.search && { search: next.search }), ...(next.page > 1 && { page: next.page }),
  });

  const address = () => `#favorites?${new URLSearchParams(parameters(state))}`;

  function go(patch) {
    state = { ...state, page: 1, ...patch };
    ctx.navigate("favorites", parameters(state));
    grid.toTop();
  }

  async function load() {
    if (!items) grid.loading();
    problem = null;
    try {
      ({ items } = await get("favorites"));
      // Without a CivitAI number and without a file there is nothing that could be done with it.
      items = items.filter((item) => item.model_id || item.installed.length);
      removed = new Set();
      draw();
    } catch (err) {
      if (items) return;
      problem = err;
      toolbar.replaceChildren();
      grid.state(errorState(err, load));
    }
  }

  function draw() {
    toolbar.classList.remove("is-blank");
    toolbar.replaceChildren(segmented({
      label: t("favorites.show"),
      value: state.show,
      options: Object.entries(SHOWS).map(([value, test]) => ({
        value, label: t(`favorites.${value}`, { n: num(items.filter(test).length) }),
      })),
      onChange: (show) => go({ show }),
    }));
    const words = state.search.toLowerCase().split(/\s+/);
    const found = items.filter(SHOWS[state.show]).filter((item) => {
      const text = [item.name, item.creator, item.base_model, typeLabel(item.type)].join(" ").toLowerCase();
      return words.every((word) => text.includes(word));
    });
    const size = config.settings.page_size;
    const pages = Math.max(1, Math.ceil(found.length / size));
    const page = Math.min(state.page, pages);
    if (found.length) grid.show(found.slice((page - 1) * size, page * size));
    else grid.state(emptyState());
    pager.update({ page, pages, total: found.length });
  }

  function emptyState() {
    if (state.search) {
      return stateBox({
        icon: "search", title: t("library.empty.filtered"), text: t("library.empty.filteredText"),
        actions: [{ label: t("search.clear"), icon: "close", run: () => { ctx.setSearch(""); go({ search: "" }); } }],
      });
    }
    if (items.length) return stateBox({ icon: "heart", title: t(`favorites.none.${state.show}`) });
    return stateBox({
      icon: "heart", title: t("favorites.empty"), text: t("favorites.emptyText"),
      actions: [
        { label: t("tab.browse"), icon: "globe", kind: "primary", run: () => ctx.navigate("browse") },
        { label: t("tab.library"), icon: "library", run: () => ctx.navigate("library") },
      ],
    });
  }

  // ---------------------------------------------------------------- one favourite

  function favoriteCard(item) {
    drawn.set(item.key, rowText(item));
    const { preview, thumb_url: thumb } = item;
    return {
      title: item.name,
      facts: [item.type && typeLabel(item.type), item.creator],
      picture: preview ? { url: preview.url, fullUrl: preview.full_url, type: preview.type, level: item.nsfw_level }
        : thumb && { url: thumb, type: "image", level: item.nsfw_level },
      badges: item.base_model ? [{ text: item.base_model }] : [],
      ...progress(item),
      favorite: !removed.has(item.key),
      onFavorite: () => toggle(item),
      menu: () => favoriteMenu(item),
      onOpen: () => open(item),
    };
  }

  /** The parts of a card that a download changes. */
  const progress = (item) => ({ main: mainAction(item), status: cardStatus(rowOf(item)) });

  function mainAction(item) {
    if (loraFiles(item).length) return { label: t("library.card.send"), short: t("library.send.short"), icon: "send", title: t("send"), run: () => send(item) };
    if (item.installed.length) return { label: t("installed"), icon: "check", kind: "ok", run: () => open(item) };
    return cardButton(rowOf(item), () => ctx.navigate("downloads"))
      || { label: t("download"), icon: "download", kind: "primary", write: true, run: () => startDownload(item) };
  }

  function favoriteMenu(item) {
    const [file] = item.installed;
    return [
      loraFiles(item).length > 0 && { label: t("send.replace"), icon: "send", run: () => send(item, "replace") },
      file ? {
        label: t("library.open.library"), icon: "library",
        run: () => ctx.navigate("library", { category: file.category, search: file.name }),
      } : saveElsewhere(item.model_id),
      item.model_id && modelOnCivitai(item.model_id),
    ];
  }

  function open(item) {
    openModel({ modelId: item.model_id, entryId: item.installed[0]?.id });
  }

  async function send(item, mode) {
    const files = loraFiles(item);
    const id = files.length === 1 ? files[0].id : await chooseDialog({
      title: t("favorites.which"), options: files.map((file) => ({ label: file.name, value: file.id })),
    });
    if (!id) return;
    try {
      const { model } = await get(`models/${id}`);
      if (model.offline) toast(t("drive.offlineReason"), { kind: "info" });
      else await sendLoras([model], { mode });
    } catch (err) {
      showError(err);
    }
  }

  function toggle(item) {
    const favorite = !removed.has(item.key);
    const [file] = item.installed;
    return toggleFavorite(item.model_id ? { ...item, favorite } : { id: file.id, file_name: file.name, model_id: null, favorite });
  }

  // ---------------------------------------------------------------- several

  async function downloadSelected() {
    const missing = selection.items().filter((item) => !item.installed.length);
    if (!missing.length) {
      toast(t("favorites.allInstalled"), { kind: "info" });
      return;
    }
    if (await startDownloads(missing)) selection.clear();
  }

  async function sendSelected() {
    const files = selection.items().flatMap((item) => loraFiles(item).slice(0, 1).map(({ id }) => ({ id, title: item.name })));
    if (files.length) await sendLoras(files);
    else toast(t("favorites.noLora"), { kind: "info" });
  }

  // ---------------------------------------------------------------- what happens elsewhere

  on("favorite", ({ id, model_id: modelId, favorite }) => {
    const item = items?.find((other) => (modelId ? other.model_id === modelId : other.installed.some((file) => file.id === id)));
    if (!item) return;
    if (favorite) removed.delete(item.key);
    else removed.add(item.key);
    grid.update(item.key, { favorite });
  });
  on("downloads", ({ offline }) => {
    if (!active) return;
    if (problem?.code === "unreachable" && !offline) load();
    // Only the cards whose row is another one than a moment ago: a new button would lose the focus and the click.
    for (const item of items || []) {
      const text = rowText(item);
      if (drawn.get(item.key) === text) continue;
      drawn.set(item.key, text);
      grid.update(item.key, progress(item));
    }
  });
  on("library", () => { if (active) load(); });

  return {
    activate,
    deactivate() { active = false; },
    onSearch(search) {
      state = { ...state, search, page: 1 };
      setAddress(address());
      if (items) draw();
    },
  };
}

let favorites = null;

export default {
  mount(root, ctx) { favorites = createFavorites(root, ctx); },
  activate: (params) => favorites.activate(params),
  deactivate: () => favorites.deactivate(),
  onSearch: (text) => favorites.onSearch(text),
};
