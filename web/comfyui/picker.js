// The searchable list behind "Add LoRA".

import { coverOf, findCards, listLoras } from "./backend.js";
import { el, icon, placeBeside } from "./dom.js";
import { t } from "./i18n.js";

const SEARCH_DELAY = 150;
const RECENT_KEY = "lmp.recentLoras";
const RECENT_COUNT = 8;

function recentNames() {
  try {
    return JSON.parse(localStorage.getItem(RECENT_KEY)) ?? [];
  } catch {
    return [];
  }
}

export function rememberLoras(names) {
  const recent = [...new Set([...names, ...recentNames()])].slice(0, RECENT_COUNT);
  localStorage.setItem(RECENT_KEY, JSON.stringify(recent));
}

/** Opens beside `anchor` and calls onPick(card) once. Returns a function that closes it. */
export function openPicker(anchor, onPick) {
  let request = new AbortController(); // stops the running search
  let timer = 0;
  let page = 0;
  let pages = 0;
  let loading = false;
  let active = null;

  const input = el("input.lmp-search", { type: "search", placeholder: t("search"), "aria-label": t("search"), autocomplete: "off" });
  const items = el("div.lmp-items", { role: "listbox" });
  const status = el("div.lmp-note", { role: "status" });
  const list = el("div.lmp-results", {}, items, status);
  const popup = el("div.lmp-picker", { role: "dialog", "aria-label": t("add_lora") }, input, list);

  function item(card) {
    const details = [card.version_name, card.base_model, card.name].filter(Boolean).join(" · ");
    const option = el("div.lmp-item", { role: "option", title: card.file_name, onclick: () => pick(card) },
      el("span.lmp-cover", {}, coverOf(card)),
      el("span.lmp-names", {}, el("strong", {}, card.title), el("small", {}, details)),
      card.favorite ? icon("star") : null);
    option.addEventListener("pointermove", () => activate(option));
    option.pick = () => pick(card);
    return option;
  }

  function section(title, cards) {
    if (cards.length) items.append(el("div.lmp-section", {}, title), ...cards.map(item));
  }

  function activate(option) {
    if (option === active) return;
    active?.classList.remove("lmp-active");
    active?.removeAttribute("aria-selected");
    active = option;
    active?.classList.add("lmp-active");
    active?.setAttribute("aria-selected", "true");
  }

  async function load(more) {
    if (more && (loading || page >= pages)) return;
    if (!more) request.abort();
    const { signal } = more ? request : (request = new AbortController());
    const search = input.value.trim();
    loading = true;
    status.textContent = t("loading");
    try {
      const wanted = [listLoras({ search, page: more ? page + 1 : 1 }, signal)];
      if (!more && !search) {
        const recent = recentNames().map((name) => findCards(name).catch(() => []));
        wanted.push(listLoras({ favorites: "true" }, signal), Promise.all(recent));
      }
      const [result, favorites, recent] = await Promise.all(wanted);
      if (signal.aborted) return;
      if (!more) {
        items.replaceChildren();
        list.scrollTop = 0;
        section(t("recent"), (recent ?? []).map((cards) => cards?.[0]).filter(Boolean));
        section(t("favorites"), favorites?.items ?? []);
        section(search ? "" : t("all"), result.items);
        activate(items.querySelector(".lmp-item"));
      } else items.append(...result.items.map(item));
      ({ page, pages } = result);
      status.textContent = result.scanning ? t("scanning") : result.total ? "" : t("nothing_found");
    } catch (error) {
      if (signal.aborted) return;
      status.textContent = t(error.code === "login_needed" ? "login_needed" : "load_failed");
    }
    loading = false;
  }

  function pick(card) {
    close();
    rememberLoras([card.syntax_name]);
    onPick(card);
  }

  function close() {
    request.abort();
    clearTimeout(timer);
    popup.remove();
    document.removeEventListener("pointerdown", closeOutside, true);
  }

  function closeOutside(event) {
    if (!popup.contains(event.target)) close();
  }

  input.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(load, SEARCH_DELAY, false);
  });
  popup.addEventListener("keydown", (event) => {
    event.stopPropagation(); // no shortcuts of ComfyUI while typing
    if (event.isComposing) return;
    if (event.key === "Escape") {
      close();
      anchor.focus();
    } else if (event.key === "Enter") active?.pick();
    else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const options = [...items.querySelectorAll(".lmp-item")];
      const next = options[options.indexOf(active) + (event.key === "ArrowDown" ? 1 : -1)];
      if (next) activate(next);
      active?.scrollIntoView({ block: "nearest" });
    }
  });
  list.addEventListener("scroll", () => {
    if (list.scrollTop + list.clientHeight > list.scrollHeight - 300) load(true);
  });
  document.addEventListener("pointerdown", closeOutside, true);

  document.body.append(popup);
  placeBeside(popup, anchor);
  input.focus();
  load(false);
  return close;
}
