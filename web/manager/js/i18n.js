// Texts and formats in the language of the page.
//
// register({"zh-TW": {...}, "en": {...}})   add texts. One call per file in js/i18n/, written as strict JSON
//                                           (tests/test_web_static.py reads it and compares both languages)
// t(key, params)      "{name}" is replaced by params.name; "{n|model|models}" picks by params.n (1 or not)
// hasText(key), setLang(lang), getLang()
// pickLang(saved, wanted)   the language of the page: the one chosen here, else that of the browser (navigator.languages)
// sentences(...parts)   one text of several full sentences; false and empty ones are left out
// shorten(name)   the name of a model for a message of one line
// bytes(n) 218 MB · num(n) 12,345 · num(n, true) 1.2萬 · date(value) · ago(value) · eta(seconds)

const FALLBACK = "zh-TW";
const NAME_LENGTH = 40;
const tables = { "zh-TW": {}, en: {} };
let lang = FALLBACK;

export function register(texts) {
  for (const [name, table] of Object.entries(texts)) Object.assign(tables[name], table);
}

export function setLang(next) {
  lang = next in tables ? next : FALLBACK;
  document.documentElement.lang = lang === "en" ? "en" : "zh-Hant-TW";
}

export const getLang = () => lang;

export const pickLang = (saved, wanted) => saved ?? (wanted.some((name) => /^zh\b/i.test(name)) ? "zh-TW" : "en");

export const shorten = (name) => (name.length > NAME_LENGTH ? `${name.slice(0, NAME_LENGTH - 1).trimEnd()}…` : name);

export const hasText = (key) => key in tables[lang] || key in tables[FALLBACK];

export function t(key, params = {}) {
  const text = tables[lang][key] ?? tables[FALLBACK][key] ?? key;
  return text.replace(/\{(\w+)(?:\|([^|}]*)\|([^}]*))?\}/g, (whole, name, one, many) => {
    if (one !== undefined) return Number(params[name]) === 1 ? one : many;
    return params[name] ?? whole;
  });
}

/** Chinese puts no blank after a full stop. */
export const sentences = (...parts) => parts.filter(Boolean).join(lang === "en" ? " " : "");

export function bytes(n) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = Number(n) || 0;
  let unit = 0;
  while (value >= 1000 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const digits = unit < 2 || value >= 100 ? 0 : 1;
  return `${Number(value.toFixed(digits))} ${units[unit]}`;
}

export function num(n, compact = false) {
  return new Intl.NumberFormat(lang, compact ? { notation: "compact", maximumFractionDigits: 1 } : {}).format(n || 0);
}

function toDate(value) {
  // "2026-12-29 16:28:00" is local time and not understood by every browser with the blank.
  const day = new Date(typeof value === "string" ? value.replace(" ", "T") : value);
  return value && !Number.isNaN(day.getTime()) ? day : null;
}

export function date(value) {
  const day = toDate(value);
  return day ? new Intl.DateTimeFormat(lang, { dateStyle: "medium" }).format(day) : "";
}

const STEPS = [["year", 31536000], ["month", 2592000], ["day", 86400], ["hour", 3600], ["minute", 60]];

export function ago(value) {
  const day = toDate(value);
  if (!day) return "";
  const seconds = (day.getTime() - Date.now()) / 1000;
  const [unit, size] = STEPS.find(([, step]) => Math.abs(seconds) >= step) || ["second", 1];
  return new Intl.RelativeTimeFormat(lang, { numeric: "auto" }).format(Math.trunc(seconds / size), unit);
}

export function eta(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  if (seconds < 60) return t("eta.seconds", { n: Math.max(1, Math.round(seconds)) });
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return t("eta.minutes", { n: minutes });
  return t("eta.hours", { h: Math.floor(minutes / 60), m: minutes % 60 });
}
