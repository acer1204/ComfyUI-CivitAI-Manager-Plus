// Requests to the LoRA manager on the ComfyUI server.

import { api } from "../../scripts/api.js";
import { fileName, matchCards } from "./lora_syntax.js";

const KEEP_MS = 30_000;
const BLUR_FROM_LEVEL = 4;

/** Resolves to the answer. Rejects with an Error whose `code` is the error code of the server. */
export async function request(path, { body, signal } = {}) {
  const options = body
    ? { method: "POST", headers: { "Content-Type": "application/json", "X-LMP": "1" }, body: JSON.stringify(body) }
    : {};
  const response = await api.fetchApi(`/lmp/${path}`, { ...options, signal });
  const data = await response.json();
  if (!data.ok) throw Object.assign(new Error(data.message || data.error), { code: data.error });
  return data;
}

export function listLoras(filters, signal) {
  const query = new URLSearchParams({ category: "loras", page_size: "50", ...filters });
  return request(`models?${query}`, { signal });
}

const cache = new Map(); // key -> {time, answer}

function cached(key, load) {
  const known = cache.get(key);
  if (known && performance.now() - known.time < KEEP_MS) return known.answer;
  const answer = load();
  cache.set(key, { time: performance.now(), answer });
  answer.catch(() => cache.delete(key));
  return answer;
}

/** The library cards that fit a name in the list: one, or several files with the same name. undefined while a scan may still find one. */
export function findCards(name) {
  return cached(`cards ${name}`, async () => {
    const { items, scanning } = await listLoras({ stem: fileName(name) });
    const cards = matchCards(items, name);
    return cards.length || !scanning ? cards : undefined;
  });
}

/** An <img> with the cover of a card, or null. Blurred like on the manager page. */
export function coverOf(card) {
  if (!card.preview) return null;
  const image = document.createElement("img");
  image.alt = "";
  image.loading = "lazy";
  image.src = api.apiURL(`/lmp/${card.preview.url}`);
  image.addEventListener("error", () => image.remove());
  if (card.nsfw_level >= BLUR_FROM_LEVEL) {
    image.classList.add("lmp-blur");
    cached("config", () => request("config"))
      .then(({ settings }) => image.classList.toggle("lmp-blur", settings.nsfw_mode !== "show"), () => {});
  }
  return image;
}
