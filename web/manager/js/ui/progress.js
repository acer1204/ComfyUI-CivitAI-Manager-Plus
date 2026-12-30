// Progress in words and bars.
//
// progressBar(percent, {label}) → element with set(percent)       percent null = amount unknown
// examplesStatus(examples, retry)   the "examples" object of a card → "status" of ui/card.js, or null when there is
//                               nothing to say (complete, or the author gave none). retry() adds 重試 when some are missing
// countExamples(examples)       {saved, expected}. Pictures that CivitAI removed before they were saved are not missing
// rowPercent(row)               a row of the 下載 page → 0..100 for the model file, null when unknown

import { h } from "../dom.js";
import { t } from "../i18n.js";

export function progressBar(percent = 0, { label = null } = {}) {
  const el = h("div", { class: "progress", role: "progressbar", aria: { label, valuemin: 0, valuemax: 100 } }, h("i"));
  el.set = (value) => {
    el.classList.toggle("is-unknown", value === null);
    el.style.setProperty("--p", `${value ?? 100}%`);
    if (value === null) el.removeAttribute("aria-valuenow");
    else el.setAttribute("aria-valuenow", Math.round(value));
  };
  el.set(percent);
  return el;
}

export const countExamples = ({ saved, expected, removed }) => ({ saved, expected: expected - removed });

export function examplesStatus(examples, retry = null) {
  if (!examples || examples.state === "done" || examples.state === "none") return null;
  const { saved, expected } = countExamples(examples);
  const percent = expected ? (saved / expected) * 100 : 0;
  if (examples.state === "paused" && examples.error?.code === "disk_full") return { text: t("examples.paused"), percent };
  const stopped = examples.state === "partial" || examples.state === "paused";
  return {
    text: expected ? t("examples.count", { saved, expected }) : t("examples.waiting"),
    percent,
    action: stopped && retry ? { label: t("retry"), write: true, run: retry } : null,
  };
}

export function rowPercent(row) {
  if (row.phase === "examples" || row.installed_id) return 100;
  return row.total ? Math.min(100, (row.received / row.total) * 100) : null;
}
