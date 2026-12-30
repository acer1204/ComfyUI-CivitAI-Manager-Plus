// "Back" and the layers above the page, with a history like that of a browser: go() arrives later.

import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

// What a reload has left: the entry of the page and that of a dialog which is gone.
let entries = [{ hash: "#a", state: null }, { hash: "#a", state: { layers: 1 } }];
let at = 1;
const listeners = [];

function step(count) {
  setTimeout(() => {
    if (!entries[at + count]) return;
    at += count;
    for (const listener of [...listeners]) {
      if (listener.once) listeners.splice(listeners.indexOf(listener), 1);
      listener.fn();
    }
  }, 2);
}
Object.assign(globalThis, {
  location: { get hash() { return entries[at].hash; } },
  history: {
    get state() { return entries[at].state; },
    go: step,
    pushState(state, _, hash = entries[at].hash) {
      entries = [...entries.slice(0, at + 1), { state, hash }];
      at += 1;
    },
    replaceState(state, _, hash = entries[at].hash) { entries[at] = { state, hash }; },
  },
  addEventListener: (_, fn, { once = false } = {}) => listeners.push({ fn, once }),
  dispatchEvent: ({ type }) => shown.push([type, entries[at].hash]),
});
const shown = [];

const { followLayers, goTo, layersChanged, leaveTo, setAddress } = await import("../../web/manager/js/ui/steps.js");

const open = [];
const settled = () => new Promise((resolve) => { setTimeout(resolve, 30); });
const where = () => entries.map(({ hash, state }) => hash + "+".repeat(state?.layers || 0)).join(" ");
function show(name, onClose) {
  open.push({ name, onClose });
  layersChanged();
}
function close() {
  const { onClose } = open.pop();
  setTimeout(layersChanged);
  onClose?.();
}
followLayers({ count: () => open.length, close });
await settled();
const afterReload = [where(), at];

beforeEach(() => {
  entries = [{ hash: "#0", state: null }, { hash: "#a", state: null }];
  at = 1;
});

test("the entries of layers that a reload has closed are left", () => {
  assert.deepEqual(afterReload, ["#a #a+", 0]);
});

test("back closes one layer after the other, then it leaves the page", async () => {
  show("window");
  show("dialog");
  assert.equal(where(), "#0 #a #a+ #a++");
  for (const [names, place] of [[["window"], 2], [[], 1], [[], 0]]) {
    step(-1);
    await settled();
    assert.deepEqual([open.map(({ name }) => name), at], [names, place]);
  }
});

test("a layer that is closed by hand leaves no step, and the next one takes its place", async () => {
  show("menu");
  close();
  show("dialog");
  await settled();
  assert.deepEqual([where(), at], ["#0 #a #a+", 2]);
  close();
  await settled();
  show("quick");
  close();
  await settled();
  assert.equal(at, 1);
});

test("a layer that opens while the step of the one before is taken back", async () => {
  show("menu");
  close();
  await new Promise((resolve) => { setTimeout(resolve, 1); });
  show("dialog");
  await settled();
  assert.deepEqual([where(), at, open.length], ["#0 #a #a+", 2, 1]);
  close();
  await settled();
});

test("another place below a panel that stays open", async () => {
  const shown = [];
  show("panel");
  goTo("#b", () => shown.push(location.hash));
  assert.deepEqual([shown, where(), at], [["#b"], "#0 #a #b #b+", 3]);
  step(-1);
  await settled();
  assert.deepEqual([open.length, location.hash], [0, "#b"]);
  step(-1);
  await settled();
  assert.equal(location.hash, "#a");
});

test("another place right after a layer was closed", async () => {
  const shown = [];
  show("menu");
  close();
  await new Promise((resolve) => { setTimeout(resolve, 1); });
  goTo("#b", () => shown.push(location.hash));
  await settled();
  assert.deepEqual([shown, where(), at], [["#b"], "#0 #a #b", 2]);
});

test("a message leads away from everything that is open", async () => {
  show("window");
  show("dialog");
  leaveTo("#b");
  await settled();
  assert.deepEqual([open.length, where(), at, shown], [0, "#0 #a #b", 2, [["hashchange", "#b"]]]);
  leaveTo("#b"); // nothing is open: the same place is only drawn again
  assert.deepEqual([where(), at, shown.length], ["#0 #a #b", 2, 2]);
  step(-1);
  await settled();
  step(1);
  await settled();
  assert.deepEqual([location.hash, at], ["#b", 2]);
});

test("the address changes while a layer is open", async () => {
  for (const byBack of [false, true]) {
    entries = [{ hash: "#0", state: null }, { hash: "#a", state: null }];
    at = 1;
    let below = "";
    show("window", () => {
      below = location.hash;
      setAddress("#a2");
    });
    setAddress("#a2");
    if (byBack) step(-1);
    else close();
    await settled();
    assert.deepEqual([below, entries[at], at], ["#a", { hash: "#a2", state: null }, 1]);
  }
});

test("a link to another place closes everything", async () => {
  show("window");
  show("dialog");
  history.pushState(null, "", "#b"); // as the browser does it, and it says so
  step(0);
  await settled();
  assert.deepEqual([open.length, where(), at], [0, "#0 #a #a+ #a++ #b", 4]);
  step(-1);
  await settled();
  assert.deepEqual([location.hash, history.state], ["#a", null]);
});
