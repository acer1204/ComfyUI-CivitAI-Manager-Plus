// What the server told us about itself, and what the user may do here.
//
// config                 the last answer of GET config (live object: read it when you need it)
// reloadConfig()         asks again and emits "config"
// saveSettings(patch)    POST settings, updates config, emits "config"
// canWrite()             false in the read-only state
// readOnlyReason()       the sentence that explains why and how to change it
// guard(el)              a button that changes something: grey in the read-only state, a tap gives the reason
// nsfwBlur(level)        true when a picture of this CivitAI level has to be blurred
// mediaBlocked(url)      true when ComfyUI's own protection stops pictures from the internet
// categoryLabel(key)     name of a model category in the language of the page
// typeLabel(type)        the same for a type as CivitAI writes it ("LORA")

import { get, post, mediaUrl } from "./api.js";
import { getLang, hasText, sentences, t } from "./i18n.js";
import { emit, on } from "./store.js";
import { toast } from "./ui/toast.js";

const BLUR_FROM_LEVEL = 4;

export const config = {};

export async function reloadConfig() {
  const { ok, ...data } = await get("config");
  for (const key of Object.keys(config)) delete config[key];
  Object.assign(config, data);
  emit("config");
  return config;
}

export async function saveSettings(patch) {
  const { settings, has_api_key, api_key_source } = await post("settings", { patch });
  Object.assign(config, { settings, has_api_key, api_key_source });
  emit("config");
}

export const canWrite = () => config.access === "full";

export const localAddress = () => `http://127.0.0.1:${config.port || location.port || 8188}/loras-plus`;

export const readOnlyReason = () => sentences(t("readonly.short"), t("readonly.how", { url: localAddress() }));

export function guard(el) {
  el.classList.add("needs-write");
  el.setAttribute("aria-disabled", String(!canWrite()));
  el.addEventListener("click", (event) => {
    if (canWrite()) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    toast(readOnlyReason(), { kind: "info" });
  }, true);
  return el;
}

on("config", () => {
  for (const el of document.querySelectorAll(".needs-write")) el.setAttribute("aria-disabled", String(!canWrite()));
});

export const nsfwBlur = (level) => level >= BLUR_FROM_LEVEL && config.settings?.nsfw_mode !== "show";

export const mediaBlocked = (url) => Boolean(url && config.external_media_blocked) &&
  new URL(mediaUrl(url)).origin !== location.origin;

export function categoryLabel(key) {
  const category = config.categories?.find((item) => item.key === key);
  if (!category) return key;
  return getLang() === "en" ? category.label_en : category.label;
}

export const typeLabel = (type) => (hasText(`type.${type}`) ? t(`type.${type}`) : type);
