// 範例圖: the large picture, the small ones below it, and beside it what the picture was made with.

import { copyText, openPage, sendPrompt, showError } from "../actions.js";
import { mediaUrl, post } from "../api.js";
import { mediaBlocked, nsfwBlur } from "../config.js";
import { h, icon, setAria } from "../dom.js";
import { t } from "../i18n.js";
import { imageOnCivitai } from "../items.js";
import { button } from "../ui/button.js";
import { openLayer } from "../ui/layers.js";
import { moreButton } from "../ui/menu.js";
import { errorState, stateBox } from "../ui/state.js";
import { toast } from "../ui/toast.js";
import { repairModel } from "./commands.js";
import { createPart, waiting } from "./parts.js";
import { createStage } from "./stage.js";

export function createImages(win) {
  const stage = createStage({ step, open: enlarge, reveal });
  const strip = h("div", { class: "strip", role: "group", aria: { label: t("model.tab.images") } });
  const count = h("span", { class: "strip-count", role: "status" });
  const texts = h("div", { class: "shot-texts" });
  const actions = h("div", { class: "shot-actions" });
  const viewer = h("div", { class: "images" }, stage.el, h("div", { class: "shot-side" }, texts, actions),
    h("div", { class: "images-strip" }, strip, count));
  const el = h("div", { class: "images-box" });
  const drawTexts = createPart(texts);
  const drawActions = createPart(actions);
  let images = [];
  let at = 0;
  // The small pictures of the strip. One that is there stays while its file is being saved under another address.
  let thumbs = new Map();
  // What the large picture shows now.
  let shown = "";
  // The full screen while it is open: {close, count}
  let full = null;

  function update() {
    const { model } = win;
    const { pictures, errors, info } = model;
    if (pictures?.images.length) {
      const before = images[at];
      images = pictures.images;
      // More pictures may have arrived: the shown one keeps its place on the screen.
      at = Math.max(0, before ? images.findIndex((image) => keyOf(image) === keyOf(before)) : 0);
      if (el.firstChild !== viewer) el.replaceChildren(viewer);
      draw();
      return;
    }
    images = [];
    if (pictures || (info && !info.versions.length)) el.replaceChildren(nothing(model));
    else if (errors.pictures) el.replaceChildren(errorState(errors.pictures, () => model.reload()));
    else if (!el.firstElementChild?.classList.contains("model-wait")) el.replaceChildren(waiting());
  }

  const nothing = ({ card, pictures }) => stateBox({
    icon: "images", title: t("model.image.none"), text: t(pictures?.examples ? "model.image.noneText" : "model.image.noneYet"),
    actions: card && !card.offline && !pictures?.examples ? [{ label: t("repair"), icon: "images", write: true, run: () => repairModel(win) }] : [],
  });

  function draw() {
    const image = images[at];
    const place = `${at + 1} / ${images.length}`;
    count.textContent = place;
    if (full) full.count.textContent = place;

    const now = JSON.stringify([win.model.versionId, keyOf(image), isHidden(image)]);
    if (now !== shown) {
      shown = now;
      const around = images.length > 1 ? [images.at(at - 1), images[(at + 1) % images.length]] : [];
      stage.show(image, { label: nameOf(at), hidden: isHidden(image), around: around.filter((item) => !isHidden(item)) });
    }
    drawStrip();
    drawTexts([keyOf(image), image.meta, image.online], () => textsOf(image));
    drawActions([keyOf(image), image.url, image.meta, win.model.card?.id, win.model.card?.offline], () => actionsOf(image));
  }

  const isHidden = (image) => nsfwBlur(image.nsfw_level) && !win.revealed;
  const nameOf = (i) => t("model.image.name", { n: i + 1 });

  function step(delta) {
    choose((at + delta + images.length) % images.length);
  }

  function choose(i) {
    at = i;
    draw();
  }

  function reveal() {
    win.revealed = true;
    draw();
  }

  // -------------------------------------------------------------- the small pictures

  function thumb(image, id) {
    const broken = () => icon(image.type === "video" ? "play" : "image");
    const item = h("button", {
      class: ["strip-item", isHidden(image) && "is-blurred"], type: "button", on: { click: () => choose([...strip.children].indexOf(item)) },
    },
    !image.thumb_url || mediaBlocked(image.thumb_url) ? broken() : h("img", {
      alt: "", loading: "lazy", decoding: "async", src: mediaUrl(image.thumb_url),
      on: {
        error(event) {
          event.target.replaceWith(broken());
          thumbs.delete(id);
        },
      },
    }),
    image.type === "video" && h("span", { class: "strip-video" }, icon("play")));
    return item;
  }

  function drawStrip() {
    thumbs = new Map(images.map((image) => {
      const id = `${keyOf(image)} ${isHidden(image)}`;
      return [id, thumbs.get(id) || thumb(image, id)];
    }));
    const items = [...thumbs.values()];
    if (items.length !== strip.children.length || items.some((item, i) => item !== strip.children[i])) {
      const focused = strip.contains(document.activeElement);
      strip.replaceChildren(...items);
      if (focused) items[at].focus({ preventScroll: true });
    }
    items.forEach((item, i) => {
      setAria(item, { label: nameOf(i), current: i === at ? "true" : null });
      // One stop for the Tab key; ← and → do the rest.
      item.tabIndex = i === at ? 0 : -1;
      item.classList.toggle("is-missing", win.model.pictures.examples !== null && !images[i].saved);
    });
    const item = items[at];
    if (strip.contains(document.activeElement)) item.focus({ preventScroll: true });
    strip.scrollLeft = item.offsetLeft - (strip.clientWidth - item.offsetWidth) / 2;
  }

  // -------------------------------------------------------------- beside the picture

  function textsOf(image) {
    const { meta } = image;
    const values = valuesOf(image).map(([name, value]) => h("span", { class: "tag" }, h("span", { class: "muted" }, name), String(value)));
    return [
      meta?.prompt ? textBox(t("word.prompt"), meta.prompt) : !image.own && h("p", { class: "hint" }, t("model.image.noPrompt")),
      meta?.negative_prompt && textBox(t("param.negative_prompt"), meta.negative_prompt),
      values.length > 0 && h("div", { class: "shot-values" }, values),
      !image.online && h("p", { class: "hint" }, t(image.own ? "model.image.own" : "model.image.onlyHere")),
    ];
  }

  function actionsOf(image) {
    const { card } = win.model;
    const { meta } = image;
    return [
      meta?.prompt && button(t("model.image.apply"), { icon: "send", kind: "primary", onClick: () => sendPrompt(image, card) }),
      card && image.image_id && button(t("model.image.cover"), { write: true, disabled: card.offline, onClick: () => setCover(image) }),
      moreButton(() => [
        { label: t("model.image.open"), icon: "external", run: () => openPage(mediaUrl(image.url)) },
        image.saved && { label: t("model.image.download"), icon: "download", run: () => h("a", { href: mediaUrl(image.url), download: "" }).click() },
        meta && { label: t("model.image.copyAll"), icon: "copy", run: () => copyText(allOf(image), t("model.image.allWord")) },
        image.image_id && image.online && imageOnCivitai(image.image_id),
      ], { kind: "plain" }),
    ];
  }

  async function setCover(image) {
    const { card, versionId } = win.model;
    try {
      win.changed((await post(`models/${card.id}/cover`, { version_id: versionId, image_id: image.image_id })).model);
      toast(t("model.cover.done"));
    } catch (err) {
      showError(err);
    }
  }

  // -------------------------------------------------------------- full screen

  /** The same large picture, moved above everything. A second click brings it back. */
  function enlarge() {
    if (full) {
      full.close();
      return;
    }
    const place = h("span", { class: "full-count" }, count.textContent);
    const layer = openLayer(h("div", { class: "full", role: "dialog", tabindex: -1, aria: { modal: "true", label: t("model.image.full") } },
      stage.el, place, button(t("close"), { icon: "close", iconOnly: true, class: "full-close", onClick: () => layer.close() })), {
      kind: "viewer",
      onClose() {
        full = null;
        viewer.prepend(stage.el);
        stage.focus();
      },
    });
    full = { close: layer.close, count: place };
  }

  function onKey(event) {
    if (images.length < 2 || (event.key !== "ArrowLeft" && event.key !== "ArrowRight")) return;
    // A menu or a dialog lies above the picture.
    if (stage.el.closest(".layer").inert) return;
    event.preventDefault();
    step(event.key === "ArrowLeft" ? -1 : 1);
  }

  function leave() {
    full?.close();
    images = [];
    thumbs = new Map();
    at = 0;
    shown = "";
    stage.clear();
  }

  return { el, update, onKey, leave };
}

const keyOf = (image) => image.image_id || image.uuid || image.url;

function textBox(label, text) {
  return h("section", { class: "shot-text" },
    h("header", {}, h("h3", {}, label), h("button", { class: "link", type: "button", aria: { label: t("model.image.copyText", { label }) },
      on: { click: () => copyText(text, label) } }, t("copy"))),
    h("p", {}, text));
}

function valuesOf({ meta, width, height }) {
  const known = meta || {};
  const size = [known.width || width, known.height || height];
  return [
    [t("param.steps"), known.steps],
    [t("param.cfg_scale"), known.cfg_scale],
    [t("param.comfy_sampler"), known.sampler],
    [t("param.seed"), known.seed],
    [t("model.value.size"), size[0] && size[1] ? `${size[0]} x ${size[1]}` : null],
    [t("model.value.model"), known.model],
    [t("model.value.denoise"), known.denoise],
    [t("model.value.clipSkip"), known.clip_skip],
    [t("model.value.hires"), [known.hires_upscaler, known.hires_upscale && `x${known.hires_upscale}`,
      known.hires_steps && `${known.hires_steps} steps`].filter(Boolean).join(" ")],
  ].filter(([, value]) => value !== null && value !== undefined && value !== "");
}

/** Prompt and values as one text, in the form other programs read. */
function allOf({ meta, width, height }) {
  const values = [["Steps", meta.steps], ["Sampler", meta.sampler], ["CFG scale", meta.cfg_scale], ["Seed", meta.seed],
    ["Size", (meta.width || width) && `${meta.width || width}x${meta.height || height}`], ["Model", meta.model],
    ["Denoising strength", meta.denoise], ["Clip skip", meta.clip_skip], ["Hires upscaler", meta.hires_upscaler],
    ["Hires upscale", meta.hires_upscale], ["Hires steps", meta.hires_steps]].filter(([, value]) => value !== null && value !== undefined);
  return [meta.prompt, meta.negative_prompt && `Negative prompt: ${meta.negative_prompt}`,
    values.map(([name, value]) => `${name}: ${value}`).join(", ")].filter(Boolean).join("\n");
}
