// Small parts that several places of the window use.
//
// createPart(el) → draw(facts, build)   fills el with build() again only when the facts have changed. The focus stays on the
//                                       same button, so a running download does not disturb the keyboard
// waiting()                             the outline of a page whose data is on its way
// createDownloadButton(options) → button with show({model_id, version_id, name})
//                                       下載, then 等待中 / 42%, and 重試 or 輸入金鑰 when the download needs attention

import { downloadRow, openSettings, startDownload } from "../actions.js";
import { askRow, lacksKey, problemText, progressLabel } from "../downloads/state.js";
import { h, icon } from "../dom.js";
import { t } from "../i18n.js";
import { button } from "../ui/button.js";
import { rowPercent } from "../ui/progress.js";

export function createPart(el) {
  let last = null;
  return (facts, build) => {
    const text = JSON.stringify(facts);
    if (text === last) return;
    last = text;
    const buttons = () => [...el.querySelectorAll("button")];
    const focused = buttons().indexOf(document.activeElement);
    el.replaceChildren(...build().flat().filter(Boolean));
    if (focused >= 0) buttons()[focused]?.focus({ preventScroll: true });
  };
}

export const waiting = () => h("div", { class: "model-wait" }, h("i"), h("i"), h("i"));

export function createDownloadButton(options) {
  let item = null;
  const el = button(t("download"), { icon: "download", write: true, onClick: run, ...options });
  const label = el.querySelector(".btn-label");

  function run() {
    const row = downloadRow(item.version_id);
    if (isBusy(row)) return null;
    if (row?.status !== "attention") return startDownload(item);
    return lacksKey(row) ? openSettings("key") : askRow(row, "retry");
  }

  el.show = (next) => {
    item = next;
    const row = downloadRow(item.version_id);
    const failed = row?.status === "attention";
    const [text, sign] = !failed ? [isBusy(row) ? progressLabel(row) : t("download"), "download"]
      : lacksKey(row) ? [t("key.enter"), "key"] : [t("retry"), "refresh"];
    label.textContent = text;
    el.querySelector(".icon").replaceWith(icon(sign));
    el.title = failed ? problemText(row) : "";
    el.classList.toggle("is-progress", isBusy(row));
    el.style.setProperty("--p", `${(isBusy(row) && rowPercent(row)) || 0}%`);
  };
  return el;
}

const isBusy = (row) => row?.status === "queued" || row?.status === "running";
