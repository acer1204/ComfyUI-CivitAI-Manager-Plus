// The parts of the page that work without a DOM: what happens when an answer comes later than the next change.

import assert from "node:assert/strict";
import { test } from "node:test";

const leaving = [];
Object.assign(globalThis, {
  location: new URL("http://127.0.0.1/loras-plus"),
  document: { hidden: false, addEventListener() {} },
  history: { state: null },
  addEventListener: (event, fn) => { if (event === "pagehide") leaving.push(fn); },
});

// Every question waits here until the test answers it: {path, body, keepalive, answer(data)}
const questions = [];
globalThis.fetch = (url, { body, keepalive } = {}) => new Promise((resolve) => {
  questions.push({
    path: url.pathname.split("/lmp/")[1], body: body && JSON.parse(body), keepalive,
    answer: (data) => resolve({ ok: !data.error, status: data.error ? 500 : 200, json: async () => ({ ok: !data.error, ...data }) }),
  });
});
async function question() {
  while (!questions.length) await new Promise((resolve) => { setTimeout(resolve, 5); });
  return questions.shift();
}

const { emit } = await import("../../web/manager/js/store.js");
const { createEdits } = await import("../../web/manager/js/modal/edits.js");
const { createModel } = await import("../../web/manager/js/modal/model.js");
const { followTask } = await import("../../web/manager/js/library/tasks.js");
const { placeNames } = await import("../../web/manager/js/library/files.js");
const { filtersOf, readState, writeState } = await import("../../web/manager/js/library/state.js");
const { config } = await import("../../web/manager/js/config.js");
const { pickLang } = await import("../../web/manager/js/i18n.js");

const silent = { onSaved() {}, onState() {} };
const LATER = 1e6;

test("the page speaks the language that was chosen here, else that of the browser", () => {
  assert.equal(pickLang("en", ["zh-TW"]), "en");
  assert.equal(pickLang("zh-TW", ["en-US"]), "zh-TW");
  for (const wanted of [["zh-TW", "en"], ["en-US", "zh-Hant-TW"], ["zh"]]) assert.equal(pickLang(null, wanted), "zh-TW");
  for (const wanted of [["en-US"], ["ja", "en"], []]) assert.equal(pickLang(null, wanted), "en");
});

test("text that was refused goes along with a file that moves", async () => {
  const edits = createEdits("old", silent);
  edits.set("notes", "typed", LATER);
  const saved = edits.save();
  (await question()).answer({ error: "internal" });
  assert.equal(await saved, false);
  emit("library", { category: "loras", moved: [{ old_id: "old", id: "new" }] });
  const again = createEdits("new", silent);
  assert.equal(again.value("notes", { notes: "" }), "typed");
  assert.equal(createEdits("old", silent).waiting, false);
  const done = again.save();
  (await question()).answer({ model: { id: "new" } });
  assert.equal(await done, true);
  assert.equal(again.waiting, false);
});

test("what is typed while the answer shows a new id belongs to the new id", async () => {
  const edits = createEdits("a", silent);
  edits.set("notes", "one", LATER);
  const saved = edits.save();
  const { path, body, answer } = await question();
  assert.deepEqual([path, body], ["models/a/update", { notes: "one" }]);
  edits.set("notes", "one two", LATER);
  answer({ model: { id: "b" } });
  await saved;
  assert.equal(createEdits("b", silent).value("notes", { notes: "one" }), "one two");
  edits.save();
  (await question()).answer({ model: { id: "b" } });
});

test("a page that goes away sends what was typed last", async () => {
  const edits = createEdits("c", silent);
  edits.set("notes", "last words", LATER);
  for (const fn of leaving) fn();
  const { path, body, keepalive, answer } = await question();
  assert.deepEqual([path, body, keepalive], ["models/c/update", { notes: "last words" }, true]);
  assert.equal(questions.length, 0);
  answer({ model: { id: "c" } });
  const saved = edits.save();
  (await question()).answer({ model: { id: "c" } });
  await saved;
});

test("the window follows the id of a file that was renamed elsewhere", async () => {
  const model = createModel({ entryId: "old" }, () => {});
  const loaded = model.load();
  (await question()).answer({ model: { id: "new", model_id: null, favorite: false } });
  await loaded;
  assert.equal(model.entryId, "new");
});

test("a model folder that was added while this page was open", () => {
  config.categories = [{ key: "loras", roots: [{ path: "D:\\loras" }] }];
  const files = [{ root_index: 0, folder: "a" }, { root_index: 1, folder: "b" }];
  assert.deepEqual(files.map(placeNames("loras", files)), ["D:/loras/a", "b"]);
});

test("the address says what its folder is a path of", () => {
  const byKind = readState({ category: "loras", by: "kind", folder: "Pony/style" });
  assert.deepEqual(writeState(byKind), { category: "loras", by: "kind", folder: "Pony/style" });
  assert.equal(filtersOf(byKind).by, "kind");
  assert.equal(readState({ folder: "Pony" }).by, "folder"); // an address from before there was a choice
  assert.equal(readState({ category: "loras", by: "x" }).by, ""); // the page takes the one used last
});

test("a task that starts while an older answer is on its way goes on", async () => {
  followTask({ id: "first", status: "running" });
  const older = await question();
  let ended = null;
  followTask({ id: "second", status: "running" }).then((task) => { ended = task.status; });
  older.answer({ tasks: [{ id: "first", status: "done" }] });
  const newer = await question();
  assert.equal(ended, null);
  newer.answer({ tasks: [{ id: "first", status: "done" }, { id: "second", status: "done" }] });
  await new Promise((resolve) => { setTimeout(resolve, 20); });
  assert.equal(ended, "done");
});
