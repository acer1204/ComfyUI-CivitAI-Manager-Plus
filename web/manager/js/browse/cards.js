// What a card of 瀏覽 shows, and what one click does.
//
// cardProps(item, state, actions) → props of ui/card.js for a BrowseCard
//   actions: {open(item), byAuthor(item), start(item), showDownloads()}
// cardState(item, state, actions)   the part of them that changes while it downloads
//   state: {row: its row of the 下載 page, starting: clicked but not in the list yet, showType}
// blockReason(item)                 why it can never be downloaded, as a skip code, or null

import { skipText, toggleFavorite } from "../actions.js";
import { typeLabel } from "../config.js";
import { cardButton, cardStatus } from "../downloads/state.js";
import { bytes, num, t } from "../i18n.js";
import { copyWords, modelOnCivitai, saveElsewhere } from "../items.js";
import { toast } from "../ui/toast.js";

export function cardProps(item, state, actions) {
  const { preview } = item;
  return {
    title: item.name,
    facts: [item.base_model, item.files.length > 0 && bytes(item.files[0].size), item.version_name],
    picture: preview && { url: preview.thumb_url, fullUrl: preview.url, type: preview.type, level: item.nsfw_level },
    favorite: item.favorite,
    onFavorite: () => toggleFavorite(item),
    menu: () => cardMenu(item, actions),
    onOpen: () => actions.open(item),
    ...cardState(item, state, actions),
  };
}

export function cardState(item, { row, starting, showType }, actions) {
  return { main: mainButton(item, row, starting, actions), status: cardStatus(row), badges: badges(item, showType) };
}

function mainButton(item, row, starting, actions) {
  if (item.installed_version) return { label: t("installed"), icon: "check", kind: "ok" };
  const running = cardButton(row, actions.showDownloads);
  if (running) return running;
  if (starting) return { label: t("download.waiting"), kind: "progress", percent: 0 };
  const reason = blockReason(item);
  if (reason) return { label: t(`browse.block.${reason}`), icon: "lock", title: skipText(reason), run: () => explain(item, reason) };
  return { label: t("download"), icon: "download", kind: "primary", write: true, run: () => actions.start(item) };
}

const badges = (item, showType) => [
  showType && { text: typeLabel(item.type) },
  !item.installed_version && item.installed_model && { text: t("browse.otherVersion"), kind: "lilac", side: "below" },
  item.maybe_installed && { text: t("browse.maybeInstalled"), kind: "lilac", side: "below" },
  { text: `↓ ${num(item.stats.downloads, true)}`, side: "right" },
].filter(Boolean);

export function blockReason(item) {
  if (!item.category || !item.files.length) return "unsupported_type";
  if (item.files.every((file) => file.safety === "danger")) return "unsafe_file";
  return item.paid ? "paid" : null;
}

const site = (item) => modelOnCivitai(item.model_id, item.version_id);

const explain = (item, reason) => toast(skipText(reason), { kind: "info", action: site(item) });

function cardMenu(item, actions) {
  const { installed_version: installed, creator } = item;
  return [
    copyWords(item.trained_words),
    !blockReason(item) && (!installed || item.files.length > 1) && saveElsewhere(item.model_id, item.version_id, installed),
    creator && { label: t("browse.byAuthor", { name: creator }), icon: "user", run: () => actions.byAuthor(item) },
    site(item),
  ];
}
