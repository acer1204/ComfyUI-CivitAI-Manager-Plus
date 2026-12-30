// openSettings(part): the settings dialog. Three choices, the storage of example images, and 進階 (closed).
// Every change is saved at once. part "key" or "password" puts the focus there.

import { ApiError, errorText, get, post } from "./api.js";
import { canWrite, config, readOnlyReason, reloadConfig, saveSettings } from "./config.js";
import { h } from "./dom.js";
import { continueWithKey } from "./downloads/state.js";
import { bytes, num, t } from "./i18n.js";
import "./i18n/settings.js";
import { ui } from "./store.js";
import { button } from "./ui/button.js";
import { segmented } from "./ui/chips.js";
import { confirmDialog, openDialog } from "./ui/dialog.js";
import { showKeys } from "./ui/keys.js";
import { slider } from "./ui/slider.js";
import { toast } from "./ui/toast.js";

const KEY_PAGE = "https://civitai.com/user/account";
const TEMPLATES = ["{base_model}/{author}", ""];
const CUSTOM = "custom";
const TOKENS = ["base_model", "author", "model_name", "version_name", "type", "first_tag"];

export function openSettings(part) {
  const password = passwordRow();
  const dialog = openDialog({
    title: t("settings"),
    class: "settings",
    body: [
      !canWrite() && h("p", { class: "settings-locked" }, readOnlyReason()),
      h("fieldset", { disabled: !canWrite() },
        keyRow(), nsfwRow(), password),
      storageRow(),
      h("details", {}, h("summary", {}, t("settings.advanced")),
        h("fieldset", { disabled: !canWrite() },
          folderRow(), parallelRow(),
          textRow("examples_dir", { hint: t("settings.examples_dir.hint"), placeholder: config.examples_dir }),
          choiceRow("page_size", [20, 50, 100].map((size) => ({ value: size, label: String(size) }))),
          textRow("proxy", { placeholder: "http://127.0.0.1:7890" }),
          languageRow())),
      h("p", { class: "settings-foot" }, `LoRA Manager Plus ${config.version}`,
        h("button", { class: "link", type: "button", on: { click: showKeys } }, t("keys"))),
    ],
  });
  if (part === "key") dialog.el.querySelector("#setting-key").focus();
  if (part === "password") password.querySelector(".btn").focus();
}

function row(title, hint, ...control) {
  return h("div", { class: "setting" },
    h("div", { class: "setting-text" }, h("h3", {}, title), hint && h("div", { class: "hint" }, hint)),
    h("div", { class: "setting-control" }, control));
}

/** Saves one value and says so beside the control. Returns true when it is saved. */
async function save(patch, note) {
  note.className = "setting-note";
  try {
    await saveSettings(patch);
    note.textContent = t("settings.saved");
    return true;
  } catch (err) {
    note.classList.add("is-bad");
    note.textContent = errorText(err);
    return false;
  }
}

const createNote = () => h("span", { class: "setting-note", role: "status" });

// ---------------------------------------------------------------- the three visible ones

function keyRow() {
  const note = createNote();
  const input = h("input", {
    class: "input", id: "setting-key", type: "password", autocomplete: "off", spellcheck: false,
    placeholder: t("settings.key.placeholder"), aria: { label: t("settings.key") },
  });
  const state = h("p");
  const remove = button(t("settings.key.remove"), { kind: "quiet", onClick: () => store("") });

  function show() {
    state.textContent = t(`settings.key.${config.api_key_source || "none"}`);
    state.classList.toggle("is-ok", config.has_api_key);
    remove.hidden = config.api_key_source !== "settings";
  }
  async function store(key) {
    input.readOnly = true;
    if (await save({ civitai_api_key: key }, note)) {
      input.value = "";
      if (key) continueWithKey();
    }
    input.readOnly = false;
    show();
  }
  const storeTyped = () => { if (input.value.trim() && !input.readOnly) store(input.value.trim()); };
  input.addEventListener("change", storeTyped);
  input.addEventListener("paste", () => setTimeout(storeTyped));
  show();
  return row(t("settings.key"), [state, h("a", { class: "link", href: KEY_PAGE, target: "_blank", rel: "noopener noreferrer" }, t("settings.key.get"))],
    input, h("div", { class: "setting-line" }, note, remove));
}

function nsfwRow() {
  const note = createNote();
  const control = segmented({
    label: t("settings.nsfw"),
    value: config.settings.nsfw_mode,
    options: ["hide", "blur", "show"].map((value) => ({ value, label: t(`settings.nsfw.${value}`) })),
    onChange: (value) => save({ nsfw_mode: value }, note),
  });
  return row(t("settings.nsfw"), t("settings.nsfw.hint"), control, note);
}

function passwordRow() {
  const control = h("div", { class: "setting-buttons" });
  const state = h("p");
  function show() {
    state.textContent = t(config.has_password ? "settings.password.on" : "settings.password.off");
    control.replaceChildren(...(config.has_password ? [
      button(t("settings.password.change"), { icon: "key", onClick: () => askPassword(show) }),
      button(t("settings.password.remove"), { icon: "unlink", kind: "quiet", onClick: () => removePassword(show) }),
      button(t("settings.password.logout"), { icon: "logout", kind: "quiet", onClick: logout }),
    ] : [button(t("settings.password.set"), { icon: "lock", onClick: () => askPassword(show) })]));
  }
  show();
  return row(t("settings.password"), state, control);
}

function passwordField(label, autocomplete) {
  const input = h("input", { class: "input", type: "password", autocomplete });
  return { input, el: h("label", { class: "field" }, h("span", { class: "field-label" }, label), input) };
}

function askPassword(done) {
  const current = config.has_password && passwordField(t("settings.password.current"), "current-password");
  const fresh = passwordField(t("settings.password.new"), "new-password");
  const again = passwordField(t("settings.password.again"), "new-password");
  const dialog = openDialog({
    title: t(config.has_password ? "settings.password.change" : "settings.password.set"),
    size: "s",
    body: [h("p", {}, t("settings.password.explain")), current && current.el, fresh.el, again.el],
    actions: [{ label: t("cancel") }, {
      label: t("save"), kind: "primary", write: true,
      async run() {
        if (fresh.input.value !== again.input.value) throw new ApiError("password_differs");
        await post("access/password", { new: fresh.input.value, current: current ? current.input.value : undefined });
        await reloadConfig();
        done();
        toast(t("settings.password.done"));
      },
    }],
  });
  (current || fresh).input.focus();
  again.input.addEventListener("keydown", (event) => { if (event.key === "Enter") dialog.buttons[1].click(); });
}

function removePassword(done) {
  const current = passwordField(t("settings.password.current"), "current-password");
  const dialog = openDialog({
    title: t("settings.password.remove"),
    size: "s",
    body: [h("p", {}, t("settings.password.removeText")), current.el],
    actions: [{ label: t("cancel") }, {
      label: t("settings.password.remove"), kind: "danger", write: true,
      async run() {
        await post("access/password", { new: "", current: current.input.value });
        await reloadConfig();
        done();
        toast(t("settings.password.removed"));
      },
    }],
  });
  current.input.focus();
  current.input.addEventListener("keydown", (event) => { if (event.key === "Enter") dialog.buttons[1].click(); });
}

async function logout() {
  try {
    await post("access/logout");
    location.reload();
  } catch (err) {
    toast(errorText(err), { kind: "error" });
  }
}

// ---------------------------------------------------------------- storage

function storageRow() {
  const facts = h("div", { class: "storage" }, h("p", { class: "hint" }, t("settings.storage.counting")));

  async function load() {
    try {
      show(await get("storage"));
    } catch (err) {
      facts.replaceChildren(h("p", { class: "hint is-bad" }, errorText(err)));
    }
  }

  function show({ bytes: size, versions, free, orphans, blocked }) {
    const loose = orphans.reduce((sum, item) => sum + item.bytes, 0);
    const none = t(blocked ? "settings.storage.looseUnknown" : "settings.storage.looseNone");
    facts.replaceChildren(
      h("dl", { class: "facts" },
        h("dt", {}, t("settings.storage.used")), h("dd", {}, t("settings.storage.usedValue", { size: bytes(size), n: num(versions) })),
        h("dt", {}, t("settings.storage.free")), h("dd", {}, bytes(free)),
        h("dt", {}, t("settings.storage.loose")),
        h("dd", {}, orphans.length ? t("settings.storage.looseValue", { size: bytes(loose), n: num(orphans.length) }) : none)),
      ...(blocked ? [h("p", { class: "hint" }, errorText(blocked))] : []),
      ...(orphans.length ? [button(t("trash.move"), { icon: "trash", write: true, onClick: () => clean(orphans, loose) })] : []));
  }

  async function clean(orphans, loose) {
    const done = await confirmDialog({
      title: t("settings.storage.cleanTitle"),
      text: t("settings.storage.cleanText", { size: bytes(loose) }),
      body: h("ul", { class: "filelist" }, orphans.map((item) => h("li", {}, h("span", {}, item.name), h("small", {}, bytes(item.bytes))))),
      confirm: t("trash.move"),
      danger: true,
      run: () => post("storage/cleanup", { versions: orphans.map(({ model_id, version_id }) => ({ model_id, version_id })) }),
    });
    if (done) await load();
  }

  load();
  return row(t("settings.storage"), null, facts);
}

// ---------------------------------------------------------------- 進階

function folderRow() {
  const note = createNote();
  const saved = config.settings.path_template;
  const choice = h("select", { class: "input", aria: { label: t("settings.path") } },
    h("option", { value: TEMPLATES[0] }, t("settings.path.standard")),
    h("option", { value: TEMPLATES[1] }, t("settings.path.flat")),
    h("option", { value: CUSTOM }, t("settings.path.custom")));
  const own = h("input", { class: "input", type: "text", value: saved, spellcheck: false, autocomplete: "off", aria: { label: t("settings.path.custom") } });
  const tokens = h("div", { class: "chips" }, TOKENS.map((token) => h("button", {
    class: "chip", type: "button",
    on: { click: () => { own.setRangeText(`{${token}}`, own.selectionStart, own.selectionEnd, "end"); own.focus(); } },
  }, t(`settings.token.${token}`))));
  const custom = h("div", { class: "setting-custom" }, own, tokens);

  choice.value = TEMPLATES.includes(saved) ? saved : CUSTOM;
  custom.hidden = choice.value !== CUSTOM;
  choice.addEventListener("change", () => {
    custom.hidden = choice.value !== CUSTOM;
    if (choice.value === CUSTOM) own.focus();
    else {
      own.value = choice.value;
      save({ path_template: choice.value }, note);
    }
  });
  // A click on a token button is still part of typing.
  custom.addEventListener("focusout", (event) => {
    if (!custom.contains(event.relatedTarget) && own.value !== config.settings.path_template) save({ path_template: own.value }, note);
  });
  return row(t("settings.path"), t("settings.path.hint"), choice, custom, note);
}

function parallelRow() {
  const note = createNote();
  const value = h("output", {}, config.settings.max_concurrent);
  const control = slider({
    label: value, min: 1, max: 5, value: config.settings.max_concurrent,
    onInput: (next) => { value.textContent = next; },
    onChange: (next) => save({ max_concurrent: next }, note),
  });
  control.querySelector("input").setAttribute("aria-label", t("settings.max_concurrent"));
  return row(t("settings.max_concurrent"), null, control, note);
}

function textRow(key, { hint = null, placeholder }) {
  const note = createNote();
  const input = h("input", {
    class: "input", type: "text", value: config.settings[key], placeholder, spellcheck: false, autocomplete: "off",
    aria: { label: t(`settings.${key}`) }, on: { change: store },
  });
  async function store() {
    const typed = input.value;
    // The answer can be another one: in a folder with other files the images get a subfolder.
    if (await save({ [key]: typed.trim() }, note) && input.value === typed) input.value = config.settings[key];
  }
  return row(t(`settings.${key}`), hint, input, note);
}

function choiceRow(key, options) {
  const note = createNote();
  return row(t(`settings.${key}`), null, segmented({
    label: t(`settings.${key}`), value: config.settings[key], options, onChange: (value) => save({ [key]: value }, note),
  }), note);
}

function languageRow() {
  const note = createNote();
  return row(t("settings.language"), null, segmented({
    label: t("settings.language"),
    value: config.settings.language,
    options: [{ value: "zh-TW", label: "繁體中文" }, { value: "en", label: "English" }],
    async onChange(language) {
      if (!(await save({ language }, note))) return;
      ui.set("lang", language);
      location.reload();
    },
  }), note);
}
