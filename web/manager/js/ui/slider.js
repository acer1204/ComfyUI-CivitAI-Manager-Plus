// slider({label, min, max, step, value, onInput, onChange}) → element
//   onInput while it moves, onChange when it is let go. The value is a number.

import { h } from "../dom.js";

export function slider({ label, min, max, step = 1, value, onInput, onChange }) {
  const input = h("input", { type: "range", min, max, step, value });
  const paint = () => input.style.setProperty("--p", `${((input.value - min) / (max - min)) * 100}%`);
  input.addEventListener("input", () => {
    paint();
    onInput?.(Number(input.value));
  });
  input.addEventListener("change", () => onChange?.(Number(input.value)));
  paint();
  return h("label", { class: "slider" }, h("span", {}, label), input);
}
