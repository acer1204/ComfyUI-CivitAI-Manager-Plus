// Text of the LoRA list: <lora:NAME:MODEL> or <lora:NAME:MODEL:CLIP>. A line starting with // is switched off.
// Same rules as lmp/lora_syntax.py; tests/js/syntax_cases.json holds the cases for both.

const MODEL_EXTENSION = /\.(safetensors|ckpt|pt|pt2|bin|pth|sft|gguf)$/i;
const NUMBER = /^[+-]?(?:\d+\.?\d*|\.\d+)$/;

/** @returns {{name: string, strength_model: number, strength_clip: number, enabled: boolean}[]} */
export function parse(text) {
  const entries = [];
  for (const line of text.split("\n")) {
    const enabled = !line.trimStart().startsWith("//");
    for (const [, tag] of line.matchAll(/<lora:([^<>]+)>/gi)) {
      // Only numbers at the end are strengths: on Linux a file name may hold a colon.
      const parts = tag.split(":");
      const numbers = [];
      while (parts.length > 1 && numbers.length < 2 && NUMBER.test(parts.at(-1).trim())) {
        numbers.unshift(Number(parts.pop()));
      }
      const name = parts.join(":").trim();
      const [strength_model = 1, strength_clip = strength_model] = numbers;
      if (name) entries.push({ name, strength_model, strength_clip, enabled });
    }
  }
  return entries;
}

export function format(entries) {
  return entries.map((entry) => (entry.enabled ? "" : "// ") + formatTag(entry)).join("\n");
}

function formatTag({ name, strength_model, strength_clip }) {
  const [model, clip] = [strength_model, strength_clip].map(formatNumber);
  return clip === model ? `<lora:${name}:${model}>` : `<lora:${name}:${model}:${clip}>`;
}

export function formatNumber(value) {
  const text = value.toFixed(4).replace(/\.?0+$/, "");
  return text === "-0" ? "0" : text;
}

/** A prompt without its <lora:…> tags and the commas they leave behind. */
export function stripLoras(text) {
  if (!/<lora:/i.test(text)) return text;
  return text.replace(/<lora:[^<>]*>/gi, "").replace(/,[ \t]*(?=,)/g, "").replace(/^[\s,]+|\s+$/g, "");
}

/** Add `added` to `entries`: a LoRA that is already listed gets the new strength and is switched on. */
export function merge(entries, added) {
  const result = entries.map((entry) => ({ ...entry }));
  for (const { name, strength_model = 1, strength_clip = strength_model } of added) {
    const known = findEntry(result, name);
    if (known) Object.assign(known, { strength_model, strength_clip, enabled: true });
    else result.push({ name, strength_model, strength_clip, enabled: true });
  }
  return result;
}

export function findEntry(entries, name) {
  return entries.find((entry) => plainName(entry.name) === plainName(name));
}

/** The library cards a written name fits, by the rules of resolve() in lora_syntax.py. Several: ComfyUI's order decides. */
export function matchCards(cards, name) {
  const wanted = name.replaceAll("\\", "/");
  const stem = (card) => withoutExtension(card.file_name);
  const rules = [
    [wanted, cardPath],
    [wanted, (card) => withoutExtension(cardPath(card))],
    [fileName(name), stem],
    [withoutExtension(fileName(name)), stem],
  ];
  for (const [key, part] of rules) {
    for (const fold of [(text) => text, (text) => text.toLowerCase()]) {
      const found = cards.filter((card) => fold(part(card)) === fold(key));
      // The same path below two model folders is one name for ComfyUI.
      if (found.length) return found.filter((card, i) => found.findIndex((other) => cardPath(other) === cardPath(card)) === i);
    }
  }
  return [];
}

export function cardPath(card) {
  return card.folder ? `${card.folder}/${card.file_name}` : card.file_name;
}

/** The last part of a written name. */
export function fileName(name) {
  return name.replaceAll("\\", "/").split("/").at(-1);
}

function plainName(name) {
  return withoutExtension(name.replaceAll("\\", "/")).toLowerCase();
}

function withoutExtension(path) {
  return path.replace(MODEL_EXTENSION, "");
}
