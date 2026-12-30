// The top of the window: name, main button, heart, ⋯, versions, trigger words, tabs and the state of the example images.

import { copyText, downloadRow, sendLoras, toggleFavorite } from "../actions.js";
import { errorText } from "../api.js";
import { categoryLabel, guard, typeLabel } from "../config.js";
import { problemText } from "../downloads/state.js";
import { h, icon, setAria } from "../dom.js";
import { t } from "../i18n.js";
import { button } from "../ui/button.js";
import { moreButton, openMenu } from "../ui/menu.js";
import { countExamples, examplesStatus, progressBar } from "../ui/progress.js";
import { isAvailable, modelMenu, repairModel, saveExamples, withEdits } from "./commands.js";
import { isArriving } from "./model.js";
import { createDownloadButton, createPart } from "./parts.js";

const TABS = ["images", "about", "versions", "file"];
const VERSION_CHIPS = 3;
const WORD_CHIPS = 3;

export function createHeader(win) {
  const title = h("h2");
  const badges = h("span", { class: "model-badges" });
  const send = button(t("send"), { icon: "send", kind: "primary", class: "model-main", onClick: () => withEdits(win, (card) => sendLoras([card])) });
  const copySyntax = button(t("copy.embedding"), {
    icon: "copy", kind: "primary", class: "model-main", onClick: () => copyText(win.model.card.syntax, win.model.card.syntax),
  });
  const download = createDownloadButton({ kind: "primary", class: "model-main" });
  const heart = guard(button(t("favorite"), { icon: "heart", kind: "quiet", iconOnly: true, class: "model-heart", onClick: toggle }));
  const facts = h("span", { class: "model-facts" });
  const versions = h("div", { class: "model-chips", role: "group", aria: { label: t("model.tab.versions") } });
  const words = h("div", { class: "model-chips model-words", role: "group", aria: { label: t("word.trigger") } });
  const tabs = Object.fromEntries(TABS.map((name) => [name, h("button", {
    class: "tab", type: "button", role: "tab", on: { click: () => win.openTab(name) },
  }, t(`model.tab.${name}`))]));
  const status = h("div", { class: "model-status", role: "status" });
  const drawBadges = createPart(badges);
  const drawVersions = createPart(versions);
  const drawWords = createPart(words);
  const drawStatus = createPart(status);
  const sides = [[-1, "chevron-left", "model.previous"], [1, "chevron-right", "model.next"]].map(([step, name, label]) => ({
    step, el: button(t(label), { icon: name, iconOnly: true, kind: "quiet", class: `model-side ${name}`, onClick: () => win.go(step) }),
  }));

  const el = h("header", { class: "model-head" },
    h("div", { class: "model-title" }, title, badges,
      h("div", { class: "model-actions" }, send, copySyntax, download, heart, moreButton(() => modelMenu(win)),
        button(t("close"), { icon: "close", kind: "quiet", iconOnly: true, onClick: () => win.close() }))),
    h("div", { class: "model-line" }, facts, versions, words),
    h("div", { class: "model-bar" }, h("div", { class: "model-tabs", role: "tablist" }, Object.values(tabs)), status),
    sides.map((side) => side.el));

  function toggle() {
    const { card, info, version, pictures, favorite } = win.model;
    const first = pictures?.images?.[0];
    return toggleFavorite(card || {
      model_id: info.id, name: info.name, type: info.type, creator: info.creator, base_model: version?.base_model,
      thumb_url: first?.thumb_url, nsfw_level: first?.nsfw_level || 0, favorite,
    });
  }

  function update() {
    const { card, info, version, modelId, favorite, pictures, errors } = win.model;
    const known = Boolean(card || info);
    const installed = version ? version.installed.length > 0 : Boolean(card);
    const name = info?.name || card?.title || "";
    title.textContent = name;
    title.title = name;

    drawBadges([known, installed, info?.gone, version?.gone, card?.offline], () => known ? [
      installed ? h("span", { class: "tag tag-ok" }, t("model.local")) : h("span", { class: "tag" }, t("model.online")),
      card?.offline && h("span", { class: "tag model-tag-bad" }, t("drive.offline")),
      (info?.gone || version?.gone) && h("span", { class: "tag" }, t("model.gone")),
    ] : []);

    send.hidden = card?.category !== "loras";
    send.disabled = Boolean(card?.offline);
    send.title = card?.offline ? t("drive.offlineReason") : "";
    copySyntax.hidden = !card?.syntax || !send.hidden;
    // An installed version whose card is still on its way must not offer the download for a moment.
    download.hidden = !info || !version || !isAvailable(info, version);
    if (!download.hidden) download.show({ model_id: modelId, version_id: version.id, name });
    heart.hidden = !known;
    heart.classList.toggle("is-on", favorite);
    heart.title = favorite ? t("favorite.remove") : t("favorite.add");
    setAria(heart, { pressed: String(favorite) });

    const category = card?.category || info?.category;
    facts.textContent = [info?.creator || card?.creator, category ? categoryLabel(category) : info && typeLabel(info.type),
      card?.base_model || version?.base_model].filter(Boolean).join(" · ");
    drawVersions([win.model.versionId, info?.versions.map((item) => [item.id, item.name, item.installed.length])],
      () => info ? versionChips(info.versions, version) : []);
    const groups = (card ? card.trigger_words : version?.trained_words) || [];
    drawWords(groups, () => groups.length ? wordChips(groups) : []);

    for (const [id, tab] of Object.entries(tabs)) {
      setAria(tab, { selected: String(id === win.tab) });
      tab.hidden = Boolean(card) && !modelId && id !== "file";
    }
    tabs.images.textContent = countLabel(pictures);
    const examples = pictures?.examples ?? version?.examples;
    const row = version && downloadRow(version.id);
    drawStatus([examples, Boolean(card), modelId, pictures?.images?.length, errors.pictures?.code, row?.status, row?.error],
      () => statusLine(examples, row));
    for (const side of sides) side.el.hidden = !win.reaches(side.step);
  }

  function versionChips(all, shown) {
    const rank = (item) => (item === shown ? 2 : Number(item.installed.length > 0));
    const chosen = new Set([...all].sort((a, b) => rank(b) - rank(a)).slice(0, VERSION_CHIPS));
    const chips = all.filter((item) => chosen.has(item)).map((item) => h("button", {
      class: "chip", type: "button", title: item.name, aria: { pressed: String(item === shown) },
      on: { click: () => win.model.choose(item.id) },
    }, h("span", { class: "chip-label" }, item.installed.length ? t("model.versionInstalled", { name: item.name }) : item.name)));
    if (all.length > chosen.size) {
      chips.push(h("button", { class: "chip", type: "button", on: { click: () => win.openTab("versions") } },
        t("model.allVersions", { n: all.length })));
    }
    return chips;
  }

  function wordChips(groups) {
    const shown = groups.length > WORD_CHIPS ? WORD_CHIPS - 1 : groups.length;
    const chips = groups.slice(0, shown).map((text) => h("button", {
      class: "chip", type: "button", title: text, aria: { label: t("model.copyWord", { text }) },
      on: { click: () => copyText(text, t("word.trigger")) },
    }, icon("copy"), h("span", { class: "chip-label" }, text)));
    if (groups.length > shown) {
      const more = h("button", { class: "chip", type: "button", aria: { haspopup: "menu", expanded: "false" } },
        t("model.moreWords", { n: groups.length - shown }));
      more.addEventListener("click", () => openMenu(more, [
        { label: t("model.copyAllWords"), icon: "copy", run: () => copyText(groups.join(", "), t("word.trigger")) },
        "-",
        ...groups.slice(shown).map((text) => ({ label: text, icon: "copy", run: () => copyText(text, t("word.trigger")) })),
      ], t("word.trigger")));
      chips.push(more);
    }
    return [h("span", { class: "muted" }, t("word.trigger")), ...chips];
  }

  /** What is missing or on its way, with the button that helps. Nothing when all is well. */
  function statusLine(examples, row) {
    const { card, modelId, pictures, errors } = win.model;
    if (row?.status === "attention" && !row.installed_id) return [problem(problemText(row))];
    if (!modelId || errors.pictures) return [];
    if (!examples) {
      return card && pictures?.images.length ? [
        h("span", {}, t("model.examplesOnline")), !card.offline && help(t("model.fill"), () => repairModel(win)),
      ] : [];
    }
    if (isArriving(examples)) {
      const { text, percent } = examplesStatus(examples);
      return [h("span", {}, text), progressBar(percent, { label: text })];
    }
    const { saved, expected } = countExamples(examples);
    const missing = expected - saved;
    const again = !card?.offline && help(t("retry"), () => (card ? repairModel(win) : saveExamples(win, [win.model.versionId])));
    if (examples.error?.code === "disk_full") return [problem(t("examples.paused"))];
    if (missing > 0) return [problem(t("model.examplesMissing", { n: missing })), again];
    if (examples.state === "partial") return [problem(errorText(examples.error)), again];
    return examples.error ? [h("span", {}, errorText(examples.error))] : [];
  }

  return { el, update };
}

const problem = (text) => h("span", { class: "is-bad" }, icon("warning"), text);

const help = (label, onClick) => button(label, { icon: "refresh", write: true, onClick });

function countLabel(pictures) {
  if (pictures?.examples?.expected) return t("examples.count", countExamples(pictures.examples));
  return pictures?.images?.length ? t("model.imagesCount", { n: pictures.images.length }) : t("model.tab.images");
}
