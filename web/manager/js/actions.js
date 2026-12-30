// What the views have in common. Every function reports its own errors, so callers only await them.
//
// sendLoras(cards, {mode})        加入工作流; mode "append" (default) | "replace"; cards from the library,
//                                 with the strengths that are saved now
// sendPrompt(image, card)         套用到工作流; ImageJSON, and the installed card it belongs to (or null)
// copyText(text, what)            what: the noun for the message, e.g. t("word.trigger") → Promise<boolean>
// toggleFavorite(item)            a library card, or {model_id, name, type, creator, base_model, thumb_url or preview,
//                                 nsfw_level, favorite} → Promise<new state>. Emits "favorite".
// startDownload(card)             one click; {model_id, version_id, name, file_id?} → Promise<boolean>: it is in the list now
// startDownloads(cards)           several; one message afterwards → Promise<boolean>: false when nothing was asked for
// addDownload(item, name, target) one with a chosen folder: asks about an unsafe file, says why it was left out
//                                 → Promise<boolean>: it is in the list now
// openDownloadPanel(ref)          改存到其他資料夾…; {model_id, version_id, file_id?} or a CivitAI address
// startRepair(target, nothing)    補齊資料與範例圖; {ids} | {category, folder?}, optional full:true → Promise<boolean>
//                                 nothing: what to say when nothing is missing
//                                 unmatched:true: only the files that nobody has asked CivitAI about
//                                 to_import:true: only the models that ComfyUI-Lora-Manager has left
// openModel({modelId, versionId, entryId, …})      the model window; modal/index.js says what else it takes
// isModelAddress(text), openAddress(text)          a CivitAI address from the search box
// openSettings(part)              the settings; part "key" or "password" puts the focus there
// openPage(address)               a new tab
// viewDownloads()                 the action 查看 of a message, leads to the 下載 page
// loadParts()                     loads what the functions above need later
// showError(err)                  the message for an error; a missing CivitAI key gets a button to enter it
//
// downloads                       {rows, totals:{unfinished, attention, speed}, offline}: the last snapshot
// downloadRow(versionId)          its row, or undefined
// pollDownloads()                 ask now; goes on every second while something runs, else every 10 seconds, never
//                                 while the page is hidden. Emits "downloads" and "library" (a model arrived).
// stopPolling()

import { errorText, get, isAbort, post } from "./api.js";
import { canWrite, config, readOnlyReason, reloadConfig } from "./config.js";
import { h } from "./dom.js";
import { bytes, hasText, num, sentences, shorten, t } from "./i18n.js";
import { emit } from "./store.js";
import { chooseDialog, confirmDialog, openDialog } from "./ui/dialog.js";
import { leaveTo } from "./ui/steps.js";
import { toast } from "./ui/toast.js";

const ASK_ABOVE_MODELS = 20;
// What web/comfyui can write into a sampler node.
const PARAMS = ["seed", "steps", "cfg_scale", "comfy_sampler", "comfy_scheduler"];

export function showError(err) {
  if (isAbort(err)) return;
  const key = (err.code === "key_needed" || err.code === "key_rejected") && canWrite();
  toast(errorText(err), {
    kind: "error",
    action: key ? { label: t("key.enter"), run: () => openSettings("key") } : null,
  });
}

const parts = {
  settings: () => import("./settings.js"),
  panel: () => import("./ui/downloadpanel.js"),
  model: () => import("./modal/index.js"),
};

/** Without this the first click on a card would wait for the model window, and fail when ComfyUI is gone by then. */
export const loadParts = () => Promise.allSettled(Object.values(parts).map((load) => load()));

export async function openSettings(part) {
  try {
    (await parts.settings()).openSettings(part);
  } catch (err) {
    showError(err);
  }
}

export const openPage = (address) => window.open(address, "_blank", "noopener");

function mayWrite() {
  if (canWrite()) return true;
  toast(readOnlyReason(), { kind: "info" });
  return false;
}

// ---------------------------------------------------------------- workflow

export async function sendLoras(cards, { mode = "append" } = {}) {
  const items = cards.map(({ id }) => ({ id }));
  const answer = await sendToWorkflow("workflow/send-loras", { items, mode });
  if (answer?.status !== "done") return;
  const { off } = answer.params;  // the node is switched off, or leads nowhere
  const words = [...new Set(cards.flatMap((card) => card.trigger_words || []))].join(", ");
  const what = cards.length === 1 ? shorten(cards[0].title) : t("word.models", { n: cards.length });
  toast(workflowText(off ? "loras_off" : answer.code, { ...answer.params, what }), {
    kind: off || answer.code === "node_unconnected" ? "warn" : "ok",
    action: words ? { label: t("copy.trigger"), run: () => copyText(words, t("word.trigger")) } : null,
  });
}

export async function sendPrompt(image, card = null) {
  const { meta } = image;
  const isLora = card?.category === "loras";
  const answer = await sendToWorkflow("workflow/send-prompt", {
    prompt: meta.prompt || "",
    negative_prompt: meta.negative_prompt || "",
    params: Object.fromEntries(PARAMS.map((name) => [name, meta[name]])),
    lora_ids: isLora && !card.offline ? [card.id] : [],
  });
  if (answer?.status !== "done") return;
  const names = (answer.params.set || []).map((name) => t(`param.${name}`)).join(t("comma"));
  const problem = isLora && loraProblem(card, answer.loras);
  toast(sentences(t("workflow.prompt_applied", { ...answer.params, names }), problem), {
    kind: problem ? "warn" : "ok",
    action: answer.loras?.status === "choose" ? { label: t("workflow.pick"), run: () => sendLoras([card]) } : null,
  });
}

/** Why the LoRA that was sent along with a prompt has no effect, else "". Without an answer its drive is away. */
function loraProblem(card, answer) {
  const { status, code, params } = answer || {};
  const what = shorten(card.title);
  if (status !== "done") return t("workflow.lora_missing", { what, reason: answer ? workflowText(code, params) : t("drive.offline") });
  if (params.off) return t("workflow.loras_off", { ...params, what });
  return code === "node_unconnected" ? t("workflow.node_unconnected", params) : "";
}

async function sendToWorkflow(path, body) {
  let answer;
  try {
    answer = await post(path, body);
  } catch (err) {
    showError(err);
    return null;
  }
  const { status, code, params } = answer;
  if (status === "choose") {
    const node = await chooseDialog({
      title: t("workflow.choose"),
      options: answer.candidates.map((item) => ({ label: item.title, detail: item.text, value: item.node_id })),
    });
    return node === undefined ? null : sendToWorkflow(path, { ...body, node_id: node });
  }
  if (status === "waiting") toast(t("workflow.waiting"), { kind: "info" });
  else if (status === "no_client") {
    toast(t("workflow.no_client"), {
      kind: "warn", action: { label: t("workflow.open"), run: () => window.open(new URL("./", location.href), "_blank") },
    });
  } else if (code === "no_prompt_target") await copyInstead(body.prompt);
  else if (status === "failed") toast(workflowText(code, params), { kind: "error" });
  return answer;
}

const workflowText = (code, params) => (hasText(`workflow.${code}`) ? t(`workflow.${code}`, params) : t("workflow.failed"));

async function copyInstead(prompt) {
  // The browser may refuse to copy when the answer came too long after the click.
  if (await writeClipboard(prompt)) toast(t("workflow.no_prompt_target"), { kind: "info" });
  else toast(t("workflow.no_prompt_target_copy"), {
    kind: "warn", action: { label: t("copy"), run: () => copyText(prompt, t("word.prompt")) },
  });
}

// ---------------------------------------------------------------- clipboard

export async function copyText(text, what) {
  const done = await writeClipboard(text);
  toast(done ? t("copy.done", { what }) : t("copy.failed"), { kind: done ? "ok" : "error" });
  return done;
}

async function writeClipboard(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // Plain http from another device has no clipboard API.
    const active = document.activeElement;
    const area = h("textarea", { class: "offscreen", readonly: "", value: text });
    document.body.append(area);
    area.select();
    const done = document.execCommand("copy");
    area.remove();
    active?.focus({ preventScroll: true });
    return done;
  }
}

// ---------------------------------------------------------------- favourites

export async function toggleFavorite(item) {
  if (!mayWrite()) return item.favorite;
  const installed = Boolean(item.file_name);
  try {
    let favorite;
    if (installed) {
      favorite = (await post(`models/${item.id}/update`, { favorite: !item.favorite })).model.favorite;
    } else {
      ({ favorite } = await post("favorites/set", {
        favorite: !item.favorite, model_id: item.model_id, name: item.name, type: item.type, creator: item.creator,
        base_model: item.base_model, thumb_url: item.thumb_url || item.preview?.thumb_url || "", nsfw_level: item.nsfw_level,
      }));
    }
    emit("favorite", { id: installed ? item.id : null, model_id: item.model_id, favorite });
    return favorite;
  } catch (err) {
    showError(err);
    return item.favorite;
  }
}

// ---------------------------------------------------------------- downloads

/** POST downloads/add; target {category, root_index, folder} is left out for the automatic folder. */
async function addDownloads(items, target = {}) {
  const answer = await post("downloads/add", { items, ...target });
  pollDownloads();
  return answer;
}

export async function startDownload(card) {
  if (!mayWrite()) return false;
  const item = { model_id: card.model_id, version_id: card.version_id, file_id: card.file_id };
  try {
    let answer = await addDownloads([item]);
    if (answer.choose.length) {
      const file = await chooseFile(answer.choose[0]);
      if (file === undefined) return false;
      item.file_id = file;
      answer = await addDownloads([item]);
    }
    return await settle(answer, item, card.name);
  } catch (err) {
    showError(err);
    return false;
  }
}

export async function addDownload(item, name, target) {
  return settle(await addDownloads([item], target), item, name, target);
}

/** What is left to ask or to say after one model was added → is it in the list? */
async function settle(answer, item, name, target) {
  let [skipped] = answer.skipped;
  if (skipped?.code === "needs_confirm") {
    const sure = await confirmDialog({
      title: t("unsafe.title"), text: t("unsafe.text", { name }), confirm: t("unsafe.confirm"), danger: true,
    });
    if (!sure) return false;
    [skipped] = (await addDownloads([{ ...item, confirm_unsafe: true }], target)).skipped;
  }
  if (skipped) toast(skipText(skipped.code), { kind: "info" });
  return !skipped;
}

/** Why downloads/add left something out: its own codes, or any error. */
export const skipText = (code) => (hasText(`skip.${code}`) ? t(`skip.${code}`) : errorText({ code }));

const chooseFile = ({ name, files }) => chooseDialog({
  title: t("files.choose"),
  text: name,
  options: files.map((file) => ({
    label: file.name, detail: fileFacts(file), badge: file.primary ? t("files.primary") : null, value: file.id,
  })),
});

export const fileFacts = (file) => [bytes(file.size), file.fp, file.format].filter(Boolean).join(" · ");

export async function startDownloads(cards) {
  if (!mayWrite()) return false;
  try {
    const answer = await addDownloads(cards.map(({ model_id, version_id }) => ({ model_id, version_id })));
    const { added, skipped, multi_file: several } = answer;
    const text = sentences(
      added.length ? t("batch.added", { n: added.length }) : t("batch.none"),
      skipped.length && t("batch.skipped", { n: skipped.length }),
      several.length && t("batch.several", { n: several.length }));
    const more = skipped.length + several.length > 0;
    toast(text, { kind: added.length ? "ok" : "info", action: more ? { label: t("view"), run: () => showBatch(answer) } : null });
    return true;
  } catch (err) {
    showError(err);
    return false;
  }
}

function showBatch({ skipped, multi_file: several }) {
  const list = (title, rows) => rows.length > 0 && h("section", { class: "namelist" }, h("h3", {}, title),
    h("ul", {}, rows.map(([name, note]) => h("li", {}, h("strong", {}, name), h("small", {}, note)))));
  openDialog({
    title: t("batch.title"),
    size: "s",
    body: [
      list(t("batch.skippedTitle"), skipped.map((item) => [item.name, skipText(item.code)])),
      list(t("batch.severalTitle"), several.map((item) => [item.name, item.file_name])),
    ],
  });
}

export async function openDownloadPanel(ref) {
  if (!mayWrite()) return;
  try {
    await (await parts.panel()).openDownloadPanel(ref);
  } catch (err) {
    showError(err);
  }
}

export const viewDownloads = () => ({ label: t("view"), run: () => leaveTo("#downloads") });

export const downloads = { rows: [], totals: { unfinished: 0, attention: 0, speed: 0 }, offline: false };
let revision = null;
let timer = 0;
let polling = null;
let askAgain = false;

export const downloadRow = (versionId) => downloads.rows.find((row) => row.version_id === versionId && row.kind === "download");

export function pollDownloads() {
  clearTimeout(timer);
  if (polling) {
    // The answer on its way may be older than what the caller has just changed.
    askAgain = true;
    return polling;
  }
  polling = poll().finally(() => {
    polling = null;
    if (askAgain) {
      askAgain = false;
      pollDownloads();
    }
  });
  return polling;
}

export function stopPolling() {
  clearTimeout(timer);
  askAgain = false;
}

async function poll() {
  let active = false;
  try {
    const answer = await get("downloads", { rev: revision });
    active = answer.active.length > 0;
    takeSnapshot(answer);
    // Chosen in another window or on another device.
    if (answer.nsfw_mode !== config.settings?.nsfw_mode) await reloadConfig();
  } catch (err) {
    if (err.code === "login_needed") return;
    if (err.code === "unreachable") downloads.offline = true;
    else console.error(err);
  }
  emit("downloads", downloads);
  if (!document.hidden) timer = setTimeout(pollDownloads, active ? 1000 : 10000);
}

function takeSnapshot({ rev, totals, active, rows }) {
  const first = revision === null;
  const before = new Set(downloads.rows.filter((row) => row.installed_id).map((row) => row.id));
  downloads.offline = false;
  downloads.totals = totals;
  if (rows) downloads.rows = rows;
  revision = rev;
  const byId = new Map(downloads.rows.map((row) => [row.id, row]));
  for (const numbers of active) Object.assign(byId.get(numbers.id) || {}, numbers);
  const arrived = downloads.rows.filter((row) => row.kind === "download" && row.installed_id && !before.has(row.id));
  if (!first) for (const category of new Set(arrived.map((row) => row.category))) emit("library", { category });
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) stopPolling();
  else if (config.access && config.access !== "login") pollDownloads();
});

// ---------------------------------------------------------------- 補齊資料與範例圖

export async function startRepair(target, nothing = t("repair.nothing")) {
  if (!mayWrite()) return false;
  try {
    const found = await post("repair/estimate", target);
    if (!found.models) {
      if (found.waits_for) toast(errorText(found.waits_for), { kind: "error", action: viewDownloads() });
      else if (found.in_work) toast(t("repair.inWork", { n: num(found.in_work) }), { kind: "info", action: viewDownloads() });
      else toast(nothing, { kind: "info" });
      return false;
    }
    const answer = found.models > ASK_ABOVE_MODELS ? await askRepair(found) : { others: false };
    if (!answer) return false;
    await post("repair", answer.others ? { ...target, unmatched: false, to_import: false } : target);
    pollDownloads();
    toast(t("repair.started", { n: num(found.models + (answer.others ? found.others : 0)) }), { action: viewDownloads() });
    return true;
  } catch (err) {
    showError(err);
    return false;
  }
}

/** → null, or {others}: whether the models that lack only something are wanted too. */
async function askRepair({ models, others, bytes_per_model: each, free }) {
  const text = h("p");
  const more = h("input", { type: "checkbox", on: { change: draw } });
  function draw() {
    const n = models + (more.checked ? others : 0);
    text.textContent = t("repair.estimate", { n: num(n), size: bytes(n * each), free: bytes(free) });
  }
  draw();
  const sure = await confirmDialog({
    title: t("repair"),
    body: [text, others > 0 && h("label", { class: "choice" }, more, h("span", { class: "choice-text" }, t("repair.others", { n: num(others) })))],
    confirm: t("repair.start"),
  });
  return sure ? { others: more.checked } : null;
}

// ---------------------------------------------------------------- model window

export async function openModel(target) {
  try {
    (await parts.model()).openModel(target);
  } catch (err) {
    showError(err);
  }
}

export const isModelAddress = (text) =>
  /^(https?:\/\/)?(www\.)?civitai\.(com|red|green)\/\S+$/i.test(text.trim()) || /^urn:air:\S+$/i.test(text.trim());

export async function openAddress(text) {
  try {
    const { model_id: modelId, version_id: versionId } = await post("civitai/parse", { text: text.trim() });
    await openModel({ modelId, versionId });
    return true;
  } catch (err) {
    showError(err);
    return false;
  }
}
