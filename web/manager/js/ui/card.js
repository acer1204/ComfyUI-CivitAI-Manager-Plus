// The card every wall of models uses. The views decide what is on it.
//
// createCard(props) → {el, update(patch), setSelected(on)}
// props = {
//   title, dim,
//   facts: [text or nothing]                                         the line below the title; what has no room is left out whole
//   picture: {url, fullUrl, type: "image"|"video", level} | null     url is always a small still picture
//   badges: [{text, kind: "plain"|"accent"|"ok"|"lilac"|"bad", side: "left"|"right"|"below"}],     below: a line of its own
//   status: {text, percent, action: {label, run, write}} | null      stands in place of the facts (範例圖 6/15)
//   main: {label, short: for narrow cards, icon, kind: "plain"|"primary"|"ok"|"progress"|"bad", percent, run, write, title} | null
//   favorite: true|false|undefined (no heart), onFavorite(),
//   menu() → items for ⋯ and the right click,
//   onOpen(),
//   select: {active(), toggle(range)} | null                          no checkbox when null
// }
// update() draws only the parts that are in the patch. Blurred pictures stay revealed until the page is reloaded.

import { mediaUrl } from "../api.js";
import { canWrite, guard, mediaBlocked, nsfwBlur, readOnlyReason } from "../config.js";
import { h, icon, setAria } from "../dom.js";
import { t } from "../i18n.js";
import { button, runOnce } from "./button.js";
import { contextMenu, moreButton } from "./menu.js";
import { progressBar } from "./progress.js";
import { toast } from "./toast.js";

const LONG_PRESS = 450;
const HOVER_DELAY = 200;
const revealed = new Set();
const calm = matchMedia("(prefers-reduced-motion: reduce)");

// Only one video plays at a time, and only while it can be seen.
let playing = null;
const inSight = new IntersectionObserver((seen) => {
  if (seen.some(({ target, isIntersecting }) => target === playing && !isIntersecting)) stopVideo();
});

function stopVideo() {
  if (!playing) return;
  // Without this the browser keeps loading a video that is no longer on the page.
  inSight.unobserve(playing);
  playing.removeAttribute("src");
  playing.load();
  playing.remove();
  playing = null;
}

export function createCard(first) {
  const props = { ...first };
  const picture = h("div", { class: "card-pic" });
  const badges = h("div", { class: "card-badges" });
  const title = h("button", { class: "card-title", type: "button", on: { click: open } });
  const text = h("div", { class: "card-text" });
  const main = h("button", { class: "card-main", type: "button", on: { click: runMain } });
  const heart = h("button", { class: "card-heart btn btn-quiet btn-icon", type: "button", on: { click: () => props.onFavorite() } }, icon("heart"));
  const check = h("button", {
    class: "card-check", type: "button", role: "checkbox",
    on: { click: (event) => props.select.toggle(event.shiftKey) },
  }, icon("check"));
  const el = h("article", { class: "card" }, picture, badges, check,
    h("div", { class: "card-body" }, title, text, main, heart, props.menu && moreButton(() => props.menu(), { class: "card-more" })));

  function open(event) {
    if (props.select && (props.select.active() || event.ctrlKey || event.metaKey || event.shiftKey)) props.select.toggle(event.shiftKey);
    else {
      stopVideo(); // what opens lies above the card
      props.onOpen();
    }
  }

  function runMain() {
    if (props.main.write && !canWrite()) toast(readOnlyReason(), { kind: "info" });
    else runOnce(main, props.main.run);
  }

  const draw = {
    title() {
      title.textContent = props.title;
      title.title = props.title;
      setAria(check, { label: t("select.card", { name: props.title }) });
      setAria(el, { label: props.title });
    },
    text() {
      const { status } = props;
      const facts = props.facts.filter(Boolean);
      text.replaceChildren(...(status ? [
        status.action ? statusAction(status) : h("span", { class: "card-status" }, status.text),
        progressBar(status.percent, { label: status.text }),
      ] : [h("div", { class: "card-facts", title: facts.join(" · ") }, facts.map((fact, i) => h("span", {}, i > 0 && " · ", fact)))]));
    },
    badges() {
      const side = (name) => (props.badges || []).filter((badge) => (badge.side || "left") === name)
        .map((badge) => h("span", { class: `badge badge-${badge.kind || "plain"}` }, badge.text));
      badges.replaceChildren(h("div", {}, side("left")), h("div", {}, side("right")), h("div", {}, side("below")));
    },
    main() {
      const { main: info } = props;
      main.hidden = !info;
      if (!info) return;
      main.className = `card-main is-${info.kind || "plain"}${info.write ? " needs-write" : ""}`;
      main.title = info.title || "";
      main.disabled = !info.run;
      setAria(main, { disabled: info.write && !canWrite() ? "true" : null });
      main.style.setProperty("--p", `${info.percent ?? 0}%`);
      main.classList.toggle("has-short", Boolean(info.short));
      main.replaceChildren(...[info.icon && icon(info.icon), h("span", {}, info.label), info.short && h("span", { class: "card-short" }, info.short)].filter(Boolean));
    },
    favorite() {
      heart.hidden = props.favorite === undefined;
      heart.classList.toggle("is-on", props.favorite === true);
      setAria(heart, { pressed: String(props.favorite === true), label: t("favorite") });
      heart.title = props.favorite ? t("favorite.remove") : t("favorite.add");
    },
    select() {
      check.hidden = !props.select;
    },
    dim() {
      el.classList.toggle("is-dim", Boolean(props.dim));
    },
    picture: () => drawPicture(picture, props, open),
  };

  function update(patch) {
    Object.assign(props, patch);
    const parts = new Set(Object.keys(patch).map((key) => ({ facts: "text", status: "text" }[key] || key)));
    for (const part of parts) draw[part]?.();
  }

  function setSelected(on) {
    el.classList.toggle("is-selected", on);
    setAria(check, { checked: String(on) });
  }

  guard(heart);
  if (props.menu) contextMenu(el, () => props.menu());
  longPress(el, () => props.select?.toggle(false));
  for (const part of Object.values(draw)) part();
  setSelected(false);
  return { el, update, setSelected };
}

function statusAction({ text, action }) {
  const el = h("button", { class: "card-status", type: "button", on: { click: () => runOnce(el, action.run) } },
    h("span", {}, text, " · ", h("u", {}, action.label)));
  return action.write ? guard(el) : el;
}

function drawPicture(box, props, open) {
  const info = props.picture;
  box.onpointerenter = null;
  box.onpointerleave = null;
  const blocked = info && mediaBlocked(info.url);
  if (!info?.url || blocked) {
    box.replaceChildren(placeholder(blocked ? t("picture.blocked") : "", open));
    return;
  }
  const image = h("img", {
    alt: "", loading: "lazy", decoding: "async", src: mediaUrl(info.url),
    on: { error: () => box.replaceChildren(placeholder("", open)) },
  });
  // The title below does the same for the keyboard, so this one stays out of the tab order.
  const opener = h("button", { class: "card-open", type: "button", tabindex: -1, aria: { hidden: "true" }, on: { click: open } }, image);
  const hidden = nsfwBlur(info.level) && !revealed.has(info.url);
  box.classList.toggle("is-blurred", hidden);
  box.replaceChildren(opener);
  if (hidden) {
    box.append(button(t("picture.reveal"), {
      icon: "eye", class: "card-reveal",
      onClick() {
        revealed.add(info.url);
        drawPicture(box, props, open);
      },
    }));
  } else if (info.type === "video" && info.fullUrl) {
    addVideo(box, opener, info);
  }
}

function placeholder(text, open) {
  return h("button", { class: "card-open card-empty", type: "button", tabindex: -1, aria: { hidden: "true" }, on: { click: open } },
    icon("image"), text && h("span", {}, text));
}

function addVideo(box, opener, info) {
  const toggle = h("button", { class: "card-play", type: "button", aria: { label: t("video.play") } }, icon("play"));
  let timer = 0;

  function play() {
    if (playing?.parentNode === opener) return;
    stopVideo();
    playing = h("video", { muted: true, loop: true, playsinline: "", preload: "none", src: mediaUrl(info.fullUrl) });
    playing.addEventListener("error", stopVideo);
    opener.append(playing);
    inSight.observe(playing);
    // play() is refused when the card is gone again; the still picture stays then.
    playing.play().catch(() => {});
  }
  toggle.addEventListener("click", () => (playing?.parentNode === opener ? stopVideo() : play()));
  box.append(toggle);

  box.onpointerenter = (event) => {
    if (event.pointerType === "mouse" && !calm.matches) timer = setTimeout(play, HOVER_DELAY);
  };
  box.onpointerleave = (event) => {
    clearTimeout(timer);
    if (event.pointerType === "mouse" && playing?.parentNode === opener) stopVideo();
  };
}

function longPress(el, run) {
  let timer = 0;
  let from = null;
  const stop = () => clearTimeout(timer);
  el.addEventListener("pointerdown", (event) => {
    if (event.pointerType !== "touch" || event.target.closest(".card-check, .card-reveal, .card-main, .btn")) return;
    from = { x: event.clientX, y: event.clientY };
    timer = setTimeout(() => {
      swallowClick();
      run();
    }, LONG_PRESS);
  });
  el.addEventListener("pointermove", (event) => {
    if (from && Math.hypot(event.clientX - from.x, event.clientY - from.y) > 10) stop();
  });
  for (const name of ["pointerup", "pointercancel"]) el.addEventListener(name, stop);
}

/** Some browsers send a click when the finger is lifted. It must neither open the card nor press what now lies above it. */
function swallowClick() {
  const swallow = (event) => {
    event.preventDefault();
    event.stopPropagation();
  };
  addEventListener("click", swallow, { capture: true, once: true });
  addEventListener("pointerdown", () => removeEventListener("click", swallow, { capture: true }), { capture: true, once: true });
}
