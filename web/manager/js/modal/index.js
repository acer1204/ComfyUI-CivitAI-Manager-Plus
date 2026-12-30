// The model window: one layer whose content changes when the next model is shown.
//
// openModel({modelId, versionId, entryId, list, pages, tab, onClosed})
//   entryId              an installed model, the id of its card. Give the modelId and versionId of the card as well when
//                        it has them: then everything is asked for at once and the window is ready sooner.
//   modelId, versionId   a model on CivitAI. Without a versionId: the installed version, else the newest one.
//   list                 the neighbours in the order of the page: [{modelId, versionId, entryId}, …], this model included
//   pages                {has(step), open(step) → Promise<list>}: the page before (-1) and after (1) that one
//   tab                  "images" | "about" | "versions" | "file"; without it the window chooses
//   onClosed({modelId, versionId, entryId})   the model that was shown last

import { downloads, showError } from "../actions.js";
import { h, setAria } from "../dom.js";
import { t } from "../i18n.js";
import "../i18n/modal.js";
import { emit, on } from "../store.js";
import { openLayer } from "../ui/layers.js";
import { errorState } from "../ui/state.js";
import { createAbout } from "./about.js";
import { createFile } from "./file.js";
import { createHeader } from "./header.js";
import { createImages } from "./images.js";
import { createModel } from "./model.js";
import { createVersions } from "./versions.js";

let current = null;

export function openModel({ list = [], pages = null, tab = null, onClosed = null, ...target }) {
  current ??= createWindow();
  current.show(target, { list, pages, tab, onClosed });
}

/**
 * What the parts of the window share:
 *   model            what is known about the shown model, see model.js
 *   revealed         one blurred picture was uncovered, so all are until the window closes
 *   tab, openTab(name)
 *   reaches(step), go(step)        is there a previous (-1) or next (1) model, and show it
 *   restart(target)  show another model in the same place of the page
 *   changed(card)    the file of the model was edited: show it, and let the library load again later
 *   saveEdits()      → Promise<boolean>: what was typed is on the server
 *   update(), close()
 */
function createWindow() {
  const win = {
    model: null, revealed: false, tab: "images", openTab, reaches, go, restart, changed, update,
    saveEdits: () => tabs.file.save(), close: () => layer.close(),
  };
  let list = [];
  let place = -1;
  let pages = null;
  let onClosed = null;
  let turning = false;
  let closed = false;
  // The user chose a tab himself: it stays when the next model comes.
  let chosen = false;
  // The window has chosen the first tab of this model.
  let opened = false;
  // Categories whose cards show something that was edited here.
  const edited = new Set();
  let rows = "";

  const header = createHeader(win);
  const tabs = { images: createImages(win), about: createAbout(win), versions: createVersions(win), file: createFile(win) };
  const body = h("div", { class: "model-body", role: "tabpanel" });
  const el = h("div", { class: "dialog dialog-l model", role: "dialog", tabindex: -1, aria: { modal: "true", label: t("model.window") } },
    header.el, body);
  const layer = openLayer(el, { onClose });
  const offs = [
    on("downloads", followDownloads),
    on("config", update),
    on("library", followFiles),
    on("favorite", ({ id, model_id: modelId, favorite }) => {
      if (win.model.setFavorite(id, modelId, favorite)) update();
    }),
  ];
  document.addEventListener("keydown", onKey);

  function show(target, options) {
    if (win.model) leave();
    list = options.list.map((item) => ({ ...item }));
    place = list.findIndex((item) => isSame(item, target));
    ({ pages, onClosed } = options);
    chosen = Boolean(options.tab);
    if (options.tab) win.tab = options.tab;
    start(target);
  }

  function restart(target) {
    leave();
    start(target);
  }

  function start(target) {
    const model = createModel(target, () => win.model === model && update());
    win.model = model;
    opened = chosen;
    if (!chosen) win.tab = "images";
    rows = rowsOf(model);
    model.load();
    update();
  }

  /** Everything that must not get lost when the shown model goes away. */
  function leave() {
    win.model.stop();
    tabs.file.leave();
    tabs.images.leave();
    for (const category of edited) emit("library", { category });
    edited.clear();
  }

  function onClose() {
    closed = true;
    current = null;
    document.removeEventListener("keydown", onKey);
    for (const off of offs) off();
    leave();
    const { modelId, versionId, entryId } = win.model;
    onClosed?.({ modelId, versionId, entryId });
  }

  // -------------------------------------------------------------- drawing

  function update() {
    const { model } = win;
    if (!opened) chooseTab(model);
    setAria(el, { label: model.info?.name || model.card?.title || t("model.window") });
    header.update();
    const failed = !model.card && !model.info && (model.errors.info || model.errors.card);
    if (failed) {
      body.replaceChildren(errorState(failed, () => model.load()));
      return;
    }
    const tab = tabs[win.tab];
    tab.update();
    if (body.firstChild === tab.el) return;
    body.replaceChildren(tab.el);
    body.scrollTop = 0;
  }

  /** The pictures come first, without pictures the description, and for a file CivitAI does not know its own page. */
  function chooseTab({ modelId, card, info, pictures }) {
    const local = card && !modelId;
    if (!local && !(info && pictures)) return;
    opened = true;
    if (local) win.tab = "file";
    else if (!pictures.images.length && info.description_html) win.tab = "about";
  }

  function openTab(name) {
    chosen = true;
    win.tab = name;
    update();
  }

  function changed(card) {
    // A late answer: the window shows another model by now, or it is closed.
    if (closed || card.id !== win.model.entryId) {
      emit("library", { category: card.category });
      return;
    }
    edited.add(card.category);
    win.model.setCard(card);
    update();
  }

  // -------------------------------------------------------------- neighbours

  function reaches(step) {
    return place >= 0 && (Boolean(list[place + step]) || Boolean(pages?.has(step)));
  }

  async function go(step) {
    if (!reaches(step) || turning) return;
    if (!list[place + step]) {
      const { model } = win;
      turning = true;
      try {
        const found = await pages.open(step);
        // Closed, or another model was opened meanwhile.
        if (closed || win.model !== model || !found.length) return;
        list = found;
        place = step > 0 ? -1 : list.length;
      } catch (err) {
        showError(err);
        return;
      } finally {
        turning = false;
      }
    }
    place += step;
    restart(list[place]);
  }

  // -------------------------------------------------------------- from outside

  /** A download or a repair run of this model came a step further. */
  function followDownloads() {
    const now = rowsOf(win.model);
    if (now !== rows) {
      rows = now;
      win.model.reload();
    }
    update();
  }

  /** Files were changed. A renamed or moved one has a new id. */
  function followFiles({ moved = [] }) {
    const ids = new Map(moved.map((item) => [item.old_id, item.id]));
    for (const item of [win.model, ...list]) if (ids.has(item.entryId)) item.entryId = ids.get(item.entryId);
    win.model.reload();
  }

  function onKey(event) {
    if (event.defaultPrevented || event.isComposing || event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
    if (win.tab === "images") tabs.images.onKey(event);
  }

  return { show };
}

const isSame = (a, b) => (b.entryId ? a.entryId === b.entryId : a.versionId === b.versionId && a.modelId === b.modelId);

const rowsOf = ({ modelId }) => JSON.stringify(downloads.rows.filter((row) => modelId && row.model_id === modelId)
  .map((row) => [row.id, row.status, row.phase === "examples", row.installed_id]));
