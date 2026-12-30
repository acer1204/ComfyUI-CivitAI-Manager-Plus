// showKeys(): the list of keyboard shortcuts (key ?, and a link in the settings).

import { h } from "../dom.js";
import { t } from "../i18n.js";
import { openDialog } from "./dialog.js";

const KEYS = [
  [["Ctrl + F", "/"], "keys.search"],
  [["Esc"], "keys.back"],
  [["Ctrl + A"], "keys.all"],
  [["←", "→"], "keys.viewer"],
  [["?"], "keys.help"],
];

export function showKeys() {
  openDialog({
    title: t("keys"),
    size: "s",
    body: h("dl", { class: "keys" }, KEYS.map(([keys, text]) => [
      h("dt", {}, keys.map((key) => h("kbd", {}, key))), h("dd", {}, t(text)),
    ])),
  });
}
