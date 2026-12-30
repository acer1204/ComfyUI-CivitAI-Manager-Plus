// What the library shows, and its address: #library?category=loras&folder=SDXL+1.0&updates=1&tag=style|anime&page=2
//
// state = {category, folder, search, page, view, base_models: [], tags: [], favorites, updates, outdated,
//          examples_missing, missing_info}
//   category "" = the one used last · view: "" the card wall, "duplicates" the groups of equal files
// readState(params) / writeState(state)   from and to the parameters of the address
// filtersOf(state)                        parameters for GET models, models/ids and facets
// NO_FILTERS                              a patch that removes every condition of the filter panel
// countFilters(state)
// isBelow(folder, other)                  is it this folder, or one inside of it

export const FLAGS = ["favorites", "updates", "outdated", "examples_missing", "missing_info"];
export const NO_FILTERS = { base_models: [], tags: [], ...Object.fromEntries(FLAGS.map((name) => [name, false])) };

// The address has one value per name. This sign is in no name of a base model and hardly in a tag.
const LIST_SIGN = "|";
const list = (text) => (text ? text.split(LIST_SIGN) : []);

export function readState(params) {
  return {
    category: params.category || "",
    folder: params.folder || "",
    search: params.search || "",
    page: Number.parseInt(params.page, 10) || 1,
    view: params.view === "duplicates" ? "duplicates" : "",
    base_models: list(params.base_model),
    tags: list(params.tag),
    ...Object.fromEntries(FLAGS.map((name) => [name, params[name] === "1"])),
  };
}

export function writeState(state) {
  const params = {
    category: state.category,
    folder: state.folder,
    search: state.search,
    base_model: state.base_models.join(LIST_SIGN),
    tag: state.tags.join(LIST_SIGN),
    ...Object.fromEntries(FLAGS.map((name) => [name, state[name] ? "1" : ""])),
    page: state.page > 1 ? state.page : "",
    view: state.view,
  };
  return Object.fromEntries(Object.entries(params).filter(([, value]) => value !== ""));
}

export function filtersOf(state) {
  return {
    category: state.category,
    folder: state.folder,
    search: state.search,
    base_model: state.base_models,
    tag: state.tags,
    ...Object.fromEntries(FLAGS.filter((name) => state[name]).map((name) => [name, true])),
  };
}

export const isBelow = (folder, other) => folder === other || folder.startsWith(`${other}/`);

export const countFilters = (state) =>
  state.base_models.length + state.tags.length + FLAGS.filter((name) => state[name]).length;
