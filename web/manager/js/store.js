// What the browser remembers, and a tiny event bus.
//
// ui.get(key, fallback) / ui.set(key, value)   JSON values in localStorage, for this page only
// on(event, fn) → off()   ;   emit(event, data)
//
// Events:
//   "config"     settings or access changed: draw again what depends on them
//   "login"      the server wants a login
//   "downloads"  a new snapshot is in actions.downloads
//   "library"    {category} models were added, changed or removed: reload the list. With moved: [{old_id, id}] or
//                deleted: [id] when files were: the id of a model follows its name and folder
//   "favorite"   {id, model_id, favorite}

// The number is the version of the stored values. Raise it when their meaning changes (also in theme.js).
const PREFIX = "lmp.1.";
const memory = new Map();

export const ui = {
  get(key, fallback = null) {
    if (memory.has(key)) return memory.get(key);
    try {
      const raw = localStorage.getItem(PREFIX + key);
      return raw === null ? fallback : JSON.parse(raw);
    } catch {
      return fallback;
    }
  },
  set(key, value) {
    memory.set(key, value);
    try {
      localStorage.setItem(PREFIX + key, JSON.stringify(value));
    } catch {
      // Storage is full or blocked: the value lives until the tab is closed.
    }
  },
};

const listeners = new Map();

export function on(event, fn) {
  if (!listeners.has(event)) listeners.set(event, new Set());
  listeners.get(event).add(fn);
  return () => listeners.get(event).delete(fn);
}

export function emit(event, data) {
  for (const fn of [...(listeners.get(event) || [])]) {
    try {
      fn(data);
    } catch (err) {
      reportError(err);
    }
  }
}
