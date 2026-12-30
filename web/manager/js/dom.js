// Building elements without HTML strings.
//
// h(tag, props, ...children)
//   props: class (text or list) · dataset · aria:{label:…} · on:{click:fn} · style:{"--p":"40%"} · value ·
//          booleans become properties (disabled, hidden, checked, readOnly…), everything else an attribute;
//          null and undefined are left out
//   children: nodes, text, numbers, lists; null, undefined and false are left out
// clear(el)            remove all children
// icon(name, label)    inline SVG from icons.js; without a label it is hidden from screen readers

import { ICONS } from "./icons.js";

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  const { value, ...rest } = props || {};
  for (const [key, item] of Object.entries(rest)) {
    if (item === null || item === undefined) continue;
    if (key === "class") el.className = Array.isArray(item) ? item.filter(Boolean).join(" ") : item;
    else if (key === "dataset") Object.assign(el.dataset, item);
    else if (key === "aria") setAria(el, item);
    else if (key === "on") for (const [name, fn] of Object.entries(item)) el.addEventListener(name, fn);
    else if (key === "style") for (const [name, text] of Object.entries(item)) el.style.setProperty(name, text);
    else if (typeof item === "boolean") el[key] = item;
    else el.setAttribute(key, item);
  }
  append(el, children);
  // Last: a select needs its options and a range its limits first.
  if (value !== undefined && value !== null) el.value = value;
  return el;
}

export function setAria(el, values) {
  for (const [name, value] of Object.entries(values)) {
    if (value === null || value === undefined) el.removeAttribute(`aria-${name}`);
    else el.setAttribute(`aria-${name}`, value);
  }
}

function append(el, children) {
  for (const child of children) {
    if (Array.isArray(child)) append(el, child);
    else if (child !== null && child !== undefined && child !== false) el.append(child);
  }
}

export function clear(el) {
  el.replaceChildren();
  return el;
}

const SVG = "http://www.w3.org/2000/svg";

export function icon(name, label = "") {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", `icon icon-${name}`);
  if (label) {
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", label);
  } else {
    svg.setAttribute("aria-hidden", "true");
  }
  const path = document.createElementNS(SVG, "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}
