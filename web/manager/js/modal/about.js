// 說明: what the author wrote about the model and about the shown version.

import { nsfwBlur } from "../config.js";
import { h } from "../dom.js";
import { date, num, t } from "../i18n.js";
import { renderRichText } from "../ui/richtext.js";
import { errorState, stateBox } from "../ui/state.js";
import { createPart, waiting } from "./parts.js";

export function createAbout(win) {
  const el = h("div", { class: "about" });
  const draw = createPart(el);

  function update() {
    const { model } = win;
    const { info, version, errors } = model;
    draw([info?.id, version, info?.description_html, info?.stats, errors.info?.code, isHidden(win)], () => {
      if (info) return content(info, version);
      if (errors.info) return [errorState(errors.info, () => model.reload())];
      return [waiting()];
    });
  }

  function content(info, version) {
    const facts = [
      version?.published_at && t("model.about.published", { date: date(version.published_at) }),
      info.stats.downloads > 0 && t("model.about.downloads", { n: num(info.stats.downloads) }),
      info.stats.likes > 0 && t("model.about.likes", { n: num(info.stats.likes) }),
    ].filter(Boolean).join(" · ");
    const nothing = !info.description_html && !version?.description_html;
    return [
      facts && h("p", { class: "muted" }, facts),
      info.tags.length > 0 && h("div", { class: "about-tags" }, info.tags.map((tag) => h("span", { class: "tag" }, tag))),
      version?.description_html && part(t("model.about.version", { name: version.name }), version.description_html),
      info.description_html && part(t("model.about.model"), info.description_html),
      nothing && stateBox({ icon: "note", title: t("model.about.none") }),
    ];
  }

  const part = (title, html) => h("section", {}, h("h3", {}, title), renderRichText(html, { reveal: isHidden(win) && reveal }));

  function reveal() {
    win.revealed = true;
    win.update();
  }

  return { el, update };
}

/** The pictures of a text have no level. An adult model or example image speaks for them; until that is known they stay covered. */
function isHidden({ model: { info, pictures }, revealed }) {
  const known = info && pictures && !info.nsfw;
  return !revealed && nsfwBlur(known ? Math.max(0, ...pictures.images.map((image) => image.nsfw_level)) : Infinity);
}
