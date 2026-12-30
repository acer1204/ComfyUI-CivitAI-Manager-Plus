// Calls to the server.
//
// get(path, params, {signal}) / post(path, body, {signal, keepalive}) / upload(path, formData) → the answer without surprises:
//   it resolves only for {"ok": true}. Everything else throws ApiError{code, params, status}.
//   Lists in params are repeated (?type=a&type=b), booleans become 1 / 0, null, undefined and "" are left out.
//   keepalive: the browser sends it to the end, also when the page goes away meanwhile (up to 64 KB).
//   An aborted call throws the browser's AbortError: test with isAbort(err).
// mediaUrl(url)     relative addresses from the server → absolute; others stay as they are
// errorText(err)    one sentence for the user

import { bytes, hasText, t } from "./i18n.js";
import { emit } from "./store.js";

// Relative to the page, so it also works below a sub-path of a reverse proxy.
const BASE = new URL("api/lmp/", location.href);

export class ApiError extends Error {
  constructor(code, params, status = 0, message = "") {
    super(message || code);
    this.name = "ApiError";
    this.code = code;
    this.params = params || {};
    this.status = status;
  }
}

export const isAbort = (err) => err?.name === "AbortError";

export function get(path, params = {}, { signal } = {}) {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    for (const item of Array.isArray(value) ? value : [value]) {
      if (item === null || item === undefined || item === "") continue;
      query.append(key, typeof item === "boolean" ? Number(item) : item);
    }
  }
  const text = query.toString();
  return call(text ? `${path}?${text}` : path, { signal });
}

export function post(path, body = {}, { signal, keepalive } = {}) {
  return call(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-LMP": "1" },
    body: JSON.stringify(body),
    signal,
    keepalive,
  });
}

export function upload(path, formData) {
  return call(path, { method: "POST", headers: { "X-LMP": "1" }, body: formData });
}

async function call(path, init) {
  let response;
  let data = null;
  try {
    response = await fetch(new URL(path, BASE), init);
    data = await response.json();
  } catch (err) {
    if (isAbort(err)) throw err;
    if (!response) throw new ApiError("unreachable");
  }
  if (response.ok && data?.ok) return data;
  // A proxy in front of a stopped ComfyUI answers 502 to 504 with a page of its own.
  const fallback = response.status >= 502 && response.status <= 504 ? "unreachable" : "internal";
  const error = new ApiError(data?.error || fallback, data?.params, response.status, data?.message);
  if (error.code === "login_needed") emit("login");
  throw error;
}

export function mediaUrl(url) {
  return url ? new URL(url, BASE).href : "";
}

export function errorText(err) {
  if (!(err instanceof ApiError)) {
    // {code, params} as stored in download rows and tasks.
    if (err?.code) return textFor(err.code, err.params);
    console.error(err);
    return t("error.internal");
  }
  return textFor(err.code, err.params, err.message);
}

function textFor(code, params, message = "") {
  const values = { ...params };
  if (values.needed !== undefined) Object.assign(values, { reason: "sizes", needed: bytes(values.needed), free: bytes(values.free) });
  for (const key of [`error.${code}.${values.reason}`, `error.${code}`]) if (hasText(key)) return t(key, values);
  return message && message !== code ? message : t("error.internal");
}
