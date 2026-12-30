// The large picture or video, its arrows and the swipe.
//
// createStage({step(delta), open(), reveal()}) → {el, show(image, {label, hidden, around}), clear(), focus()}
//   open()     the picture was clicked
//   hidden     blurred, with a button that calls reveal()
//   around     the pictures before and after this one. Their originals load as soon as this one is there, no others do.
// The old picture stays until the new one can be drawn. Until its original is here, its small picture fills the same place.

import { mediaUrl } from "../api.js";
import { mediaBlocked } from "../config.js";
import { h, icon, setAria } from "../dom.js";
import { t } from "../i18n.js";
import { button } from "../ui/button.js";

const PATIENCE = 250;
const SWIPE = 45;
const VIDEO_CONTROLS = 70;
const calm = matchMedia("(prefers-reduced-motion: reduce)");
const touch = matchMedia("(hover: none)");

export function createStage({ step, open, reveal }) {
  const frame = h("div", { class: "stage-frame" });
  const arrows = [[-1, "chevron-left", "model.image.previous"], [1, "chevron-right", "model.image.next"]].map(([delta, name, label]) =>
    h("button", { class: "stage-arrow", type: "button", aria: { label: t(label) }, on: { click: () => step(delta) } }, icon(name)));
  const el = h("div", { class: "stage" }, frame, arrows);
  // address → <img> of an original: the shown one and its neighbours
  const originals = new Map();
  let turn = 0;

  function original(image) {
    const img = originals.get(image.url) || h("img", { class: "stage-original", alt: "", src: mediaUrl(image.url) });
    originals.set(image.url, img);
    return img;
  }

  function video(image) {
    return h("video", {
      class: "stage-original", src: mediaUrl(image.url), controls: true, loop: true, muted: true, playsinline: "",
      preload: "metadata", autoplay: !calm.matches && !touch.matches, poster: image.thumb_url ? mediaUrl(image.thumb_url) : null,
    });
  }

  async function show(image, { label, hidden, around }) {
    const mine = ++turn;
    const isVideo = image.type === "video";
    el.classList.toggle("is-alone", !around.length);
    if (mediaBlocked(image.url)) {
      place(message(t("picture.blocked")));
      return;
    }
    const small = image.thumb_url && h("img", { class: "stage-small", alt: "", src: mediaUrl(image.thumb_url) });
    const large = hidden ? null : isVideo ? video(image) : original(image);
    const shot = h("div", { class: ["shot", hidden && "is-blurred"] }, small, large,
      hidden && button(t("picture.reveal"), { icon: "eye", class: "stage-reveal", onClick: reveal }));
    const loaded = large && (isVideo ? once(large, "loadeddata") : large.decode());
    const drawable = Promise.any([small && small.decode(), loaded].filter(Boolean));
    drawable.catch(() => {});
    loaded?.catch(() => {});

    await Promise.race([drawable.catch(() => {}), new Promise((done) => { setTimeout(done, PATIENCE); })]);
    if (mine !== turn) return;
    place(shot);
    setAria(frame, { label: hidden || isVideo ? label : t("model.image.enlarge", { label }) });
    if (!hidden && !isVideo) {
      frame.tabIndex = 0;
      frame.setAttribute("role", "button");
    }

    try {
      await (loaded || drawable);
      if (large) shot.classList.add("is-loaded");
    } catch {
      originals.delete(image.url);
      const usable = await drawable.then(() => true, () => false);
      if (mine === turn && !usable) place(message(t("model.image.failed"), () => show(image, { label, hidden, around })));
    }
    if (mine !== turn) return;
    const near = around.filter((item) => item.type === "image" && !mediaBlocked(item.url));
    for (const url of originals.keys()) if (url !== image.url && !near.some((item) => item.url === url)) originals.delete(url);
    near.forEach(original);
  }

  function place(content) {
    const focused = frame.contains(document.activeElement);
    stopVideo();
    frame.tabIndex = -1;
    frame.setAttribute("role", "group");
    frame.replaceChildren(content);
    if (focused) (frame.querySelector("button") || frame).focus({ preventScroll: true });
  }

  const message = (text, retry) => h("div", { class: "shot stage-message" }, icon("image"), h("p", {}, text),
    retry && button(t("retry"), { icon: "refresh", onClick: retry }));

  function stopVideo() {
    const playing = frame.querySelector("video");
    if (!playing) return;
    // Without this the browser keeps loading a video that is no longer on the page.
    playing.removeAttribute("src");
    playing.load();
  }

  function clear() {
    turn += 1;
    originals.clear();
    stopVideo();
    frame.replaceChildren();
  }

  frame.addEventListener("keydown", (event) => {
    if (event.target !== frame || frame.tabIndex < 0 || (event.key !== "Enter" && event.key !== " ")) return;
    event.preventDefault();
    open();
  });
  followFinger(frame, { step, tap: () => frame.tabIndex === 0 && open() });
  return { el, show, clear, focus: () => frame.focus({ preventScroll: true }) };
}

/** Swipe to the next picture; vertical moves scroll the page and two fingers zoom, both done by the browser. */
function followFinger(frame, { step, tap }) {
  let from = null;
  let swiped = false;
  const move = (x) => frame.style.setProperty("--dx", `${x}px`);
  const stop = () => {
    from = null;
    move(0);
  };

  frame.addEventListener("pointerdown", (event) => {
    swiped = false;
    const { target } = event;
    const onControls = target.nodeName === "VIDEO" && target.getBoundingClientRect().bottom - event.clientY < VIDEO_CONTROLS;
    if (!event.isPrimary) stop();
    else if (event.pointerType === "touch" && !onControls && visualViewport.scale === 1) from = event.clientX;
  });
  frame.addEventListener("pointermove", (event) => {
    if (from === null || !event.isPrimary) return;
    if (Math.abs(event.clientX - from) > 10) swiped = true;
    if (swiped) move(event.clientX - from);
  });
  frame.addEventListener("pointerup", (event) => {
    if (from === null) return;
    const way = event.clientX - from;
    stop();
    if (Math.abs(way) > SWIPE) step(way < 0 ? 1 : -1);
  });
  frame.addEventListener("pointercancel", stop);
  frame.addEventListener("click", (event) => {
    if (!swiped && !event.target.closest("video, button")) tap();
  });
}

const once = (media, name) => new Promise((done, fail) => {
  media.addEventListener(name, done, { once: true });
  media.addEventListener("error", fail, { once: true });
});
