// 找重複檔案: groups of files with the same content. One click keeps one file and offers the others for deletion.
//
// createDuplicates({open(card), close(), running(), compare(category)}) → {el, load(category), compare(category)}
//   load shows what is known, compare reads the files first

import { get, isAbort } from "../api.js";
import { h } from "../dom.js";
import { bytes, num, t } from "../i18n.js";
import { on } from "../store.js";
import { button } from "../ui/button.js";
import { createCard } from "../ui/card.js";
import { errorState, stateBox } from "../ui/state.js";
import { modelCard } from "./cards.js";
import { deleteModels, placeNames } from "./files.js";

export function createDuplicates({ open, close, running, compare: compareFiles }) {
  const title = h("h2", {});
  const list = h("div", { class: "duplicates-list" });
  const el = h("div", { class: "duplicates" },
    h("header", { class: "duplicates-head" },
      button(t("library.duplicates.back"), { icon: "chevron-left", onClick: close }), title,
      button(t("library.duplicates.again"), { icon: "refresh", kind: "quiet", write: true, onClick: () => compare(shown) })),
    list);
  // [{card, view}] of the cards on the screen
  let drawn = [];
  let request = null;
  let shown = "";
  let comparing = false;

  async function compare(category) {
    comparing = true;
    await compareFiles(category);
    comparing = false;
    if (category === shown) await load(category);
  }

  async function load(category) {
    shown = category;
    request?.abort();
    request = new AbortController();
    try {
      show((await get("duplicates", { category }, { signal: request.signal })).groups);
    } catch (err) {
      if (isAbort(err)) return;
      title.textContent = t("library.duplicates.title");
      list.replaceChildren(errorState(err, () => load(category)));
    }
  }

  function show(groups) {
    const spare = groups.reduce((sum, group) => sum + group.size * (group.items.length - 1), 0);
    title.textContent = groups.length
      ? t("library.duplicates.summary", { n: num(groups.length), size: bytes(spare) }) : t("library.duplicates.title");
    drawn = [];
    list.replaceChildren(...(groups.length ? groups.map(drawGroup) : [emptyState()]));
  }

  function emptyState() {
    if (comparing || running()) {
      return stateBox({ icon: "duplicates", title: t("library.duplicates.working"), text: t("library.duplicates.workingText") });
    }
    return stateBox({ icon: "check", title: t("library.duplicates.none"), text: t("library.duplicates.noneText") });
  }

  function drawGroup({ size, items }) {
    const placeOf = placeNames(shown, items);
    const views = items.map((card) => createCard({
      ...modelCard(card, { open: () => open(card) }),
      title: card.name,
      facts: [placeOf(card) || t("folder.top")],
      status: null,
      badges: [
        card.has_notes && { text: t("library.duplicates.notes"), kind: "lilac" },
        card.linked && { text: t("library.duplicates.linked") },
      ].filter(Boolean),
      main: {
        label: t("library.duplicates.keep"), icon: "check", write: true,
        run: () => deleteModels(items.filter((other) => other !== card), { keep: card }),
      },
    }));
    drawn.push(...views.map((view, i) => ({ card: items[i], view })));
    return h("section", {}, h("h3", {}, t("library.duplicates.group", { n: num(items.length), size: bytes(size) })),
      h("div", { class: "grid" }, views.map((view) => view.el)));
  }

  on("favorite", ({ id, model_id: modelId, favorite }) => {
    for (const { card, view } of drawn) {
      if (card.id !== id && !(modelId && card.model_id === modelId)) continue;
      card.favorite = favorite;
      view.update({ favorite });
    }
  });

  return { el, load, compare };
}
