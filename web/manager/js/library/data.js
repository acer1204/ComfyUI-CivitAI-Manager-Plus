// The dialogs that change what is known about models.
//
// linkModel(card)        the user says which CivitAI model a file is → Promise of the new card, null when he did not
// editTags(cards)        add and remove tags on several models → Promise<boolean>: true when something changed
// setBaseModel(cards)    the base model of several models; empty = what CivitAI says → the same
// baseModelInput(category, props) → [input, list]    a field that suggests the base models of a category

import { get, post } from "../api.js";
import { h } from "../dom.js";
import { num, shorten, t } from "../i18n.js";
import "../i18n/library.js";
import { emit } from "../store.js";
import { tagEditor } from "../ui/chips.js";
import { openDialog, promptDialog } from "../ui/dialog.js";
import { toast } from "../ui/toast.js";
import { report } from "./report.js";

const changed = (category) => emit("library", { category });

export async function linkModel(card) {
  let linked = null;
  await promptDialog({
    title: t("library.link.title", { name: card.title }),
    label: t("library.link.label"),
    hint: t("library.link.hint"),
    confirm: t("library.link.confirm"),
    async run(text) {
      linked = (await post(`models/${card.id}/link`, { ref: text })).model;
      toast(t("library.link.done", { name: shorten(linked.title) }));
      changed(card.category);
    },
  });
  return linked;
}

async function change(cards, patch) {
  const { updated, errors } = await post("models/bulk", { ids: cards.map((card) => card.id), ...patch });
  if (!updated.length && errors.length === 1) throw errors[0];
  report(updated.length ? t("library.bulk.done", { n: num(updated.length) }) : "", errors);
  if (updated.length) changed(cards[0].category);
}

export async function editTags(cards) {
  let added = [];
  let removed = [];
  const field = (label, onChange) => h("div", { class: "field" }, h("span", { class: "field-label" }, label),
    tagEditor({ values: [], label, placeholder: t("tags.placeholder"), onChange }));
  const dialog = openDialog({
    title: t("library.tags.title", { n: num(cards.length) }),
    size: "s",
    body: [field(t("library.tags.add"), (tags) => { added = tags; }), field(t("library.tags.remove"), (tags) => { removed = tags; })],
    actions: [{ label: t("cancel"), value: false }, {
      label: t("save"), kind: "primary", write: true, value: true,
      run: () => (added.length || removed.length ? change(cards, { add_tags: added, remove_tags: removed }) : false),
    }],
  });
  dialog.el.querySelector(".tag-editor input").focus();
  return (await dialog.result) === true;
}

export async function setBaseModel(cards) {
  const [input, names] = baseModelInput(cards[0].category, { "data-autofocus": "" });
  const dialog = openDialog({
    title: t("library.base.title", { n: num(cards.length) }),
    size: "s",
    body: h("label", { class: "field" }, h("span", { class: "field-label" }, t("library.base.label")), input, names,
      h("span", { class: "hint" }, t("library.base.hint"))),
    actions: [{ label: t("cancel"), value: false }, {
      label: t("save"), kind: "primary", write: true, value: true, run: () => change(cards, { base_model: input.value.trim() }),
    }],
  });
  input.addEventListener("keydown", (event) => { if (event.key === "Enter" && !event.isComposing) dialog.buttons[1].click(); });
  return (await dialog.result) === true;
}

export function baseModelInput(category, props) {
  const names = h("datalist", { id: `bases-of-${category}` });
  // Only suggestions: the field works without them.
  get("facets", { category }).then(({ base_models: known }) => {
    names.append(...known.map(({ name }) => h("option", { value: name })));
  }, () => {});
  return [h("input", { class: "input", type: "text", list: names.id, autocomplete: "off", spellcheck: false, ...props }), names];
}
