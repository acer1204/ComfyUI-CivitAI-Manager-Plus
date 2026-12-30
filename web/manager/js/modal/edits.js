// Saves what the user types about an installed file, by itself, a moment after the last key.
//
// createEdits(card id, {onSaved(card), onState("saving"|"saved"|"failed", err)}) → edits
//   set(name, value, wait)     name as in POST models/{id}/update; wait: milliseconds, 0 = now
//   value(name, card)          what was typed and is not saved yet, else the value of the card
//   save() → Promise<boolean>  now; false when something is still not saved
//   waiting                    true while something is not saved yet, also from the last time
// A value the server has not taken is kept until the page is closed, so opening the model again shows it.

import { post } from "../api.js";
import { on } from "../store.js";

// card id → {name: value}: what the server has not taken yet
const drafts = new Map();
const isEmpty = (draft) => !Object.keys(draft).length;

/** A file that is renamed or moved takes along what is typed about it meanwhile. */
function follow(old, id) {
  if (!drafts.has(old) || drafts.has(id)) return;
  drafts.set(id, drafts.get(old));
  drafts.delete(old);
}
on("library", ({ moved = [] }) => moved.forEach((item) => follow(item.old_id, item.id)));

// The page may be reloaded less than a moment after the last key.
addEventListener("pagehide", () => {
  for (const [id, draft] of drafts) if (!isEmpty(draft)) post(`models/${id}/update`, draft, { keepalive: true }).catch(() => {});
});

export function createEdits(id, { onSaved, onState }) {
  const draft = drafts.get(id) || {};
  drafts.set(id, draft);
  let timer = 0;
  let queue = Promise.resolve();

  function set(name, value, wait = 0) {
    draft[name] = value;
    clearTimeout(timer);
    timer = setTimeout(save, wait);
  }

  function save() {
    clearTimeout(timer);
    // One after the other, so an older text never arrives last.
    queue = queue.then(send);
    return queue;
  }

  async function send() {
    const patch = { ...draft };
    if (isEmpty(patch)) return true;
    onState("saving");
    try {
      const { model } = await post(`models/${id}/update`, patch);
      for (const name of Object.keys(patch)) if (draft[name] === patch[name]) delete draft[name];
      follow(id, model.id);
      onSaved(model);
      onState("saved");
      return true;
    } catch (err) {
      onState("failed", err);
      return false;
    }
  }

  const value = (name, saved) => (name in draft ? draft[name] : saved[name]);

  return { set, value, save, get waiting() { return !isEmpty(draft); } };
}
