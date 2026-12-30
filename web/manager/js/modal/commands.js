// What the window can do with a model, and the ⋯ menus made of it.
//
// attempt(run) → Promise<boolean>         runs it and shows its error as a message
// withEdits(win, run)                     saves what was typed a moment ago, then run(card) with the card as it is now
// isAvailable(info, version)              not installed, and CivitAI still has it
// modelMenu(win), versionMenu(win, version) → items for menu.js
// repairModel(win), saveExamples(win, versions), linkFile(win), changeFile(win, action)

import { pollDownloads, showError, startRepair, viewDownloads } from "../actions.js";
import { get, post } from "../api.js";
import { config } from "../config.js";
import { t } from "../i18n.js";
import { copySyntax, copyWords, modelOnCivitai, replaceLoras, saveElsewhere, whileOffline } from "../items.js";
import { linkModel } from "../library/data.js";
import { confirmDialog } from "../ui/dialog.js";
import { toast } from "../ui/toast.js";

export async function attempt(run) {
  try {
    await run();
    return true;
  } catch (err) {
    showError(err);
    return false;
  }
}

export async function withEdits(win, run) {
  const { model } = win;
  if (!(await win.saveEdits())) win.openTab("file");
  else if (win.model === model && model.card) await run(model.card);
}

export const isAvailable = (info, version) => !version.installed.length && !version.gone && !info.gone;

/** Files of a version that can be installed, as far as the page can tell. */
const modelFiles = ({ files }) => files.filter((file) => /\.(safetensors|sft|gguf|ckpt|pt|pt2|pth|bin)$/i.test(file.name));

// ---------------------------------------------------------------- what the entries do

export async function repairModel(win, full = false) {
  if (await startRepair({ ids: [win.model.card.id], full })) await win.model.reload();
}

/** Data and example images without the model file. versions: ids or "all" */
export function saveExamples(win, versions) {
  return attempt(async () => {
    await post(`info/${win.model.modelId}/save`, { versions });
    pollDownloads();
    toast(t("model.saving"), { action: viewDownloads() });
    await win.model.reload();
  });
}

/** The user says which CivitAI model the file is; the window goes on with that model. */
export async function linkFile(win) {
  const linked = await linkModel(win.model.card);
  if (linked) win.restart({ modelId: linked.model_id, versionId: linked.version_id, entryId: linked.id });
}

/** The dialogs of the library. action: "renameModel" takes one card, "moveModels" and "deleteModels" a list. */
export async function changeFile(win, action, card = win.model.card) {
  if (!(await win.saveEdits())) {
    win.openTab("file");
    return false;
  }
  try {
    const files = await import("../library/files.js");
    if (!(await files[action](action === "renameModel" ? card : [card]))) return false;
  } catch (err) {
    showError(err);
    return false;
  }
  await win.model.reload();
  return true;
}

async function deleteModel(win) {
  const { model } = win;
  const { modelId } = model;
  // Another file of the same version may still be there. Without CivitAI data the file was all there was to show.
  if (await changeFile(win, "deleteModels") && win.model === model && !(modelId && model.card)) win.close();
}

async function deleteVersion(win, version) {
  await attempt(async () => {
    // The dialog shows what only the card knows.
    const { model: card } = await get(`models/${version.installed[0].id}`);
    await changeFile(win, "deleteModels", card);
  });
}

async function deleteExamples(win, version) {
  const done = await confirmDialog({
    title: t("model.deleteExamples"),
    text: t("model.deleteExamplesText", { name: `${win.model.info.name} ${version.name}`, n: version.examples.saved }),
    confirm: t("trash.move"),
    danger: true,
    write: true,
    run: () => post(`info/${win.model.modelId}/delete-local`, { version_id: version.id }),
  });
  if (done) await win.model.reload();
}

// ---------------------------------------------------------------- menus

/** An entry made from the card, as items.js has them. The card may get another strength while the menu is open. */
function fromCard(win, entry) {
  const item = entry(win.model.card);
  return item && { ...item, run: () => withEdits(win, (card) => entry(card).run()) };
}

// Only the 20 images of the page were saved, and by now the owner wants those that the author has posted beside them.
const canSaveImages = (version) =>
  !version.saved_by || (config.settings.all_examples && version.examples?.expected === 20);

export function modelMenu(win) {
  const { card, info, version, modelId } = win.model;
  const available = info && version && isAvailable(info, version);
  const away = card && whileOffline(card);
  return [
    win.reaches(-1) && { label: t("model.previous"), icon: "chevron-left", run: () => win.go(-1) },
    win.reaches(1) && { label: t("model.next"), icon: "chevron-right", run: () => win.go(1) },
    "-",
    card?.category === "loras" && { ...fromCard(win, (now) => replaceLoras([now])), ...away },
    copyWords(card ? card.trigger_words : version?.trained_words || []),
    card && fromCard(win, copySyntax),
    "-",
    available && saveElsewhere(modelId, version.id),
    available && canSaveImages(version) && saveOnly(win, version),
    card && { label: t("repair"), icon: "images", write: true, run: () => repairModel(win), ...away },
    card && !modelId && { label: t("repair.full"), icon: "search", write: true, run: () => repairModel(win, true), ...away },
    card && { label: t(modelId ? "model.linkOther" : "link"), icon: "link", write: true, run: () => linkFile(win), ...away },
    info?.versions.length > 1 && { label: t("model.saveAll"), icon: "images", write: true, run: () => saveExamples(win, "all") },
    info && { label: t("model.refresh"), icon: "refresh", run: () => refresh(win) },
    info && version && modelOnCivitai(modelId, version.id),
    "-",
    card && { label: t("rename"), icon: "edit", write: true, run: () => changeFile(win, "renameModel"), ...away },
    card && { label: t("move"), icon: "move", write: true, run: () => changeFile(win, "moveModels"), ...away },
    card && { label: t("delete"), icon: "trash", danger: true, write: true, run: () => deleteModel(win), ...away },
  ];
}

export function versionMenu(win, version) {
  const { info } = win.model;
  const installed = version.installed.length > 0;
  const available = isAvailable(info, version);
  return [
    available && saveElsewhere(info.id, version.id),
    installed && !version.gone && modelFiles(version).length > 1 && saveElsewhere(info.id, version.id, true),
    available && canSaveImages(version) && saveOnly(win, version),
    modelOnCivitai(info.id, version.id),
    "-",
    !installed && version.examples?.saved > 0 && {
      label: t("model.deleteExamples"), icon: "trash", danger: true, write: true, run: () => deleteExamples(win, version),
    },
    installed && { label: t("model.deleteVersion"), icon: "trash", danger: true, write: true, run: () => deleteVersion(win, version) },
  ];
}

const saveOnly = (win, version) => ({
  label: t("model.saveOnly"), icon: "images", write: true, run: () => saveExamples(win, [version.id]),
});

async function refresh(win) {
  const done = await win.model.refresh();
  toast(t(done ? "model.refreshed" : "model.notRefreshed"), { kind: done ? "ok" : "warn" });
}
