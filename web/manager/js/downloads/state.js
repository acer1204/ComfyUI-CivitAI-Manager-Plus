// What a row of the 下載 page says, also on cards and in the model window.
//
// problemText(row)        why a row needs attention, in one or two sentences
// lacksKey(row)           true when it waits for a CivitAI key and there is none yet
// progressLabel(row)      等待中 or 42%, for a button
// cardButton(row, run)    "main" of a card: while the model is on its way, or needs attention (then run() is the click).
//                         null for other rows and without a row
// cardStatus(row)         "status" of a card while example images are missing
// askRow(row, what)       what: "retry" | "cancel" → Promise<boolean>; errors are reported here
// continueWithKey()       a key was entered: what waited for it goes on

import { downloads, pollDownloads, showError } from "../actions.js";
import { errorText, post } from "../api.js";
import { config } from "../config.js";
import { t } from "../i18n.js";
import "../i18n/downloads.js";
import { examplesStatus, rowPercent } from "../ui/progress.js";

const needsKey = ({ error }) => error?.code === "key_needed" || error?.code === "key_rejected";
export const lacksKey = (row) => needsKey(row) && !config.has_api_key;

export function problemText({ error, installed_id: installed }) {
  if (error.code !== "examples_missing") return errorText(error);
  const { missing, reason } = error.params;
  const images = missing > 0 ? t("downloads.missing", { n: missing }) : t("downloads.listCut");
  const what = installed ? t("downloads.usable", { images }) : images;
  return reason ? t("downloads.because", { what, why: errorText({ code: reason }) }) : what;
}

export function progressLabel(row) {
  const percent = rowPercent(row);
  const moves = row.status === "running" && row.phase !== "resolve" && percent !== null;
  return moves ? `${Math.floor(percent)}%` : t("download.waiting");
}

export function cardButton(row, run) {
  if (!row || row.status === "done") return null;
  if (row.status !== "attention") return { label: progressLabel(row), kind: "progress", percent: rowPercent(row) ?? 0 };
  const key = needsKey(row);
  return {
    label: t(key ? "download.needsKey" : "download.attention"), icon: key ? "key" : "warning", kind: "bad", title: problemText(row), run,
  };
}

export const cardStatus = (row) =>
  (row?.installed_id ? examplesStatus(row.examples, () => askRow(row, "retry")) : null);

export async function askRow(row, what) {
  try {
    await post(`downloads/${row.id}/${what}`);
    await pollDownloads();
    return true;
  } catch (err) {
    showError(err);
    return false;
  }
}

export async function continueWithKey() {
  const waiting = downloads.rows.filter((row) => row.status === "attention" && needsKey(row));
  try {
    for (const row of waiting) await post(`downloads/${row.id}/retry`);
  } catch (err) {
    showError(err);
  }
  if (waiting.length) pollDownloads();
}
