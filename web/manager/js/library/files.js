// The dialogs that change files on the disk. Each gives Promise<boolean>: true when something changed.
//
// renameModel(card)     a new file name
// moveModels(cards)     into one folder, or each into the folder of the download rule
// deleteModels(cards, {keep})   with the files beside them and, when wanted, their example images
//                       keep: the card of an equal file that stays and gets what the user has written about the others
// placeNames(category, files)   → (file) → its folder, with the model folder when they are in more than one of them
// reportMove(task), reportDelete(task)   the message at the end, also for work that another page has started
//
// cards: library cards or the detail of a model, all of one category.
// A change emits "library" with {category, moved: [{old_id, id}]} or {category, deleted: [id]}: the id of a model
// follows its name and folder.

import { showError } from "../actions.js";
import { post } from "../api.js";
import { config } from "../config.js";
import { h } from "../dom.js";
import { bytes, num, sentences, shorten, t } from "../i18n.js";
import "../i18n/library.js";
import "../i18n/settings.js";
import { emit } from "../store.js";
import { segmented } from "../ui/chips.js";
import { openDialog, promptDialog } from "../ui/dialog.js";
import { createFolderPicker } from "../ui/folderpicker.js";
import { button } from "../ui/button.js";
import { progressBar } from "../ui/progress.js";
import { toast } from "../ui/toast.js";
import { report } from "./report.js";
import { followTask, onTasks, stopTask } from "./tasks.js";

const ids = (cards) => cards.map((card) => card.id);

/** Files on a drive that is away cannot be changed. */
function reachable(cards) {
  const here = cards.filter((card) => !card.offline);
  if (!here.length) toast(t("drive.offlineReason"), { kind: "info" });
  return here;
}

/** The answer of work that a dialog started. Closing the dialog meanwhile does not stop it. */
const outcome = (work) => (work ? work.catch(() => false) : false);

// ---------------------------------------------------------------- rename

export async function renameModel(card) {
  if (!reachable([card]).length) return false;
  let work = null;

  async function rename(name) {
    if (name === card.name) return false;
    const { model } = await post(`models/${card.id}/rename`, { name });
    toast(t("library.rename.done", { name: shorten(model.name) }));
    emit("library", { category: card.category, moved: [{ old_id: card.id, id: model.id }] });
    return true;
  }

  await promptDialog({
    title: t("library.rename.title"),
    label: t("library.rename.label"),
    value: card.name,
    hint: t("library.rename.hint"),
    confirm: t("library.rename.confirm"),
    run: (name) => (work = rename(name)),
  });
  return outcome(work);
}

// ---------------------------------------------------------------- move

export async function moveModels(cards) {
  const here = reachable(cards);
  if (!here.length) return false;
  const [{ category, title }] = here;
  const common = (key) => (here.every((card) => card[key] === here[0][key]) ? here[0][key] : undefined);
  const picker = createFolderPicker({ category, rootIndex: common("root_index"), folder: common("folder") });
  let byRule = false;
  let work = null;

  const rule = h("p", { class: "hint", hidden: true }, t("library.move.ruleText", { rule: ruleText() }));
  const place = h("div", { class: "move-place" }, picker.el);
  const how = h("div", {}, segmented({
    label: t("library.move.how"),
    value: byRule,
    options: [{ value: false, label: t("library.move.toFolder") }, { value: true, label: t("library.move.byRule") }],
    onChange(value) {
      byRule = value;
      rule.hidden = !byRule;
      place.classList.toggle("is-by-rule", byRule);
    },
  }));
  const progress = createProgress(t("library.task.move"));

  async function move() {
    const { task } = await post("models/move", { ids: ids(here), ...picker.value(), use_template: byRule });
    how.hidden = rule.hidden = place.hidden = true;
    progress.start(task);
    goesOn(dialog);
    const done = await followTask(task);
    reportMove(done);
    const changed = movedModels(done).length > 0;
    if (changed) emit("library", { category, moved: done.result.moved }); // the ones that were there already are done too
    return changed;
  }

  const dialog = openDialog({
    title: here.length === 1 ? t("library.move.titleOne", { name: title }) : t("library.move.title", { n: num(here.length) }),
    body: [how, rule, place, progress.el],
    actions: [
      { label: t("cancel") },
      { label: t("library.move.confirm"), kind: "primary", icon: "move", write: true, run: () => (work = move()) },
    ],
  });
  await dialog.result;
  return outcome(work);
}

/** The answer also names models that were in the right folder already. */
const movedModels = ({ result }) => (result.moved || []).filter((item) => item.old_id !== item.id);

export function reportMove(task) {
  const { status, errors } = task;
  const moved = movedModels(task).length;
  const text = moved ? t("library.move.done", { n: num(moved) }) : !errors.length && status === "done" && t("library.move.same");
  report(sentences(text, status === "cancelled" && t("library.task.stopped")), errors);
}

function ruleText() {
  const { path_template: template } = config.settings;
  if (!template) return t("folder.top");
  return template.split("/").join(" / ").replace(/\{(\w+)\}/g, (_, name) => t(`settings.token.${name}`));
}

// ---------------------------------------------------------------- work that the dialog shows

/** Closing the dialog no longer cancels anything. */
const goesOn = (dialog) => { dialog.buttons[0].querySelector(".btn-label").textContent = t("library.task.background"); };

function createProgress(label) {
  const text = h("span", { class: "task-now" });
  const bar = progressBar(0, { label });
  const el = h("div", { class: "task-progress", hidden: true }, text, bar);

  function start(task) {
    el.append(button(t("library.task.stop"), { kind: "quiet", onClick: () => stopTask(task).catch(showError) }));
    el.hidden = false;
    const off = onTasks((running) => {
      const now = running.find((item) => item.id === task.id);
      if (!now) return off();
      text.textContent = `${num(now.done)} / ${num(now.total)}　${now.current}`;
      bar.set(now.total ? (now.done / now.total) * 100 : 0);
    });
  }
  return { el, start };
}

// ---------------------------------------------------------------- delete

export async function deleteModels(cards, { keep = null } = {}) {
  const here = reachable(cards);
  if (!here.length) return false;
  let info;
  try {
    info = await post("models/delete-info", { ids: ids(here) });
  } catch (err) {
    showError(err);
    return false;
  }
  const { items, total } = info;
  // A file without data of CivitAI gets that of the others, and the images belong to it then.
  const examples = keep && !keep.version_id ? [] : info.examples;
  const versions = new Set(examples.filter((item) => item.default).map((item) => item.version_id));
  const lost = items.filter((item) => !item.recyclable);
  const linked = items.filter((item) => item.linked).length;
  const placeOf = placeNames(here[0].category, keep ? [keep, ...items] : items);
  const progress = createProgress(t("library.task.delete"));
  let work = null;

  const choices = h("div", { class: "delete-choices" },
    keep && [h("h3", {}, t("library.delete.keep")), h("ul", { class: "filelist" }, h("li", {}, fileNames(placeOf(keep), [keep.file_name]))),
      h("p", { class: "hint" }, t("library.delete.handOver")), h("h3", {}, t("library.delete.short"))],
    h("ul", { class: "filelist" }, items.map((item) => h("li", {},
      fileNames(placeOf(item), item.files.length ? item.files : [item.name]), h("small", {}, bytes(item.size))))),
    items.length > 1 && h("p", { class: "muted" }, t("library.delete.total", { size: bytes(total) })),
    linked > 0 && h("p", { class: "hint" }, t("library.delete.linked", { n: num(linked) })),
    lost.length > 0 && h("p", { class: "delete-lost" }, t("library.delete.lost", { n: num(lost.length) })),
    examples.length > 0 && exampleChoices(examples, versions, lost.length > 0));

  async function remove() {
    const { task } = await post("models/delete", { ids: ids(items), permanent: ids(lost), examples: [...versions], keep: keep?.id });
    goesOn(dialog);
    if (items.length > 1) {
      choices.hidden = true;
      progress.start(task);
    }
    const done = await followTask(task);
    const { deleted = [] } = done.result;
    if (!deleted.length && done.errors.length === 1 && dialog.el.isConnected) throw done.errors[0];
    reportDelete(done, !lost.length);
    if (deleted.length) emit("library", { category: here[0].category, deleted });
    return deleted.length > 0;
  }

  const dialog = openDialog({
    title: deleteTitle(here, items, keep),
    size: "s",
    body: [choices, progress.el],
    actions: [
      { label: t("cancel") },
      { label: lost.length ? t("library.delete.confirm") : t("trash.move"), kind: "danger", write: true, run: () => (work = remove()) },
    ],
  });
  dialog.buttons[0].focus();
  await dialog.result;
  return outcome(work);
}

function deleteTitle(cards, items, keep) {
  if (keep) return t("library.delete.titleCopies", { n: num(cards.length) });
  if (cards.length > 1) return t("library.delete.title", { n: num(cards.length) });
  return t("library.delete.titleOne", { name: cards[0].title || items[0].name });
}

/** The files of one model; the first name with its folder, which tells equal names apart. */
const fileNames = (place, names) => h("span", {}, names.map((name, i) => h("div", {},
  i === 0 && place && h("span", { class: "muted" }, `${place}/`), name)));

export function placeNames(category, files) {
  const { roots } = config.categories.find((item) => item.key === category);
  const several = new Set(files.map((file) => file.root_index)).size > 1;
  return ({ root_index: index, folder }) => [several && roots[index]?.path.replaceAll("\\", "/"), folder].filter(Boolean).join("/");
}

export function reportDelete({ status, result, errors }, recycled = false) {
  const { deleted = [], kept_examples: kept = [] } = result;
  report(sentences(
    deleted.length && t(recycled ? "library.delete.doneTrash" : "library.delete.done", { n: num(deleted.length) }),
    status === "cancelled" && t("library.delete.stopped")),
  [...errors, ...kept.map((item) => ({ ...item, name: t("library.delete.keptExamples", { name: item.name }) }))]);
}

function exampleChoices(examples, versions, lost) {
  return h("div", { class: "delete-examples" }, examples.map((item) => h("label", {},
    h("input", {
      type: "checkbox", checked: item.default,
      on: { change: (event) => (event.target.checked ? versions.add(item.version_id) : versions.delete(item.version_id)) },
    }),
    h("span", {},
      t(lost ? "library.delete.examplesLost" : "library.delete.examples", { n: num(item.count), size: bytes(item.bytes) }),
      examples.length > 1 && h("small", {}, item.name),
      !item.default && h("small", {}, t("library.delete.examplesKeep"))))));
}
