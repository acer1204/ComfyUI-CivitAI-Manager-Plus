// renderRichText(html, {reveal}) → element
//   reveal()   when it is given, the pictures are blurred, each with a button that calls it
// The description of a model. The server has cleaned it already; here it is parsed without running anything and
// rebuilt from an allow-list, so nothing else can reach the page.

import { mediaUrl } from "../api.js";
import { h } from "../dom.js";
import { t } from "../i18n.js";
import { button } from "./button.js";

const TAGS = new Set(["A", "B", "BLOCKQUOTE", "BR", "CODE", "DEL", "EM", "H1", "H2", "H3", "H4", "H5", "H6", "HR", "I",
  "IMG", "LI", "OL", "P", "PRE", "S", "SPAN", "STRONG", "SUB", "SUP", "TABLE", "TBODY", "TD", "TH", "THEAD", "TR", "U", "UL"]);
const DROP = new Set(["SCRIPT", "STYLE", "TEMPLATE", "IFRAME", "OBJECT", "SVG", "MATH", "NOSCRIPT", "TITLE"]);
// Headings of a description stand below the headings of the window it is shown in.
const RENAME = { H1: "h3", H2: "h3", H3: "h4", H4: "h5", H5: "h6" };

export function renderRichText(html, { reveal } = {}) {
  const source = new DOMParser().parseFromString(html || "", "text/html");
  return h("div", { class: "richtext" }, rebuild(source.body, reveal));
}

function rebuild(parent, reveal) {
  return [...parent.childNodes].flatMap((node) => {
    if (node.nodeType === Node.TEXT_NODE) return node.data;
    if (node.nodeType !== Node.ELEMENT_NODE || DROP.has(node.nodeName.toUpperCase())) return [];
    if (!TAGS.has(node.nodeName)) return rebuild(node, reveal);
    if (node.nodeName === "IMG" && !safeUrl(node.getAttribute("src"))) return [];
    const el = h(RENAME[node.nodeName] || node.nodeName.toLowerCase(), attributes(node), rebuild(node, reveal));
    return node.nodeName === "IMG" && reveal ? cover(el, reveal) : el;
  });
}

function cover(image, reveal) {
  return h("span", { class: "richtext-cover" }, image, button(t("picture.reveal"), {
    icon: "eye",
    onClick(event) {
      event.preventDefault(); // the picture can be a link
      reveal();
    },
  }));
}

function attributes(node) {
  if (node.nodeName === "A") {
    const href = safeUrl(node.getAttribute("href"));
    return href && { href, target: "_blank", rel: "noopener noreferrer nofollow" };
  }
  if (node.nodeName === "IMG") {
    return { src: safeUrl(node.getAttribute("src")), alt: node.getAttribute("alt") || "", loading: "lazy", decoding: "async" };
  }
  return {};
}

function safeUrl(text) {
  try {
    const url = mediaUrl(text);
    return /^https?:/.test(url) ? url : null;
  } catch {
    return null;
  }
}
