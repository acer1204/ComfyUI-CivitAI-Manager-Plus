// The card of an installed model: what stands on it and what ⋯ offers.
//
// modelCard(card, {open, menu}) → props for ui/card.js, without the selection
// modelMenu(card) → menu items
// examplesLine(card) → "status" of the card while example images are missing, else null
// cardSize() / saveCardSize(px)   width of the cards, the same in 模型庫 and 收藏

import { copyText, sendLoras, startDownload, startRepair, toggleFavorite, viewDownloads } from "../actions.js";
import { bytes, shorten, t } from "../i18n.js";
import "../i18n/library.js";
import { copySyntax, copyWords, modelOnCivitai, replaceLoras, whileOffline } from "../items.js";
import { ui } from "../store.js";
import { examplesStatus } from "../ui/progress.js";
import { toast } from "../ui/toast.js";
import { linkModel } from "./data.js";
import { deleteModels, moveModels, renameModel } from "./files.js";

export const CARD_SIZES = { min: 140, max: 300, step: 4 };
export const cardSize = () => ui.get("library.card", 188);
export const saveCardSize = (px) => ui.set("library.card", px);

export function modelCard(card, { open, menu = () => modelMenu(card) }) {
  return {
    title: card.title,
    facts: [card.version_name || (!card.model_id && t("library.card.noData")), bytes(card.size)],
    dim: card.offline,
    picture: card.preview && {
      url: card.preview.url, fullUrl: card.preview.full_url, type: card.preview.type, level: card.nsfw_level,
    },
    badges: [
      card.base_model && { text: card.base_model },
      card.update && { text: t("library.card.update"), kind: "accent", side: "right" },
      card.outdated && { text: t("library.card.outdated"), side: "right" },
    ].filter(Boolean),
    status: examplesLine(card),
    main: mainAction(card, open),
    favorite: card.favorite,
    async onFavorite() { card.favorite = await toggleFavorite(card); },
    menu,
    onOpen: open,
  };
}

function mainAction(card, open) {
  if (card.offline) return { label: t("drive.offline"), icon: "offline", title: t("drive.offlineReason") };
  if (card.category === "loras") return { label: t("library.card.send"), short: t("library.send.short"), icon: "send", title: t("send"), run: () => sendLoras([card]) };
  if (card.syntax) return { label: t("copy"), icon: "copy", title: card.syntax, run: () => copyText(card.syntax, card.syntax) };
  return { label: t("view"), icon: "eye", run: open };
}

export const examplesLine = (card) =>
  examplesStatus(card.examples, card.offline ? null : () => startRepair({ ids: [card.id] }));

/** The card of the old version has no place for the progress of the new one, so a message says that it goes on. */
async function downloadUpdate({ title, model_id, update }) {
  const added = await startDownload({ model_id, version_id: update.version_id, name: title });
  if (added) toast(t("download.queued", { name: shorten(title) }), { action: viewDownloads() });
}

export function modelMenu(card) {
  const away = whileOffline(card);
  return [
    card.category === "loras" && { ...replaceLoras([card]), ...away },
    copyWords(card.trigger_words),
    copySyntax(card),
    "-",
    card.update && {
      label: t("library.update.download", { name: card.update.version_name }), icon: "update", write: true,
      run: () => downloadUpdate(card),
    },
    { label: t("repair"), icon: "images", write: true, run: () => startRepair({ ids: [card.id] }), ...away },
    !card.model_id && {
      label: t("repair.full"), icon: "search", write: true, run: () => startRepair({ ids: [card.id], full: true }), ...away,
    },
    !card.model_id && { label: t("link"), icon: "link", write: true, run: () => linkModel(card), ...away },
    card.model_id && modelOnCivitai(card.model_id, card.version_id),
    "-",
    { label: t("rename"), icon: "edit", write: true, run: () => renameModel(card), ...away },
    { label: t("move"), icon: "move", write: true, run: () => moveModels([card]), ...away },
    { label: t("delete"), icon: "trash", danger: true, write: true, run: () => deleteModels([card]), ...away },
  ];
}
