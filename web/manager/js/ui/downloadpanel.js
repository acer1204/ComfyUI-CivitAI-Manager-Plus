// openDownloadPanel(ref): 改存到其他資料夾…, one panel with everything filled in. ref as in actions.js.

import { addDownload, fileFacts, showError, viewDownloads } from "../actions.js";
import { post } from "../api.js";
import { categoryLabel, config } from "../config.js";
import { h } from "../dom.js";
import { shorten, t } from "../i18n.js";
import { openDialog } from "./dialog.js";
import { createFolderPicker } from "./folderpicker.js";
import { toast } from "./toast.js";

export async function openDownloadPanel(ref) {
  const plan = await post("downloads/resolve", typeof ref === "string" ? { ref } : ref);
  const picker = createFolderPicker({ category: plan.category, rootIndex: plan.root_index, folder: plan.folder });
  let fileId = plan.file_id;
  // The category whose folders the picker shows.
  let shown = plan.category;

  const files = plan.files.map((file) => h("label", { class: "choice" },
    h("input", { type: "radio", name: "file", checked: file.id === fileId, on: { change: () => { fileId = file.id; } } }),
    h("span", { class: "choice-text" }, h("strong", {}, file.file_name), h("small", {}, fileFacts(file))),
    file.installed && h("span", { class: "tag tag-ok" }, t("installed")),
    file.primary && plan.files.length > 1 && h("span", { class: "tag tag-accent" }, t("files.primary"))));

  // Another category has other folders and another automatic folder.
  async function changeCategory() {
    const asked = category.value;
    lock(true);
    try {
      const next = await post("downloads/resolve", {
        model_id: plan.model_id, version_id: plan.version_id, file_id: fileId, category: asked,
      });
      if (category.value !== asked) return;
      shown = asked;
      await picker.load(next.category, next.root_index, next.folder);
      if (category.value !== asked) return;
    } catch (err) {
      if (category.value !== asked) return;
      category.value = shown;
      showError(err);
    }
    lock(false);
  }

  /** Until the folders of the new category are here: nothing must go into a folder of the one before. */
  function lock(on) {
    picker.el.inert = on;
    dialog.buttons[1].disabled = on;
  }

  const category = h("select", { class: "input", value: plan.category, on: { change: changeCategory } },
    config.categories.map(({ key }) => h("option", { value: key }, categoryLabel(key))));

  async function start() {
    const item = { model_id: plan.model_id, version_id: plan.version_id, file_id: fileId };
    const target = { category: category.value, ...picker.value() };
    if (await addDownload(item, plan.name, target)) toast(t("download.queued", { name: shorten(plan.name) }), { action: viewDownloads() });
  }

  const dialog = openDialog({
    title: t("download.where"),
    body: [
      h("p", { class: "dialog-lead" }, h("strong", {}, plan.name), " ", h("span", { class: "muted" }, plan.version_name)),
      h("div", { class: "field", role: "radiogroup", aria: { label: t("files.label") } },
        h("span", { class: "field-label" }, t("files.label")), h("div", { class: "choices" }, files)),
      h("label", { class: "field" }, h("span", { class: "field-label" }, t("category")), category),
      h("div", { class: "field" }, h("span", { class: "field-label" }, t("folder.target")), picker.el),
    ],
    actions: [{ label: t("cancel") }, { label: t("download"), kind: "primary", icon: "download", run: start }],
  });
}
