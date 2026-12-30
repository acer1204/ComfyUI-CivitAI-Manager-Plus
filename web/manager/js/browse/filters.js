// What to look for on CivitAI, except the words themselves. The browser remembers it.
//
// filters                        {types, base_models, category, sort, period}
// createFilters({onChange}) → {
//   typeChips, menus             parts of the toolbar
//   panel()                      the same choices as fields, for the filter panel
//   load()                       asks CivitAI's lists of base models, types and categories
//   clear()                      no conditions at all
//   count()                      how many there are, without the types: their chips are always in sight }
//   onChange({several}) is called after every change; several: more clicks of this kind usually follow

import { get } from "../api.js";
import { typeLabel } from "../config.js";
import { h, icon, setAria } from "../dom.js";
import { getLang, t } from "../i18n.js";
import { ui } from "../store.js";
import { button } from "../ui/button.js";
import { chip, facetList } from "../ui/chips.js";
import { openPanel } from "../ui/dialog.js";
import { menuButton } from "../ui/menu.js";

const DEFAULTS = { types: ["LORA"], base_models: [], category: "", sort: "Most Downloaded", period: "AllTime" };
const MAIN_TYPES = ["LORA", "LoCon", "DoRA", "Checkpoint", "VAE"];
const SORTS = ["Most Downloaded", "Highest Rated", "Newest", "Most Liked", "Most Discussed", "Most Collected", "Most Images"];
const PERIODS = ["AllTime", "Year", "Month", "Week", "Day"];

export const filters = { ...DEFAULTS, ...ui.get("browse.filters") };

const sortLabel = (sort) => t(`browse.sort.${sort.replaceAll(" ", "")}`);
const periodLabel = (period) => t(`browse.period.${period}`);

const setLabel = (el, text) => { el.querySelector(".btn-label, .chip-label").textContent = text; };

export function createFilters({ onChange }) {
  // The answer of civitai/enums; the buttons that need it wait for it.
  let lists = null;

  function change(patch, options = {}) {
    Object.assign(filters, patch);
    ui.set("browse.filters", filters);
    draw();
    onChange(options);
  }

  const toggleType = (type, on) => change(
    { types: on ? [...filters.types, type] : filters.types.filter((other) => other !== type) }, { several: true });
  const typeChip = (type) => chip(typeLabel(type), { on: filters.types.includes(type), onToggle: (on) => toggleType(type, on) });
  const rareTypes = () => lists.types.filter((type) => !MAIN_TYPES.includes(type));

  const mainChips = new Map(MAIN_TYPES.map((type) => [type, typeChip(type)]));
  const moreTypes = h("button", {
    class: "chip", type: "button", aria: { haspopup: "dialog" },
    on: { click: () => openPanel(moreTypes, { title: t("browse.moreTypes"), body: h("div", { class: "chips" }, rareTypes().map(typeChip)) }) },
  }, h("span", { class: "chip-label" }));
  const typeChips = h("div", { class: "chips browse-types", role: "group", aria: { label: t("category") } }, ...mainChips.values(), moreTypes);

  const categories = () => [{ tag: "", name: t("browse.all") }, ...lists.categories.map((item) => ({
    tag: item.tag, name: getLang() === "en" ? item.label_en : item.label,
  }))];
  const choices = (values, label, key) => values.map((value) => ({
    label: label(value), checked: filters[key] === value, run: () => change({ [key]: value }),
  }));
  const category = menuButton(t("browse.category"), () => categories().map(({ tag, name }) => ({
    label: name, checked: filters.category === tag, run: () => change({ category: tag }),
  })));
  const baseModels = button("", {
    aria: { haspopup: "dialog" },
    onClick: () => { openPanel(baseModels, { title: t("browse.baseModel"), body: baseModelList() }); },
  });
  baseModels.append(icon("chevron-down"));
  const sort = menuButton(t("browse.sort"), () => choices(SORTS, sortLabel, "sort"));
  const period = menuButton(t("browse.period"), () => choices(PERIODS, periodLabel, "period"));
  const menus = h("div", { class: "browse-menus" }, category, baseModels, sort, period);

  const baseModelList = () => facetList({
    items: lists.base_models.map((name) => ({ name })),
    selected: filters.base_models,
    placeholder: t("browse.baseModel.find"),
    onChange: (names) => change({ base_models: names }, { several: true }),
  });

  function draw() {
    for (const [type, el] of mainChips) setAria(el, { pressed: String(filters.types.includes(type)) });
    const rare = filters.types.filter((type) => !MAIN_TYPES.includes(type)).map(typeLabel).join(t("comma"));
    setLabel(moreTypes, rare || t("browse.moreTypes"));
    setAria(moreTypes, { pressed: String(Boolean(rare)) });
    const chosen = lists && filters.category && categories().find(({ tag }) => tag === filters.category)?.name;
    setLabel(category, t("browse.is", { what: t("browse.category"), value: chosen || filters.category || t("browse.all") }));
    setLabel(baseModels, t("browse.is", {
      what: t("browse.baseModel"), value: filters.base_models.join(t("comma")) || t("browse.all"),
    }));
    baseModels.title = filters.base_models.join(t("comma"));
    setLabel(sort, sortLabel(filters.sort));
    setLabel(period, periodLabel(filters.period));
    for (const el of [moreTypes, category, baseModels]) el.disabled = !lists;
  }

  async function load() {
    if (lists) return;
    lists = await get("civitai/enums");
    draw();
  }

  const field = (label, control) => h("div", { class: "field", role: "group", aria: { label } },
    h("span", { class: "field-label" }, label), control);
  const select = (label, key, options) => h("label", { class: "field" }, h("span", { class: "field-label" }, label),
    h("select", { class: "input", value: filters[key], on: { change: (event) => change({ [key]: event.target.value }) } },
      options.map(({ value, name }) => h("option", { value }, name))));

  function panel() {
    return [
      lists && field(t("category"), h("div", { class: "chips" }, [...MAIN_TYPES, ...rareTypes()].map(typeChip))),
      lists && field(t("browse.baseModel"), baseModelList()),
      lists && select(t("browse.category"), "category", categories().map(({ tag, name }) => ({ value: tag, name }))),
      select(t("browse.sort"), "sort", SORTS.map((value) => ({ value, name: sortLabel(value) }))),
      select(t("browse.period"), "period", PERIODS.map((value) => ({ value, name: periodLabel(value) }))),
    ];
  }

  draw();
  return {
    typeChips, menus, panel, load,
    clear: () => change({ types: [], base_models: [], category: "", period: DEFAULTS.period }),
    count: () => filters.base_models.length + Number(Boolean(filters.category)) + Number(filters.period !== DEFAULTS.period),
  };
}
