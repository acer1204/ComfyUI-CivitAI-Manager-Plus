// Menu entries that several menus share: the same thing has the same words, icon and effect everywhere.
// Every menu keeps one order: workflow and copying · downloads and data · the page on CivitAI · files.
//
// replaceLoras(cards)
// copyWords(words)                                 trigger words; false when there are none
// copySyntax(card)                                 false for a model that has no such text
// saveElsewhere(modelId, versionId, installed)     the panel with file, type and folder
// modelOnCivitai(modelId, versionId), imageOnCivitai(imageId)      also usable as the action of a message
// whileOffline(card)                               add it to an entry that needs the file: grey with the reason

import { copyText, openDownloadPanel, openPage, sendLoras } from "./actions.js";
import { t } from "./i18n.js";

export const replaceLoras = (cards) => ({
  label: t("send.replace"), icon: "send", run: () => sendLoras(cards, { mode: "replace" }),
});

export const copyWords = (words) => words.length > 0 && {
  label: t("copy.trigger"), icon: "copy", run: () => copyText(words.join(", "), t("word.trigger")),
};

export const copySyntax = ({ category, syntax }) => syntax !== "" && {
  label: t(category === "loras" ? "copy.lora" : "copy.embedding"), icon: "copy", run: () => copyText(syntax, syntax),
};

export const saveElsewhere = (modelId, versionId, installed = false) => ({
  label: t(installed ? "download.otherFile" : "download.elsewhere"), icon: "folder", write: true,
  run: () => openDownloadPanel({ model_id: modelId, version_id: versionId }),
});

const onCivitai = (path) => ({
  label: t("openCivitai"), icon: "external", run: () => openPage(`https://civitai.red/${path}`),
});
export const modelOnCivitai = (modelId, versionId) =>
  onCivitai(`models/${modelId}${versionId ? `?modelVersionId=${versionId}` : ""}`);
export const imageOnCivitai = (imageId) => onCivitai(`images/${imageId}`);

export const whileOffline = (card) => ({ disabled: card.offline, reason: t("drive.offlineReason") });
