// 檔案與備註: the installed file and everything the user may write about it. Changes are saved by themselves.
// For a version that is not installed: which files CivitAI has.

import { copyText, fileFacts, openModel } from "../actions.js";
import { errorText, mediaUrl, upload } from "../api.js";
import { canWrite, categoryLabel, config, nsfwBlur, readOnlyReason } from "../config.js";
import { h, icon } from "../dom.js";
import { bytes, date, shorten, t } from "../i18n.js";
import { baseModelInput } from "../library/data.js";
import { emit, on } from "../store.js";
import { button } from "../ui/button.js";
import { tagEditor } from "../ui/chips.js";
import { errorState } from "../ui/state.js";
import { toast } from "../ui/toast.js";
import { attempt, changeFile, linkFile, repairModel } from "./commands.js";
import { createEdits } from "./edits.js";
import { createPart, waiting } from "./parts.js";

const TYPING = 800;
const TRAINING = ["trained_on", "resolution", "images", "epochs", "steps", "network_dim", "network_alpha", "comment"];

export function createFile(win) {
  const el = h("div", { class: "file" });
  const drawOther = createPart(el);
  // The page of the installed file: {el, id, edits, update(card), leave()}
  let form = null;

  function update() {
    const { model } = win;
    const { card, info, version, errors } = model;
    if (card) {
      if (form?.id !== card.id) {
        form?.leave();
        form = createForm(win, card);
      }
      form.update(card);
      drawOther(card.id, () => [form.el]); // complete by now: the focus stays on the same button
      return;
    }
    leave();
    const installed = version?.installed.length > 0;
    const failed = errors.info || (installed && errors.card);
    drawOther([info?.id, version, failed?.code], () => {
      if (failed) return [errorState(failed, () => model.reload())];
      return info && !installed ? online(version) : [waiting()];
    });
  }

  function leave() {
    form?.leave();
    form = null;
  }

  return { el, update, leave, save: () => (form ? form.edits.save() : Promise.resolve(true)) };
}

const online = (version) => [
  h("p", { class: "hint" }, t("model.file.notInstalled")),
  h("ul", { class: "filelist" }, (version?.files || []).map((file) => h("li", {},
    h("span", {}, file.name, " ", file.primary && h("span", { class: "tag" }, t("files.primary"))), h("small", {}, fileFacts(file))))),
];

function createForm(win, first) {
  let card = first;
  let left = false;
  const status = h("div", { class: "file-status", role: "status" });
  const fields = h("fieldset", { class: "file-fields" });
  const side = h("div", { class: "file-side" });
  const head = h("div", { class: "file-head" });
  const drawSide = createPart(side);
  const drawHead = createPart(head);
  const el = h("div", { class: "file-page" }, side, h("div", { class: "file-main" }, head, fields, status));

  const edits = createEdits(first.id, {
    onSaved(saved) {
      // The window may show another model by now; the library still has to know.
      if (left) emit("library", { category: saved.category });
      else win.changed(saved);
    },
    onState(state, err) {
      if (state === "failed") {
        status.replaceChildren(h("span", { class: "is-bad" }, icon("warning"), t("model.file.failed", { reason: errorText(err) })),
          button(t("retry"), { icon: "refresh", onClick: edits.save }));
      } else status.replaceChildren(h("span", { class: "muted" }, t(`model.file.${state}`)));
    },
  });

  // After a new login the text that was refused goes through by itself.
  const off = on("config", () => { if (edits.waiting && config.access !== "login") edits.save(); });

  function update(next) {
    card = next;
    const { preview, abs_path: path, size, companions, offline } = card;
    drawHead([win.model.modelId, win.model.version?.installed, offline], () => headOf(win, card));
    drawSide([preview, path, size, companions, offline, isHidden(win, card)], () => sideOf(win, card));
    fields.disabled = offline || !canWrite();
    for (const field of fields.children) field.update(card);
  }

  async function reset(name) {
    edits.set(name, null);
    if (await edits.save()) drawFields();
  }

  function drawFields() {
    const value = (name) => edits.value(name, card);
    const all = [
      field("trigger_words", "trained_words", tagEditor({
        values: value("trigger_words"), label: t("word.trigger"), placeholder: t("tags.placeholder"),
        onChange: (words) => edits.set("trigger_words", words),
      }), t("model.file.wordsHint")),
      card.category === "loras" && strengths(),
      field("notes", null, h("textarea", {
        class: "input", rows: 6, id: "model-notes", value: value("notes"), placeholder: t("model.file.notesHint"),
        on: { input: (event) => edits.set("notes", event.target.value, TYPING), change: edits.save },
      })),
      field("tags", "tags", tagEditor({
        values: value("tags"), label: t("model.file.tags"), placeholder: t("tags.placeholder"),
        onChange: (tags) => edits.set("tags", tags),
      })),
      field("base_model", "base_model", baseModel()),
    ].filter(Boolean);
    fields.replaceChildren(...all);
    for (const item of all) item.update(card);
  }

  /** One value with its name and, when the user has changed it, the way back to what CivitAI says. */
  function field(name, userKey, control, hint) {
    const back = userKey && h("button", { class: "link", type: "button", on: { click: () => reset(name) } }, t("model.file.reset"));
    const box = h("div", { class: "field" },
      h("div", { class: "file-label" }, h("label", { for: control.id || null }, t(`model.file.${name}`)), back), control,
      hint && h("span", { class: "hint" }, hint));
    box.update = ({ user, model_id: modelId }) => { if (back) back.hidden = !modelId || !(userKey in user); };
    return box;
  }

  function strengths() {
    const input = (name) => h("label", { class: "field" }, h("span", { class: "field-label" }, t(`model.file.${name}`)), h("input", {
      class: "input", type: "number", step: 0.05, min: -100, max: 100, value: edits.value(name, card) ?? "", placeholder: "1",
      on: {
        input({ target }) {
          if (target.validity.valid) edits.set(name, target.value === "" ? null : Number(target.value), TYPING);
        },
        change: ({ target }) => target.reportValidity() && edits.save(),
      },
    }));
    const box = h("div", { class: "file-strengths" }, input("strength_model"), input("strength_clip"),
      h("span", { class: "hint" }, t("model.file.strengthHint")));
    box.update = () => {};
    return box;
  }

  const baseModel = () => h("div", {}, baseModelInput(card.category, {
    value: edits.value("base_model", card) || "",
    aria: { label: t("model.file.base_model") },
    on: { change: (event) => edits.set("base_model", event.target.value.trim() || null) },
  }));

  async function leave() {
    left = true;
    off();
    if (await edits.save()) return;
    toast(t("model.file.lost", { name: shorten(card.title) }), {
      kind: "error",
      action: {
        label: t("model.file.back"),
        run: () => openModel({ entryId: card.id, modelId: card.model_id, versionId: card.version_id, tab: "file" }),
      },
    });
  }

  drawFields();
  if (edits.waiting) edits.save();
  return { el, id: first.id, edits, update, leave };
}

function headOf(win, card) {
  const files = win.model.version?.installed || [];
  return [
    !canWrite() && h("div", { class: "file-note" }, icon("lock"), h("p", {}, readOnlyReason())),
    files.length > 1 && h("div", { class: "chips", role: "group", aria: { label: t("files.label") } }, files.map((file) => h("button", {
      class: "chip", type: "button", title: file.name, aria: { pressed: String(file.id === card.id) },
      on: { click: () => win.model.chooseFile(file.id) },
    }, h("span", { class: "chip-label" }, file.name)))),
    card.offline && h("div", { class: "file-note" }, icon("offline"), h("p", {}, t("drive.offlineReason"))),
    !win.model.modelId && !card.offline && h("div", { class: "file-note" }, icon("info"),
      h("p", {}, h("strong", {}, t("model.file.unknown")), " ", t("model.file.unknownText")),
      h("div", { class: "file-buttons" },
        button(t("repair"), { kind: "primary", icon: "images", write: true, onClick: () => repairModel(win) }),
        button(t("link"), { icon: "link", write: true, onClick: () => linkFile(win) }))),
  ];
}

function sideOf(win, card) {
  const { header } = card;
  const training = TRAINING.filter((name) => header[name]).map((name) => [t(`model.training.${name}`), header[name]]);
  if (header.tags) training.push([t("model.training.tags"), header.tags.join(", ")]);
  return [
    coverOf(win, card),
    facts([
      [t("model.file.name"), card.file_name],
      [t("model.file.place"), h("span", {}, card.abs_path, " ", h("button", {
        class: "link", type: "button", aria: { label: t("model.file.copyPlace") }, on: { click: () => copyText(card.abs_path, t("model.file.place")) },
      }, t("copy")))],
      [t("model.file.size"), bytes(card.size)],
      [t("category"), categoryLabel(card.category)],
      [t("model.file.downloaded"), date(card.download_date)],
      [t("model.file.companions"), card.companions.join("\n")],
    ]),
    training.length > 0 && h("details", {}, h("summary", {}, t("model.training")), facts(training)),
    h("div", { class: "file-buttons" },
      button(t("rename"), { icon: "edit", write: true, disabled: card.offline, onClick: () => changeFile(win, "renameModel") }),
      button(t("move"), { icon: "move", write: true, disabled: card.offline, onClick: () => changeFile(win, "moveModels") })),
  ];
}

const facts = (rows) => h("dl", { class: "file-facts" }, rows.filter(([, value]) => value).map(([name, value]) => [
  h("dt", {}, name), h("dd", {}, value)]));

const isHidden = (win, card) => nsfwBlur(card.nsfw_level) && !win.revealed;

function coverOf(win, card) {
  const input = h("input", {
    type: "file", hidden: true, accept: "image/png,image/jpeg,image/webp,image/gif,image/avif,video/mp4,video/webm",
    on: { change: () => input.files[0] && send(input.files[0]) },
  });
  const change = button(t(card.preview ? "model.cover.change" : "model.cover.add"), {
    icon: "upload", write: true, disabled: card.offline, onClick: () => input.click(),
  });

  async function send(file) {
    const data = new FormData();
    data.append("file", file);
    change.setAttribute("aria-busy", "true");
    const done = await attempt(async () => win.changed((await upload(`models/${card.id}/cover`, data)).model));
    change.removeAttribute("aria-busy");
    if (done) toast(t("model.cover.done"));
  }

  const picture = card.preview && h("img", {
    alt: t("model.cover"), src: mediaUrl(card.preview.url), on: { error: () => picture.replaceWith(icon("image")) },
  });
  return h("div", { class: "file-cover" },
    h("div", { class: ["file-picture", isHidden(win, card) && "is-blurred"] }, picture || icon("image")),
    input, change);
}
