// The folder column: the tree of the open category and 新增資料夾. Phones show the same content in a sheet.
//
// createFolders({onSelect(path), menu(path) → more items for ⋯, onRenamed(from, to), onRemoved(path)})
//   → {el, load(), show(category, path), openSheet(anchor)}

import { showError } from "../actions.js";
import { get, post } from "../api.js";
import { categoryLabel, config } from "../config.js";
import { h } from "../dom.js";
import { shorten, t } from "../i18n.js";
import { emit } from "../store.js";
import { button } from "../ui/button.js";
import { openPanel, promptDialog } from "../ui/dialog.js";
import { createFolderTree } from "../ui/foldertree.js";
import { errorState } from "../ui/state.js";
import { toast } from "../ui/toast.js";

export function createFolders({ onSelect, menu, onRenamed, onRemoved }) {
  const box = h("div", { class: "folders-tree" });
  const content = h("div", { class: "folders" },
    h("header", { class: "folders-head" }, h("h2", {}, t("folder.tree")),
      button(t("folder.new"), { icon: "folder-plus", kind: "quiet", iconOnly: true, write: true, onClick: () => create(selected) })),
    box);
  const el = h("aside", { class: "side", aria: { label: t("folder.tree") } }, content);
  let tree = null;
  let category = "";
  let selected = "";
  let text = "";
  let sheet = null;

  function show(nextCategory, path) {
    if (nextCategory !== category) {
      category = nextCategory;
      text = "";
      tree = createFolderTree({
        id: `library.${category}`,
        label: t("folder.tree"),
        rootLabel: t("library.folder.all", { name: categoryLabel(category) }),
        onSelect(next) {
          selected = next;
          sheet?.close();
          onSelect(next);
        },
        menu: (node) => [
          { label: t(node.path ? "library.folder.inside" : "folder.new"), icon: "folder-plus", write: true, run: () => create(node.path) },
          node.path && { label: t("rename"), icon: "edit", write: true, run: () => rename(node) },
          node.path && !node.count && { label: t("library.folder.remove"), icon: "trash", write: true, run: () => remove(node.path) },
          "-",
          ...menu(node.path),
        ],
      });
      box.replaceChildren(tree.el);
      load();
    }
    if (path !== selected || !text) {
      selected = path;
      tree.select(path);
    }
  }

  async function load() {
    const asked = category;
    try {
      const folders = await get("folders", { category });
      if (asked !== category) return;
      // Drawing the same tree again would take the focus from an open menu.
      if (JSON.stringify(folders) !== text) tree.setData(folders);
      text = JSON.stringify(folders);
      if (!tree.el.isConnected) box.replaceChildren(tree.el);
    } catch (err) {
      if (asked === category && !text) box.replaceChildren(errorState(err, load));
    }
  }

  async function create(parent) {
    const { default_root: root } = config.categories.find((item) => item.key === category);
    let folder = "";
    await promptDialog({
      title: t("folder.new"),
      label: parent ? t("folder.newInside", { name: parent }) : t("folder.name"),
      confirm: t("folder.create"),
      async run(name) {
        ({ folder } = await post("folders/create", { category, root_index: root, folder: parent ? `${parent}/${name}` : name }));
      },
    });
    if (!folder) return;
    await load();
    // Selecting it once opens the folders above it, so the new one can be seen.
    tree.select(folder);
    tree.select(selected);
    toast(t("library.folder.created", { name: folder }));
  }

  async function rename({ path, name: old }) {
    let answer = null;
    await promptDialog({
      title: t("library.rename.title"),
      label: t("folder.name"),
      value: old,
      hint: t("library.rename.hint"),
      confirm: t("library.rename.confirm"),
      async run(name) {
        if (name !== old) answer = await post("folders/rename", { category, folder: path, name });
      },
    });
    if (!answer) return;
    tree.rename(path, answer.folder);
    onRenamed(path, answer.folder);
    emit("library", { category, moved: answer.moved });
    toast(t("library.rename.done", { name: shorten(answer.folder.split("/").pop()) }));
  }

  async function remove(path) {
    try {
      await post("folders/remove", { category, folder: path });
    } catch (err) {
      showError(err);
      return;
    }
    onRemoved(path);
    load();
    toast(t("library.folder.removed", { name: shorten(path.split("/").pop()) }));
  }

  function openSheet(anchor) {
    sheet = openPanel(anchor, {
      title: t("folder.tree"),
      body: content,
      onClose() {
        sheet = null;
        el.append(content);
      },
    });
  }

  return { el, load, show, openSheet };
}
