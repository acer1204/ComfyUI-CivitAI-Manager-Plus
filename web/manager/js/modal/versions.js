// 版本: all versions of the model, what is installed of them and what can be done with each.

import { downloadRow } from "../actions.js";
import { problemText } from "../downloads/state.js";
import { h, icon } from "../dom.js";
import { bytes, date, t } from "../i18n.js";
import { moreButton } from "../ui/menu.js";
import { countExamples } from "../ui/progress.js";
import { errorState } from "../ui/state.js";
import { isAvailable, versionMenu } from "./commands.js";
import { createDownloadButton, createPart, waiting } from "./parts.js";

export function createVersions(win) {
  const el = h("div", { class: "versions" });
  const draw = createPart(el);
  // version id → its download button; they move while the list stays
  let buttons = new Map();

  function update() {
    const { model } = win;
    const { info, versionId, errors } = model;
    const problems = info?.versions.map((version) => problemOf(version));
    draw([info?.id, info?.versions, versionId, problems, errors.info?.code], () => {
      buttons = new Map();
      if (info) return [list(info, versionId)];
      if (errors.info) return [errorState(errors.info, () => model.reload())];
      return [waiting()];
    });
    for (const [version, button] of buttons) button.show({ model_id: info.id, version_id: version.id, name: info.name });
  }

  function list(info, shown) {
    const newer = newerVersions(info.versions);
    return h("ul", {}, info.versions.map((version) => {
      const installed = version.installed.length > 0;
      const problem = problemOf(version);
      let main = null;
      if (isAvailable(info, version)) {
        main = createDownloadButton({ kind: newer.has(version) ? "primary" : "plain" });
        buttons.set(version, main);
      }
      return h("li", { class: ["version", version.id === shown && "is-shown"] },
        h("div", { class: "version-text" },
          h("div", { class: "version-name" },
            h("button", { type: "button", title: t("model.version.show"), on: { click: () => show(version) } }, version.name),
            installed && h("span", { class: "tag tag-ok" }, t("installed")),
            newer.has(version) && h("span", { class: "tag tag-accent" }, t("model.version.newer")),
            version.paid && !installed && h("span", { class: "tag" }, t("model.version.paid")),
            version.gone && h("span", { class: "tag" }, t("model.gone"))),
          h("p", { class: "muted" }, factsOf(version)),
          problem && h("p", { class: "is-bad" }, icon("warning"), problem)),
        main,
        moreButton(() => versionMenu(win, version)));
    }));
  }

  function show(version) {
    win.model.choose(version.id);
    win.openTab("images");
  }

  return { el, update };
}

function problemOf(version) {
  const row = downloadRow(version.id);
  return row?.status === "attention" ? problemText(row) : null;
}

function factsOf({ base_model: base, published_at: day, files, examples, images_count: images }) {
  const file = files.find((item) => item.primary) || files[0];
  return [
    base,
    date(day),
    file && bytes(file.size),
    files.length > 1 && t("model.version.files", { n: files.length }),
    examples?.saved ? t("examples.count", countExamples(examples))
      : images > 0 && t("model.imagesCount", { n: images }),
  ].filter(Boolean).join(" · ");
}

/** The newest version of every base model, when an older one of the same base model is installed. */
function newerVersions(versions) {
  const newest = new Map();
  for (const version of versions) {
    const { base_model: base, published_at: day } = version;
    if (!(newest.get(base)?.published_at > day)) newest.set(base, version);
  }
  const installed = new Set(versions.filter((version) => version.installed.length).map((version) => version.base_model));
  return new Set([...newest.values()].filter((version) => !version.installed.length && installed.has(version.base_model)));
}
