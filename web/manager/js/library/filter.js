// The filter panel. Every choice counts at once; the numbers follow the other choices.
//
// createFilterPanel({state(), change(patch)}) → {el, refresh()}      refresh after the state has changed

import { get, isAbort } from "../api.js";
import { h, setAria } from "../dom.js";
import { t } from "../i18n.js";
import { button } from "../ui/button.js";
import { chip, facetList } from "../ui/chips.js";
import { errorState } from "../ui/state.js";
import { countFilters, filtersOf, FLAGS, NO_FILTERS } from "./state.js";

export function createFilterPanel({ state, change }) {
  let request = null;
  const flags = FLAGS.map((name) => chip(t(`library.filter.${name}`), { on: state()[name], onToggle: (on) => change({ [name]: on }) }));
  const lists = {
    base_models: facetList({ items: [], placeholder: t("library.filter.findBase"), onChange: (names) => change({ base_models: names }) }),
    tags: facetList({ items: [], placeholder: t("library.filter.findTag"), onChange: (names) => change({ tags: names }) }),
  };
  const facets = h("div", { class: "filter-facets" },
    section(t("library.filter.base"), lists.base_models), section(t("library.filter.tags"), lists.tags));
  const reset = button(t("library.filter.reset"), { icon: "close", kind: "quiet", onClick: () => change(NO_FILTERS) });
  const box = h("div", {}, facets);
  const el = h("div", { class: "filter" }, h("div", { class: "chips" }, flags), box, reset);

  async function refresh() {
    const now = state();
    FLAGS.forEach((name, i) => setAria(flags[i], { pressed: String(now[name]) }));
    reset.disabled = countFilters(now) === 0;
    request?.abort();
    request = new AbortController();
    try {
      const found = await get("facets", filtersOf(now), { signal: request.signal });
      // Putting it in again would take the focus away.
      if (!facets.isConnected) box.replaceChildren(facets);
      for (const [name, list] of Object.entries(lists)) keepFocus(list, () => list.set(found[name], now[name]));
    } catch (err) {
      if (!isAbort(err)) box.replaceChildren(errorState(err, refresh));
    }
  }

  refresh();
  return { el, refresh };
}

const section = (title, list) => h("section", { class: "field" }, h("h3", { class: "field-label" }, title), list);

/** The list is drawn again with new numbers; the option that was just chosen keeps the focus. */
function keepFocus(list, draw) {
  const label = (el) => el.querySelector(".chip-label")?.textContent;
  const focused = list.contains(document.activeElement) && label(document.activeElement);
  draw();
  if (focused) [...list.querySelectorAll(".chip")].find((el) => label(el) === focused)?.focus();
}
