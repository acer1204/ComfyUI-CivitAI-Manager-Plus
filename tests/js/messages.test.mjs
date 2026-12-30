// What the manager page has sent while this ComfyUI tab was frozen: every message counts, in its order, once.

import assert from "node:assert/strict";
import { register } from "node:module";
import { test } from "node:test";
import { FakeGraph, canvas, nodes } from "./fake_graph.mjs";

// ComfyUI serves these two files.
register(`data:text/javascript,${encodeURIComponent(`export const resolve = (name, context, next) => {
  const file = /scripts\\/(app|api)\\.js$/.exec(name);
  return file ? { url: "data:text/javascript,export const " + file[1] + " = globalThis.comfy." + file[1], shortCircuit: true } : next(name, context);
};`)}`);

const toasts = [];
const acks = [];
let kept = [];
let inTime = false;
const listeners = {};
const listen = (event, fn) => { listeners[event] = fn; };
const answers = {
  "/lmp/workflow/active": () => ({ messages: kept.splice(0) }),
  "/lmp/workflow/ack": (body) => {
    acks.push(body);
    return { in_time: inTime };
  },
};
let extension;
globalThis.window = { addEventListener: listen, LiteGraph: { createNode: () => nodes.plus() } };
globalThis.document = { addEventListener: listen, hidden: false };
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.comfy = {
  app: {
    registerExtension: (it) => { extension = it; },
    extensionManager: { toast: { add: ({ severity, summary }) => toasts.push([severity, summary]) }, setting: { get: () => "en" } },
    ui: { settings: { getSettingValue: () => "en" } },
  },
  api: {
    clientId: "tab", addEventListener: listen, removeEventListener() {},
    fetchApi: async (path, { body }) => ({ json: async () => ({ ok: true, ...answers[path](JSON.parse(body)) }) }),
  },
};
await import("../../web/comfyui/lmp.js");
extension.setup();

const lora = (name) => ({ event: "lmp.loras", data: { mode: "append", request_id: name, entries: [{ name, strength_model: 1, strength_clip: 1 }] } });
async function lookAt(graph, messages) {
  comfy.app.canvas = canvas(graph);
  kept = messages;
  toasts.length = acks.length = 0;
  extension.afterConfigureGraph();
  listeners.focus();
  await new Promise((resolve) => { setTimeout(resolve, 20); });
}

test("all messages are applied, and one that comes twice only once", async () => {
  const graph = new FakeGraph();
  const node = graph.add(nodes.plus());
  node.connect(0, graph.add(nodes.sampler()), 0);
  await lookAt(graph, [lora("a"), lora("b"), lora("c")]);
  assert.equal(node.widgets[0].value, "<lora:a:1>\n<lora:b:1>\n<lora:c:1>");
  assert.deepEqual([acks.map((ack) => ack.request_id), toasts.length], [["a", "b", "c"], 3]);
  listeners["lmp.loras"]({ detail: { ...lora("b").data } });
  await new Promise((resolve) => { setTimeout(resolve, 20); });
  assert.deepEqual([node.widgets[0].value, toasts.length], ["<lora:a:1>\n<lora:b:1>\n<lora:c:1>", 3]);
});

test("a question that comes too late for the page is told here", async () => {
  const graph = new FakeGraph();
  for (let i = 0; i < 2; i += 1) graph.add(nodes.plus()).connect(0, graph.add(nodes.sampler()), 0);
  await lookAt(graph, [lora("late")]);
  assert.deepEqual([acks[0].status, toasts.map(([kind]) => kind)], ["choose", ["warn"]]);
  inTime = true;
  await lookAt(graph, [lora("asked in time")]);
  assert.deepEqual([acks[0].status, toasts], ["choose", []]);
});

test("after a long sleep the messages come from both sides, and still count once", async () => {
  const graph = new FakeGraph();
  const node = graph.add(nodes.plus());
  node.connect(0, graph.add(nodes.sampler()), 0);
  const messages = Array.from({ length: 30 }, (_, i) => lora(`long_${i}`));
  messages[0].data.mode = "replace";
  comfy.app.canvas = canvas(graph);
  for (const { event, data } of messages) listeners[event]({ detail: data });
  await lookAt(graph, messages.filter((_, i) => i % 2 === 0)); // the server keeps only the newest prompt, so it has fewer
  assert.deepEqual([node.widgets[0].value.split("\n").length, toasts.length], [30, 0]);
});

test("a node grows with its list and goes back to the height that the user chose", async () => {
  const { fitHeight } = await import("../../web/comfyui/lora_list.js");
  let needed = 182;
  const node = { size: [360, 230], flags: {}, computeSize: () => [360, needed], setSize(size) { this.size = size; } };
  const heights = (...lists) => lists.map((height) => {
    needed = height;
    fitHeight(node);
    return node.size[1];
  });
  assert.deepEqual(heights(182, 242, 392, 306, 182), [230, 242, 392, 306, 230]);
  heights(242);
  node.size = [360, 500]; // pulled by the user
  assert.deepEqual(heights(182, 600, 182), [500, 600, 500]);
  node.flags.collapsed = true; // computeSize() leaves the list out
  assert.deepEqual(heights(94, 700), [500, 500]);
  node.flags.collapsed = false;
  window.LiteGraph.vueNodesMode = true;
  assert.deepEqual(heights(94, 700), [500, 500]);
});
