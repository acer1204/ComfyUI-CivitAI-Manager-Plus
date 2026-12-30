// createFolderPicker({category, rootIndex, folder}) → {el, value() → {root_index, folder}, load(category, rootIndex, folder)}
// Where files go: the model folder of ComfyUI (only asked when there are several), the folder tree and 新增資料夾.
// `folder` may name a folder that does not exist yet; the download creates it.

import { get, post } from "../api.js";
import { config } from "../config.js";
import { h, icon } from "../dom.js";
import { t } from "../i18n.js";
import { button } from "./button.js";
import { promptDialog } from "./dialog.js";
import { createFolderTree } from "./foldertree.js";
import { errorState } from "./state.js";

export function createFolderPicker(start) {
  let category;
  let folder = "";
  const root = h("select", { class: "input" });
  const rootField = h("label", { class: "field" }, h("span", { class: "field-label" }, t("folder.root")), root);
  const path = h("span", { class: "picker-path" });
  const tree = createFolderTree({
    id: "picker", label: t("folder.tree"), rootLabel: t("folder.top"),
    onSelect(next) {
      folder = next;
      showPath();
    },
  });
  const box = h("div", { class: "picker-tree" }, tree.el);
  const el = h("div", { class: "picker" },
    rootField,
    h("div", { class: "picker-head" }, icon("folder"), path,
      button(t("folder.new"), { icon: "folder-plus", write: true, onClick: createFolder })),
    box);

  function showPath() {
    path.textContent = folder ? folder.split("/").join(" / ") : t("folder.top");
  }

  async function loadTree() {
    const asked = category;
    try {
      const folders = await get("folders", { category });
      if (category !== asked) return;
      tree.setData(folders);
      tree.select(folder);
      box.replaceChildren(tree.el);
      const row = tree.el.querySelector("[aria-selected=true]");
      // No row for a folder that does not exist yet.
      if (row) box.scrollTop = row.offsetTop - tree.el.offsetTop - (box.clientHeight - row.offsetHeight) / 2;
    } catch (err) {
      if (category === asked) box.replaceChildren(errorState(err, loadTree));
    }
  }

  async function createFolder() {
    const parent = folder;
    const name = await promptDialog({
      title: t("folder.new"),
      label: parent ? t("folder.newInside", { name: parent }) : t("folder.name"),
      confirm: t("folder.create"),
      run: (text) => post("folders/create", {
        category, root_index: Number(root.value), folder: parent ? `${parent}/${text}` : text,
      }),
    });
    if (!name) return;
    folder = parent ? `${parent}/${name}` : name;
    showPath();
    await loadTree();
  }

  function load(nextCategory, rootIndex, nextFolder) {
    category = nextCategory;
    folder = nextFolder;
    const { roots, default_root: standard } = config.categories.find((item) => item.key === category);
    root.replaceChildren(...roots.map((item) => h("option", { value: item.index }, item.path)));
    root.value = rootIndex ?? standard;
    rootField.hidden = roots.length < 2;
    showPath();
    return loadTree();
  }

  load(start.category, start.rootIndex, start.folder || "");
  return { el, load, value: () => ({ root_index: Number(root.value), folder }) };
}
