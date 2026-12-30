// createSearchBox({onSearch(text, {submitted}), onFilter}) → {el, text, type(text), set({text, placeholder, filters, count}), focus()}
// The one search box of the header. Typing searches after a short pause (submitted: false), Enter at once (true).
// type(text) is as if the user typed it; set({text}) searches nothing.
// A CivitAI address is opened when it is pasted or sent with Enter, on every tab.

import { isModelAddress, openAddress } from "../actions.js";
import { h, icon } from "../dom.js";
import { num, t } from "../i18n.js";
import { button } from "./button.js";

const PAUSE = 250;

export function createSearchBox({ onSearch, onFilter }) {
  let timer = 0;
  let sent = "";
  const input = h("input", { type: "search", enterkeyhint: "search", autocomplete: "off", spellcheck: false });
  const clearButton = button(t("search.clear"), { icon: "close", kind: "quiet", iconOnly: true, onClick: () => { reset(""); send(true); input.focus(); } });
  const badge = h("span", { class: "count" });
  const filter = button(t("filter"), { icon: "filter", kind: "quiet", iconOnly: true, onClick: onFilter, aria: { haspopup: "dialog" } });
  filter.append(badge);
  const el = h("form", { class: "search", role: "search", on: { submit } }, icon("search"), input, clearButton, filter);

  function send(submitted) {
    clearTimeout(timer);
    const text = input.value.trim();
    if (!submitted && text === sent) return;
    sent = text;
    onSearch(text, { submitted });
  }

  function reset(text) {
    clearTimeout(timer);
    input.value = text;
    sent = text;
    clearButton.hidden = !text;
  }

  async function openPasted(address) {
    // The search of this tab stays what it was.
    const before = sent;
    input.value = address;
    input.readOnly = true;
    el.setAttribute("aria-busy", "true");
    if (await openAddress(address)) reset(before);
    el.removeAttribute("aria-busy");
    input.readOnly = false;
  }

  function submit(event) {
    event.preventDefault();
    if (isModelAddress(input.value)) openPasted(input.value);
    else send(true);
  }

  function changed(composing) {
    clearButton.hidden = !input.value;
    clearTimeout(timer);
    // Half typed characters of an input method are no search yet, an address is no search at all.
    if (composing || isModelAddress(input.value)) return;
    timer = setTimeout(() => send(false), PAUSE);
  }

  input.addEventListener("input", (event) => changed(event.isComposing));
  input.addEventListener("compositionend", () => changed(false));
  input.addEventListener("paste", (event) => {
    const text = event.clipboardData.getData("text");
    if (!isModelAddress(text)) return;
    event.preventDefault();
    openPasted(text.trim());
  });
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.isComposing) return;
    event.preventDefault();
    if (input.value) {
      reset("");
      send(true);
    } else {
      input.blur();
    }
  });

  return {
    el,
    filter,
    get text() { return input.value; },
    type(text) {
      reset("");
      input.value = text;
      changed(false);
    },
    set({ text, placeholder, filters, count }) {
      if (text !== undefined) reset(text);
      if (placeholder !== undefined) {
        input.placeholder = placeholder;
        input.setAttribute("aria-label", placeholder);
      }
      if (filters !== undefined) filter.hidden = !filters;
      if (count !== undefined) {
        badge.textContent = count ? num(count) : "";
        filter.classList.toggle("is-on", count > 0);
        filter.setAttribute("aria-label", count ? t("filter.active", { n: num(count) }) : t("filter"));
      }
    },
    focus() {
      input.focus();
      input.select();
    },
    get focused() {
      return document.activeElement === input;
    },
  };
}
