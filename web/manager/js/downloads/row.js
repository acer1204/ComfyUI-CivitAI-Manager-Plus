// One row of the 下載 page: a model file and its example images as one thing.
//
// createRow(row) → {el, update(row)}
//   update() redraws what a new state changes, and otherwise touches only the numbers that moved.

import { addDownload, openModel, openSettings, showError } from "../actions.js";
import { errorText, mediaUrl } from "../api.js";
import { categoryLabel, config, mediaBlocked, nsfwBlur } from "../config.js";
import { h, icon } from "../dom.js";
import { bytes, eta, num, t } from "../i18n.js";
import { button } from "../ui/button.js";
import { examplesStatus, progressBar, rowPercent } from "../ui/progress.js";
import { toast } from "../ui/toast.js";
import { askRow, lacksKey, problemText } from "./state.js";

export function createRow(first) {
  let row = first;
  let drawn = "";
  let numbers = null;
  const picture = h("div", { class: "dl-pic" });
  const name = h("div", { class: "dl-name" });
  const facts = h("div", { class: "dl-facts" });
  const state = h("div", { class: "dl-state" });
  const tools = h("div", { class: "dl-tools" });
  const el = h("li", { class: "dl-row" }, picture, h("div", { class: "dl-text" }, name, facts), state, tools);

  function draw() {
    el.dataset.status = row.status;
    drawPicture(picture, row);
    const title = titleOf(row);
    name.replaceChildren(canOpen(row)
      ? h("button", { type: "button", title, on: { click: () => open(row) } }, title)
      : h("strong", { title }, title), h("small", {}, row.version_name));
    facts.textContent = factsOf(row);
    facts.title = facts.textContent;
    numbers = row.status === "running" || row.status === "queued" ? createNumbers(row) : null;
    state.replaceChildren(numbers ? numbers.el : outcome(row));
    const focused = tools.contains(document.activeElement);
    tools.replaceChildren(...toolsOf(row));
    if (focused) tools.querySelector(".btn").focus({ preventScroll: true });
  }

  function update(next) {
    row = next;
    const { status, name: known, file_name, installed_id, thumb_url, error, warning } = row;
    const text = JSON.stringify([status, known, file_name, installed_id, thumb_url, error, warning, config.has_api_key]);
    if (text !== drawn) {
      drawn = text;
      draw();
    }
    numbers?.set(row);
  }

  update(first);
  return { el, update };
}

const isRun = (row) => row.kind === "repair" && row.count !== 1;
const titleOf = (row) => (isRun(row) ? t("repair") : row.name || row.file_name);
const canOpen = (row) => Boolean(row.model_id || row.installed_id);
const open = (row) => openModel({ modelId: row.model_id, versionId: row.version_id, entryId: row.installed_id });

function factsOf(row) {
  if (isRun(row)) return row.count ? t("downloads.models", { n: num(row.count) }) : "";
  const place = row.category && [categoryLabel(row.category), ...(row.folder || "").split("/")].filter(Boolean).join(" / ");
  return [
    row.kind === "repair" && t("repair"),
    row.kind === "save" && t("downloads.onlyData"),
    row.base_model,
    row.kind === "download" && bytes(row.total),
    row.kind !== "save" && place,
  ].filter(Boolean).join(" · ");
}

function drawPicture(box, row) {
  const url = row.thumb_url;
  if (!url || mediaBlocked(url)) {
    box.replaceChildren(icon(isRun(row) ? "images" : "image"));
    return;
  }
  box.classList.toggle("is-blurred", nsfwBlur(row.nsfw_level));
  box.replaceChildren(h("img", {
    alt: "", loading: "lazy", decoding: "async", src: mediaUrl(url), on: { error: () => box.replaceChildren(icon("image")) },
  }));
}

// ---------------------------------------------------------------- while it runs

function createNumbers(row) {
  const parts = [];
  const line = h("div", { class: "dl-parts" }, partsOf(row).map(() => {
    const text = h("span");
    const bar = progressBar(0);
    parts.push({ text, bar });
    return h("div", {}, text, bar);
  }));
  const amount = h("span");
  const speed = h("span", { class: "dl-speed" });
  const left = h("span", { class: "dl-eta" });
  const el = h("div", { class: "dl-numbers" }, line,
    row.kind === "download" && h("div", { class: "dl-detail" }, amount, speed, left));

  function set(next) {
    partsOf(next).forEach(({ text, percent }, i) => {
      write(parts[i].text, text);
      parts[i].bar.set(percent);
    });
    const loading = next.phase === "download";
    write(amount, loading ? t("downloads.amount", { received: bytes(next.received), total: bytes(next.total) }) : bytes(next.total));
    write(speed, loading && next.speed ? `${bytes(next.speed)}/s` : "");
    write(left, loading && next.eta ? eta(next.eta) : "");
  }
  return { el, set };
}

function write(el, text) {
  if (el.textContent !== text) el.textContent = text;
}

/** The parts of the bar: model and images; a run counts models; saved data has only images. */
function partsOf(row) {
  const images = examplesStatus(row.examples) || { text: t("examples.waiting"), percent: 0 };
  if (row.kind === "save") return [images];
  if (isRun(row)) {
    return [{
      text: t("downloads.run", { done: num(row.done), count: num(row.count) }),
      percent: row.count ? (row.done / row.count) * 100 : 0,
    }];
  }
  if (row.kind === "repair") return [{ text: t("downloads.data"), percent: row.examples ? 100 : 0 }, images];
  return [{ text: modelText(row), percent: rowPercent(row) ?? 0 }, images];
}

function modelText(row) {
  if (row.phase === "examples") return t("downloads.modelDone");
  if (row.status === "queued") return t("download.waiting");
  if (row.phase === "resolve") return t("downloads.preparing");
  const percent = Math.floor(rowPercent(row) ?? 0);
  return t(row.phase === "verify" ? "downloads.checking" : "downloads.model", { percent });
}

// ---------------------------------------------------------------- when it stands still

function outcome(row) {
  if (row.status === "attention") return h("p", { class: "dl-outcome is-bad" }, icon("warning"), h("span", {}, problemText(row)));
  const { text, note, ok } = result(row);
  return h("p", { class: ["dl-outcome", ok && "is-done"] }, icon(ok ? "check" : "info"),
    h("span", {}, h("strong", {}, text), note && h("small", {}, note)));
}

function result(row) {
  if (isRun(row)) {
    const away = row.warning === "older_examples_away";  // others are about one model
    const note = [
      away && errorText({ code: row.warning }), row.not_found && t("downloads.runUnknown", { n: num(row.not_found) }), row.failed && t("downloads.runFailed", { n: num(row.failed) }),
    ].filter(Boolean).join(t("downloads.next"));
    return { ok: !away, text: t(away ? "downloads.runWarned" : "downloads.runDone", { n: num(row.ok) }), note };
  }
  if (row.not_found) return { ok: false, text: t("downloads.unknown") };
  if (row.kind === "download" && !row.installed_id) return { ok: false, text: t("downloads.gone") };
  const images = row.examples?.saved ? t("downloads.images", { n: num(row.examples.saved) }) : t("downloads.noImages");
  const note = row.warning ? errorText({ code: row.warning }) : row.examples?.error && errorText(row.examples.error);
  return { ok: true, text: t("downloads.done"), note: note || images };
}

// ---------------------------------------------------------------- buttons

function toolsOf(row) {
  if (row.status === "running" || row.status === "queued") {
    return [button(t("cancel"), { icon: "close", write: true, onClick: () => cancel(row) })];
  }
  return [mainTool(row), button(t("downloads.remove"), {
    icon: "close", kind: "quiet", iconOnly: true, write: true, onClick: () => askRow(row, "cancel"),
  })];
}

function mainTool(row) {
  if (row.status === "attention") {
    return lacksKey(row)
      ? button(t("key.enter"), { icon: "key", kind: "primary", write: true, onClick: () => openSettings("key") })
      : button(t("retry"), { icon: "refresh", kind: "primary", write: true, onClick: () => askRow(row, "retry") });
  }
  if (row.kind === "download" && !row.installed_id) {
    return button(t("downloads.again"), { icon: "download", write: true, onClick: () => downloadAgain(row) });
  }
  return canOpen(row) ? button(t("downloads.open"), { onClick: () => open(row) }) : "";
}

async function cancel(row) {
  if (!(await askRow(row, "cancel"))) return;
  const partial = row.kind === "download" && !row.installed_id;
  toast(t(partial ? "downloads.cancelled" : "downloads.stopped", { name: titleOf(row) }), {
    kind: "info", action: partial ? { label: t("downloads.again"), run: () => downloadAgain(row) } : null,
  });
}

/** The same file into the same folder. */
async function downloadAgain({ model_id, version_id, file_id, name, category, root_index, folder }) {
  try {
    await addDownload({ model_id, version_id, file_id }, name, { category, root_index, folder });
  } catch (err) {
    showError(err);
  }
}
