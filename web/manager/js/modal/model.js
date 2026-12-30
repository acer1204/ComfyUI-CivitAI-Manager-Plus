// What the window knows about one model. No elements here.
//
// createModel({modelId, versionId, entryId}, changed) → model; changed() is called after every answer
//   modelId, versionId, entryId     the shown version, and the installed file of it that the window is about
//   info       ModelInfo of GET info/{id}, or null: not here yet, not reachable, or a file CivitAI does not know
//   card       the installed file as GET models/{id} describes it, or null
//   favorite
//   stale      info is old, and CivitAI did not answer when newer texts were asked for
//   version    the shown version of info. Without info: what the card knows of it.
//   pictures   {images, examples} of the shown version; null until they are here
//   errors     {info, card, pictures}: why the last question about it failed
//   load()     everything; reload() asks again for what may have changed
//   choose(versionId), chooseFile(entryId), setCard(card), setFavorite(id, modelId, favorite) → was it this model?
//   refresh()  has the server ask CivitAI for newer texts → Promise<boolean>
//   stop()     no more questions. Late answers are dropped.

import { get, isAbort } from "../api.js";

const POLL = 1500;

export function createModel({ modelId = null, versionId = null, entryId = null }, changed) {
  const stopper = new AbortController();
  // version id → {images, examples}
  const seen = new Map();
  let timer = 0;

  const model = {
    modelId, versionId, entryId, info: null, card: null, favorite: false, stale: false, errors: {},
    get version() {
      return model.info?.versions.find((item) => item.id === model.versionId) || versionOf(model.card);
    },
    get pictures() {
      return seen.get(model.versionId) || null;
    },
    load, reload, choose, chooseFile, setCard, setFavorite, refresh, stop,
  };

  /** One question. The error of a failed one is kept under `part`, so the rest of the window still works. */
  async function ask(part, path, params, take) {
    try {
      const answer = await get(path, params, { signal: stopper.signal });
      delete model.errors[part];
      take(answer);
    } catch (err) {
      if (isAbort(err)) return;
      model.errors[part] = err;
    }
    changed();
  }

  const askInfo = (refresh) => ask("info", `info/${model.modelId}`, { version: model.versionId, refresh }, (answer) => {
    model.info = answer.model;
    model.favorite = answer.favorite;
    model.stale = answer.stale;
  });

  function askCard() {
    const id = model.entryId;
    return ask("card", `models/${id}`, {}, (answer) => {
      if (model.entryId === id) setCard(answer.model);
    });
  }

  async function askPictures() {
    clearTimeout(timer);
    const id = model.versionId;
    await ask("pictures", `info/${model.modelId}/images/${id}`, {}, ({ images, state: examples }) => {
      seen.set(id, { images, examples });
      const version = model.info?.versions.find((item) => item.id === id);
      if (version) version.examples = examples;
    });
    if (!stopper.signal.aborted && model.versionId === id && isArriving(model.pictures?.examples)) waitForMore();
  }

  function waitForMore() {
    clearTimeout(timer);
    timer = setTimeout(() => (document.hidden ? waitForMore() : askPictures()), POLL);
  }

  async function load() {
    const card = model.entryId && askCard();
    if (!model.modelId) await card;
    if (!model.modelId || stopper.signal.aborted) return;
    await Promise.all([card, askInfo(), model.versionId && askPictures()]);
    if (model.info && !model.version) {
      // No version was named, or CivitAI no longer has it.
      const { versions } = model.info;
      model.versionId = (versions.find((item) => item.installed.length) || versions[0])?.id ?? null;
      changed();
      if (model.versionId) await askPictures();
    }
    await askInstalled();
    if (model.stale) await refresh();
  }

  /** The window may have been opened without knowing that this version is installed, or the file has a new id. */
  async function askInstalled() {
    const installed = model.info && model.version?.installed;
    if (!installed || installed.some((file) => file.id === model.card?.id)) return;
    model.card = null;
    model.entryId = installed[0]?.id ?? null;
    if (model.entryId) await askCard();
    else changed();
  }

  async function reload() {
    if (stopper.signal.aborted) return;
    if (!model.modelId) {
      await load();
      return;
    }
    await Promise.all([askInfo(), model.versionId && askPictures()]);
    if (model.card && model.info && model.version?.installed.some((file) => file.id === model.entryId)) await askCard();
    else await askInstalled();
  }

  async function choose(id) {
    if (id === model.versionId) return;
    Object.assign(model, { versionId: id, entryId: null, card: null });
    changed();
    await Promise.all([askPictures(), askInstalled()]);
  }

  async function chooseFile(id) {
    model.entryId = id;
    await askCard();
  }

  function setCard(card) {
    model.card = card;
    // The answer has the present id when the file was renamed or moved in another window.
    model.entryId = card.id;
    model.favorite = card.favorite;
    if (!card.model_id) return;
    model.modelId = card.model_id;
    model.versionId ??= card.version_id;
  }

  function setFavorite(id, ofModel, favorite) {
    if (ofModel ? ofModel !== model.modelId : id !== model.entryId) return false;
    model.favorite = favorite;
    if (model.card) model.card.favorite = favorite;
    return true;
  }

  async function refresh() {
    await askInfo(true);
    return !model.errors.info && !model.stale;
  }

  function stop() {
    clearTimeout(timer);
    stopper.abort();
  }

  return model;
}

export const isArriving = (examples) => examples?.state === "waiting" || examples?.state === "running";

const versionOf = (card) => card?.version_id && {
  id: card.version_id, name: card.version_name || "", base_model: card.base_model, published_at: card.published_at,
  trained_words: card.trigger_words, description_html: "", files: [], gone: null, paid: false, saved_by: null,
  installed: [{ id: card.id, category: card.category, name: card.name }], examples: card.examples,
};
