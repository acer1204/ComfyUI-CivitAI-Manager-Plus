import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { applyLoras, applyPrompt, loraWidget } from "../../web/comfyui/edit.js";
import { findInsertionPoint, locate, placeId, screenScope } from "../../web/comfyui/graph.js";
import { FakeGraph, FakeNode, canvas, combo, host, nodes, number, subgraph, textBox } from "./fake_graph.mjs";

const create = (type) => {
  assert.equal(type, "LMP_LoraLoader");
  return nodes.plus();
};
const send = (view, message = {}) => applyLoras(view, { mode: "append", entries: [{ name: "new", strength_model: 0.8, strength_clip: 0.8 }], ...message }, create);
const listOf = (node) => loraWidget(node).value;

/** [node type, output slot] on the other side of an input. */
function source(graph, node, slot) {
  const link = graph.getLink(node.inputs[slot].link);
  return link && [graph.getNodeById(link.origin_id), link.origin_slot];
}

function simple() {
  const graph = new FakeGraph();
  const checkpoint = graph.add(nodes.checkpoint());
  const positive = graph.add(nodes.encode());
  const negative = graph.add(nodes.encode());
  const sampler = graph.add(nodes.sampler());
  checkpoint.connect(0, sampler, 0);
  checkpoint.connect(1, positive, 0);
  checkpoint.connect(1, negative, 0);
  positive.connect(0, sampler, 1);
  negative.connect(0, sampler, 2);
  return { graph, checkpoint, positive, negative, sampler };
}

// ---------------------------------------------------------------- lmp.loras

test("adds to the only list, one undo step", () => {
  const graph = new FakeGraph();
  const node = graph.add(nodes.plus({ text: "<lora:old:1>" }));
  node.connect(0, graph.add(nodes.sampler()), 0);
  const view = canvas(graph);
  assert.deepEqual(send(view), { status: "done", code: "loras_added", params: { title: "LoRA Loader Plus", count: 1, off: false } });
  assert.equal(listOf(node), "<lora:old:1>\n<lora:new:0.8>");
  assert.equal(view.undoSteps, 1);
  assert.equal(send(view, { mode: "replace" }).code, "loras_replaced");
  assert.equal(listOf(node), "<lora:new:0.8>");
});

test("several lists: the selected one, else the user chooses", () => {
  const graph = new FakeGraph();
  const first = graph.add(nodes.plus({ title: "one" }));
  const second = graph.add(nodes.plus({ title: "two" }));
  const view = canvas(graph);
  const answer = send(view);
  assert.equal(answer.status, "choose");
  assert.equal(answer.code, "choose_node");
  assert.deepEqual(answer.candidates.map(({ title }) => title), ["one", "two"]);
  assert.equal(view.undoSteps, 0);
  assert.equal(send(view, { node_id: answer.candidates[1].node_id }).status, "done");
  assert.deepEqual([listOf(first), listOf(second)], ["", "<lora:new:0.8>"]);
  send(canvas(graph, [first]));
  assert.equal(listOf(first), "<lora:new:0.8>");
  assert.equal(send(canvas(graph, [first, second])).status, "choose");
  first.mode = 2;
  assert.equal(send(view).status, "done");
  assert.equal(send(view, { node_id: "gone" }).status, "done");
});

test("choices with the same title show the number of the node, and the beginning of the list", () => {
  const graph = new FakeGraph();
  for (const id of [3, 8]) graph.add(nodes.plus({ id }));
  graph.add(nodes.plus({ id: 9, title: "own", text: `<lora:a:1>\n${"<lora:b:1>".repeat(20)}` }));
  const { candidates } = send(canvas(graph));
  assert.deepEqual(candidates.map(({ title }) => title), ["LoRA Loader Plus #3", "LoRA Loader Plus #8", "own"]);
  assert.deepEqual(candidates.map(({ text }) => text), ["", "", `<lora:a:1> ${"<lora:b:1>".repeat(20)}`.slice(0, 80)]);
});

test("a list that is switched off or connected to nothing is reported, and one in use comes first", () => {
  const { graph, sampler } = simple();
  const idle = graph.add(nodes.plus({ title: "idle" }));
  assert.deepEqual(send(canvas(graph)).params, { title: "idle", count: 1, off: true });
  idle.connect(0, graph.add(nodes.lora()), 0); // a loader that is connected to nothing either
  assert.equal(send(canvas(graph)).params.off, true);
  const used = graph.add(nodes.plus({ title: "used" }));
  used.connect(0, sampler, 0);
  assert.deepEqual(send(canvas(graph)).params, { title: "used", count: 1, off: false });
  used.mode = 4;
  assert.equal(send(canvas(graph, [used])).params.off, true);
});

test("a list inside a subgraph is used when there is none in use on screen", () => {
  const { graph } = simple();
  const inner = subgraph("generate", [], [["LATENT"]]);
  const node = inner.add(nodes.plus());
  const sampler = inner.add(nodes.sampler());
  node.connect(0, sampler, 0);
  inner.link(sampler.id, 0, -20, 0);
  graph.add(host(inner));
  graph.add(host(inner)); // the same list again
  assert.deepEqual(send(canvas(graph)), { status: "done", code: "loras_added", params: { title: "LoRA Loader Plus", count: 1, off: false } });
  assert.equal(listOf(node), "<lora:new:0.8>");
  assert.equal(graph.nodes.length, 6);
  const own = graph.add(nodes.plus());
  own.connect(0, graph.nodes[3], 0);
  send(canvas(graph));
  assert.equal(listOf(own), "<lora:new:0.8>");
});

test("a list fed by a link is not touched", () => {
  const graph = new FakeGraph();
  const node = graph.add(nodes.plus({ text: "x" }));
  graph.add(new FakeNode("PrimitiveString", { outputs: [["STRING"]] })).connect(0, node, 2);
  assert.deepEqual(send(canvas(graph)), { status: "failed", code: "widget_linked", params: { title: "LoRA Loader Plus" } });
  assert.equal(listOf(node), "x");
});

// ---------------------------------------------------------------- new node

test("goes behind the checkpoint and takes MODEL and CLIP over", () => {
  const { graph, checkpoint, positive, negative, sampler } = simple();
  graph.getLink(sampler.inputs[0].link).parentId = 7; // runs through a reroute point
  const view = canvas(graph);
  assert.deepEqual(send(view), {
    status: "done", code: "node_inserted", params: { title: "LoRA Loader Plus", count: 1, after: "CheckpointLoaderSimple" },
  });
  const node = graph.nodes.at(-1);
  assert.equal(listOf(node), "<lora:new:0.8>");
  assert.deepEqual(source(graph, node, 0), [checkpoint, 0]);
  assert.deepEqual(source(graph, node, 1), [checkpoint, 1]);
  assert.deepEqual(source(graph, sampler, 0), [node, 0]);
  assert.equal(graph.getLink(sampler.inputs[0].link).parentId, 7);
  assert.deepEqual(source(graph, positive, 0), [node, 1]);
  assert.deepEqual(source(graph, negative, 0), [node, 1]);
  assert.equal(checkpoint.outputs[0].links.length, 1);
  assert.equal(view.undoSteps, 1);
});

test("goes behind the last LoRA loader; muted and bypassed ones do not count", () => {
  const { graph, checkpoint, sampler } = simple();
  const [first, last, off] = [nodes.lora(), nodes.lora({ title: "last" }), nodes.lora({ mode: 4 })].map((node) => graph.add(node));
  checkpoint.connect(0, first, 0);
  first.connect(0, last, 0);
  last.connect(0, off, 0);
  off.connect(0, sampler, 0);
  assert.equal(send(canvas(graph)).params.after, "last");
  assert.deepEqual(source(graph, off, 0)[0], graph.nodes.at(-1));
  assert.equal(graph.nodes.at(-1).inputs[1].link, null); // the CLIP of "last" was not in use
});

test("a node between two loaders does not hide that they are one chain", () => {
  const { graph, checkpoint, sampler } = simple();
  const [first, last] = [nodes.lora(), nodes.lora()].map((node) => graph.add(node));
  const inner = subgraph("patch", [["model", "MODEL"]], [["MODEL"]]);
  const patch = inner.add(new FakeNode("ModelPatch", { inputs: [["model", "MODEL"]], outputs: [["MODEL"]] }));
  inner.link(-10, 0, patch.id, 0);
  inner.link(patch.id, 0, -20, 0);
  const box = graph.add(host(inner));
  checkpoint.connect(0, first, 0);
  first.connect(0, box, 0);
  box.connect(0, last, 0);
  last.connect(0, sampler, 0);
  assert.equal(findInsertionPoint(screenScope(graph)), last);
});

test("a loader that is connected to nothing is no place for the new node", () => {
  const { graph, checkpoint, sampler } = simple();
  const [idle, behind, used] = [nodes.lora({ title: "idle" }), nodes.lora({ title: "behind" }), nodes.lora({ title: "used" })].map((node) => graph.add(node));
  checkpoint.connect(0, idle, 0);
  idle.connect(0, behind, 0);
  assert.equal(findInsertionPoint(screenScope(graph)), checkpoint);
  checkpoint.connect(0, used, 0);
  used.connect(0, sampler, 0);
  assert.equal(findInsertionPoint(screenScope(graph)), used);
});

test("no clear place: the node is added without links", () => {
  const { graph } = simple();
  graph.add(nodes.unet());
  const view = canvas(graph);
  assert.equal(send(view).code, "node_unconnected");
  const node = graph.nodes.at(-1);
  assert.deepEqual(node.pos, [1200, 2100]);
  assert.ok(node.inputs.every((input) => input.link == null));
  assert.equal(send(canvas(new FakeGraph())).code, "node_unconnected");
});

test("inside an opened subgraph the output side is taken over too", () => {
  const graph = subgraph("loader", [], [["MODEL"], ["CLIP"]]);
  const checkpoint = graph.add(nodes.checkpoint());
  graph.link(checkpoint.id, 0, -20, 0);
  graph.link(checkpoint.id, 1, -20, 1);
  assert.equal(send(canvas(graph)).code, "node_inserted");
  const node = graph.nodes.at(-1);
  for (const slot of [0, 1]) {
    const link = graph.getLink(graph.outputs[slot].linkIds[0]);
    assert.deepEqual([link.origin_id, link.origin_slot], [node.id, slot]);
  }
});

test("the new node does not cover others", () => {
  const { graph, checkpoint, positive, negative, sampler } = simple();
  positive.pos = [240, 0];
  negative.pos = [240, 160];
  sampler.pos = [500, 700];
  assert.equal(send(canvas(graph)).code, "node_inserted");
  const node = graph.nodes.at(-1);
  assert.equal(node.pos[0], checkpoint.pos[0] + checkpoint.size[0] + 40);
  for (const other of [positive, negative, sampler]) {
    assert.ok(node.pos[1] - 30 >= other.pos[1] + other.size[1] || node.pos[1] + node.size[1] <= other.pos[1] - 30);
  }
});

// ---------------------------------------------------------------- lmp.prompt

const message = {
  prompt: "a cat <lora:x:1>", negative_prompt: "blurry",
  params: { seed: 5, steps: 30, cfg_scale: 6.5, comfy_sampler: "dpmpp_2m", comfy_scheduler: "karras" },
};
const all = ["prompt", "negative_prompt", "seed", "steps", "cfg_scale", "comfy_sampler", "comfy_scheduler"];
const valuesOf = (node) => node.widgets.map((widget) => widget.value);

test("fills the encoders and the sampler", () => {
  const { graph, positive, negative, sampler } = simple();
  const view = canvas(graph);
  const called = [];
  sampler.widgets[1].callback = (value) => called.push(value);
  assert.deepEqual(applyPrompt(view, message), { status: "done", code: "prompt_applied", params: { title: "CLIPTextEncode", set: all } });
  assert.deepEqual([valuesOf(positive), valuesOf(negative), valuesOf(sampler)], [["a cat"], ["blurry"], [5, 30, 6.5, "dpmpp_2m", "karras"]]);
  assert.deepEqual(called, [30]);
  assert.equal(view.undoSteps, 1);
});

test("missing, invalid and linked parameters are skipped", () => {
  const { graph, sampler, negative } = simple();
  negative.widgets[0].value = "keep";
  graph.add(new FakeNode("PrimitiveInt", { outputs: [["INT"]] })).connect(0, sampler, 4);
  const answer = applyPrompt(canvas(graph), { prompt: "a", negative_prompt: "<lora:x:1>", params: { seed: 5, steps: 0, comfy_sampler: "own", cfg_scale: null } });
  assert.deepEqual(answer.params.set, ["prompt"]);
  assert.deepEqual([valuesOf(sampler), valuesOf(negative)], [[0, 20, 8, "euler", "simple"], ["keep"]]);
});

test("follows ControlNet on the right side and a linked text", () => {
  const { graph, positive, negative, sampler } = simple();
  const control = graph.add(new FakeNode("ControlNetApplyAdvanced", {
    inputs: [["positive", "CONDITIONING"], ["negative", "CONDITIONING"]], outputs: [["positive", "CONDITIONING"], ["negative", "CONDITIONING"]],
  }));
  positive.connect(0, control, 0);
  negative.connect(0, control, 1);
  control.connect(0, sampler, 1);
  control.connect(1, sampler, 2);
  const text = graph.add(new FakeNode("PrimitiveStringMultiline", { outputs: [["STRING"]], widgets: [textBox("value")] }));
  text.connect(0, positive, 1);
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all);
  assert.deepEqual([valuesOf(text), valuesOf(positive), valuesOf(negative)], [["a cat"], [""], ["blurry"]]);
});

// ---------------------------------------------------------------- several passes

test("a second pass gets the parameters too, except the seed and what it does in its own way", () => {
  const { graph, positive, negative, sampler } = simple();
  const second = graph.add(nodes.sampler());
  positive.connect(0, second, 1);
  negative.connect(0, second, 2);
  sampler.connect(0, second, 3);
  second.widgets[1].value = 8;
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all);
  assert.deepEqual([valuesOf(sampler), valuesOf(second)], [[5, 30, 6.5, "dpmpp_2m", "karras"], [0, 8, 6.5, "dpmpp_2m", "karras"]]);
});

/** Two samplers that share one schedule; `first` runs up to `at`. */
function split({ at = 10, ...second } = {}) {
  const { graph, positive, negative, sampler } = simple();
  graph.nodes.splice(graph.nodes.indexOf(sampler), 1);
  const low = graph.add(nodes.part({ title: "low", start: at, ...second }));
  const high = graph.add(nodes.part({ title: "high", end: at }));
  for (const pass of [high, low]) {
    positive.connect(0, pass, 1);
    negative.connect(0, pass, 2);
  }
  high.connect(0, low, 3);
  return { graph, positive, high, low };
}

test("passes that share the steps: all get the parameters, and the hand-over moves along", () => {
  const { graph, high, low } = split();
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all);
  assert.deepEqual([valuesOf(high), valuesOf(low)], [[5, 30, 6.5, "dpmpp_2m", "karras", 0, 15], [0, 30, 6.5, "dpmpp_2m", "karras", 15, 10000]]);
});

test("passes that share the steps but not the CFG keep their CFG", () => {
  const { graph, high, low } = split({ cfg: 1 });
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all.filter((name) => name !== "cfg_scale"));
  assert.deepEqual([valuesOf(high)[2], valuesOf(low)[2]], [8, 1]);
});

test("steps stay when the hand-over is linked or would leave a pass without steps", () => {
  const { graph, high, low } = split();
  graph.add(new FakeNode("PrimitiveInt", { outputs: [["INT"]] })).connect(0, high, 5);
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all.filter((name) => name !== "steps"));
  assert.deepEqual([valuesOf(high)[1], valuesOf(low)[1], valuesOf(low)[5]], [20, 20, 10]);
  const short = split({ at: 1 });
  assert.ok(!applyPrompt(canvas(short.graph), { ...message, params: { steps: 4 } }).params.set.includes("steps"));
  assert.deepEqual([valuesOf(short.high)[1], valuesOf(short.high)[6]], [20, 1]);
});

/** Base and refiner, or high and low noise, with an encoder for each side of each stage. */
function ownPrompts(options) {
  const { graph, positive, high, low } = split({ at: 16, ...options });
  const [refiner, without] = ["refiner", "refiner negative"].map((title) => graph.add(nodes.encode({ title, text: "old" })));
  refiner.connect(0, low, 1);
  without.connect(0, low, 2);
  positive.title = "base";
  return { graph, high, low, encoders: [positive, graph.nodes[2], refiner, without] };
}
const written = ["a cat", "blurry", "a cat", "blurry"];
const textsOf = (encoders) => encoders.map((node) => node.widgets[0].value);

test("stages with a prompt of their own: all of them get the same prompts and parameters", () => {
  const { graph, high, low, encoders } = ownPrompts();
  const view = canvas(graph);
  assert.deepEqual(applyPrompt(view, message), { status: "done", code: "prompt_applied", params: { title: "base + refiner", set: all } });
  assert.deepEqual(textsOf(encoders), written);
  assert.deepEqual([valuesOf(high), valuesOf(low)], [[5, 30, 6.5, "dpmpp_2m", "karras", 0, 24], [0, 30, 6.5, "dpmpp_2m", "karras", 24, 10000]]);
  assert.equal(view.undoSteps, 1);
  encoders[0].title = "refiner";
  assert.equal(applyPrompt(view, message).params.title, "refiner ×2");
  // A click into a text selects its node.
  for (const encoder of encoders) {
    const other = ownPrompts();
    applyPrompt(canvas(other.graph, [other.graph.getNodeById(encoder.id)]), message);
    assert.deepEqual(textsOf(other.encoders), written);
  }
});

test("a stage without a negative prompt does not keep the others from getting theirs", () => {
  const { graph, low, encoders } = ownPrompts();
  const zero = graph.add(new FakeNode("ConditioningZeroOut", { inputs: [["conditioning", "CONDITIONING"]], outputs: [["CONDITIONING"]] }));
  encoders[2].connect(0, zero, 0);
  zero.connect(0, low, 2);
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all);
  assert.deepEqual(textsOf(encoders), ["a cat", "blurry", "a cat", "old"]);
});

test("stages with one prompt but a negative prompt each: both negative ones are written", () => {
  const { graph, low, encoders } = ownPrompts();
  encoders[0].connect(0, low, 1);
  assert.deepEqual(applyPrompt(canvas(graph), message).params, { title: "base", set: all });
  assert.deepEqual(textsOf(encoders), ["a cat", "blurry", "old", "blurry"]);
});

test("a sampler that counts other steps, or begins at another one, is no further stage", () => {
  assert.equal(fill(ownPrompts({ steps: 30 }).graph)[0], "choose");
  const { graph, low } = ownPrompts();
  low.widgets[5].value = 12;
  assert.equal(fill(graph)[0], "choose");
});

test("stages are found when the step of the hand-over is linked, but only to the same number", () => {
  const { graph, high, low, encoders } = ownPrompts();
  const [step, other] = [0, 1].map(() => graph.add(new FakeNode("PrimitiveInt", { outputs: [["INT"]], widgets: [number("value", 16)] })));
  step.connect(0, high, 5);
  other.connect(0, low, 6);
  assert.deepEqual(fill(graph), ["choose", "refiner: old", "base: "]);
  step.connect(0, low, 6);
  assert.deepEqual(fill(graph), ["done", "base + refiner"]);
  assert.deepEqual(textsOf(encoders), written);
});

test("stages that share split sigmas", () => {
  const graph = new FakeGraph();
  const add = (type, options) => graph.add(new FakeNode(type, options));
  const scheduler = add("BasicScheduler", { outputs: [["SIGMAS"]], widgets: [combo("scheduler", "simple", ["simple", "karras"]), number("steps", 20)] });
  const split = add("SplitSigmas", { inputs: [["sigmas", "SIGMAS"]], outputs: [["high_sigmas", "SIGMAS"], ["low_sigmas", "SIGMAS"]], widgets: [number("step", 10)] });
  scheduler.connect(0, split, 0);
  const [high, low] = [0, 1].map((slot) => {
    const sampler = add("SamplerCustom", {
      inputs: [["model", "MODEL"], ["positive", "CONDITIONING"], ["negative", "CONDITIONING"], ["sigmas", "SIGMAS"], ["latent_image", "LATENT"]],
      outputs: [["output", "LATENT"], ["denoised_output", "LATENT"]], widgets: [number("noise_seed", 0), number("cfg", 8)],
    });
    const encoders = ["positive", "negative"].map((side, i) => {
      const encoder = graph.add(nodes.encode({ title: `${side} ${slot}` }));
      encoder.connect(0, sampler, i + 1);
      return encoder;
    });
    split.connect(slot, sampler, 3);
    return { sampler, encoders };
  });
  assert.deepEqual(fill(graph), ["choose", "positive 0: ", "positive 1: "]); // the second one starts from another picture
  high.sampler.connect(0, low.sampler, 4);
  split.connect(0, low.sampler, 3); // all the steps of the first one again
  assert.equal(fill(graph)[0], "choose");
  split.connect(1, low.sampler, 3);
  assert.deepEqual(applyPrompt(canvas(graph), message).params, { title: "positive 0 + positive 1", set: all.filter((name) => name !== "comfy_sampler") });
  assert.deepEqual(textsOf([...high.encoders, ...low.encoders]), written);
  assert.deepEqual([valuesOf(scheduler), valuesOf(split)], [["karras", 30], [15]]);
});

test("a stage that mixes several texts: the user chooses one box, and only that one is written", () => {
  const { graph, low, encoders } = ownPrompts();
  const region = graph.add(nodes.encode({ title: "region", text: "old" }));
  const combine = graph.add(new FakeNode("ConditioningCombine", {
    inputs: [["conditioning_1", "CONDITIONING"], ["conditioning_2", "CONDITIONING"]], outputs: [["CONDITIONING"]],
  }));
  encoders[2].connect(0, combine, 0);
  region.connect(0, combine, 1);
  combine.connect(0, low, 1);
  const answer = applyPrompt(canvas(graph), message);
  assert.deepEqual([answer.status, answer.candidates.map(({ title }) => title)], ["choose", ["refiner", "region", "base"]]);
  assert.deepEqual(applyPrompt(canvas(graph), { ...message, node_id: answer.candidates[2].node_id }).params, { title: "base", set: all });
  assert.deepEqual(textsOf([...encoders, region]), ["a cat", "blurry", "old", "old", "old"]);
});

test("two pictures one after the other: the user chooses the picture, and all its stages are written", () => {
  const { graph, low, encoders } = ownPrompts();
  const next = [nodes.part({ end: 16 }), nodes.part({ start: 16 })].map((node) => graph.add(node));
  low.connect(0, next[0], 3);
  next[0].connect(0, next[1], 3);
  const second = next.map((sampler, i) => {
    const encoder = graph.add(nodes.encode({ title: `second ${i}`, text: "old" }));
    encoder.connect(0, sampler, 1);
    return encoder;
  });
  const answer = applyPrompt(canvas(graph), message);
  assert.deepEqual([answer.status, answer.candidates.map(({ title }) => title)], ["choose", ["refiner", "second 0"]]);
  assert.equal(applyPrompt(canvas(graph), { ...message, node_id: answer.candidates[1].node_id }).params.title, "second 0 + second 1");
  assert.deepEqual(textsOf([...encoders, ...second]), ["", "", "old", "old", "a cat", "a cat"]);
});

test("one base with two refiners is not one picture", () => {
  const { graph, high, encoders } = ownPrompts();
  const third = graph.add(nodes.part({ start: 16 }));
  const other = graph.add(nodes.encode({ title: "other", text: "old" }));
  high.connect(0, third, 3);
  other.connect(0, third, 1);
  graph.nodes.unshift(...graph.nodes.splice(graph.nodes.indexOf(high), 1));
  const answer = applyPrompt(canvas(graph), message);
  assert.deepEqual([answer.status, answer.candidates.map(({ title }) => title)], ["choose", ["base", "refiner", "other"]]);
  assert.equal(applyPrompt(canvas(graph), { ...message, node_id: answer.candidates[0].node_id }).params.title, "base");
  assert.deepEqual(textsOf([...encoders, other]), ["a cat", "blurry", "old", "old", "old"]);
});

test("a second full pass with a prompt of its own is no further stage", () => {
  const { graph, sampler } = simple();
  const second = graph.add(nodes.sampler());
  graph.add(nodes.encode({ title: "details", text: "old" })).connect(0, second, 1);
  sampler.connect(0, second, 3);
  assert.deepEqual(fill(graph), ["choose", "CLIPTextEncode: ", "details: old"]);
});

test("one prompt for two pictures with a negative prompt each: the negative prompts stay", () => {
  const { graph, positive, negative } = simple();
  const second = graph.add(nodes.sampler());
  const other = graph.add(nodes.encode({ text: "old" }));
  positive.connect(0, second, 1);
  other.connect(0, second, 2);
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, ["prompt"]);
  assert.deepEqual([negative, other].map(valuesOf), [[""], ["old"]]);
});

// ---------------------------------------------------------------- the right box

/** What applyPrompt answers and what `node` holds afterwards. */
function fill(graph, selected) {
  const answer = applyPrompt(canvas(graph, selected), message);
  return answer.candidates ? [answer.status, ...answer.candidates.map(({ title, text }) => `${title}: ${text}`)] : [answer.status, answer.params?.title];
}

test("a selected negative box never gets the prompt", () => {
  const { graph, positive, negative } = simple();
  assert.deepEqual(fill(graph, [negative]), ["done", "CLIPTextEncode"]);
  assert.deepEqual([valuesOf(positive), valuesOf(negative)], [["a cat"], ["blurry"]]);
});

test("a negative box next to a linked prompt never gets the prompt", () => {
  const graph = new FakeGraph();
  const sampler = graph.add(nodes.sampler());
  const both = graph.add(new FakeNode("Prompts", {
    inputs: [["prompt", "STRING", "prompt"]], outputs: [["positive", "CONDITIONING"], ["negative", "CONDITIONING"]], widgets: [textBox("prompt"), textBox("negative_prompt")],
  }));
  both.connect(0, sampler, 1);
  both.connect(1, sampler, 2);
  graph.add(new FakeNode("LoadText", { outputs: [["STRING"]] })).connect(0, both, 0);
  assert.deepEqual(applyPrompt(canvas(graph), message), { status: "failed", code: "no_prompt_target" });
  const text = graph.add(nodes.text("PrimitiveStringMultiline", [textBox("value")]));
  text.connect(0, both, 0);
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all);
  assert.deepEqual([valuesOf(text), valuesOf(both)], [["a cat"], ["", "blurry"]]);
});

test("text nodes with a box for each side, or for one side only: every prompt gets into its own", () => {
  const styler = () => new FakeNode("SDXLPromptStyler", {
    outputs: [["text_positive", "STRING"], ["text_negative", "STRING"]], widgets: [textBox("text_positive", "old p"), textBox("text_negative", "old n")],
  });
  const both = simple();
  const one = both.graph.add(styler());
  one.connect(0, both.positive, 1);
  one.connect(1, both.negative, 1);
  assert.deepEqual(applyPrompt(canvas(both.graph), message).params.set, all);
  assert.deepEqual(valuesOf(one), ["a cat", "blurry"]);

  const own = simple(); // only the negative prompt comes from the styler
  const other = own.graph.add(styler());
  other.connect(1, own.negative, 1);
  assert.deepEqual(applyPrompt(canvas(own.graph), message).params.set, all);
  assert.deepEqual([valuesOf(own.positive), valuesOf(other)], [["a cat"], ["old p", "blurry"]]);

  const { graph, positive, negative } = simple();
  const texts = [["positive", positive], ["negative", negative]].map(([side, encoder]) => {
    const node = graph.add(new FakeNode(`easy ${side}`, { outputs: [[side, "STRING"]], widgets: [textBox(side)] }));
    node.connect(0, encoder, 1);
    return node;
  });
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all);
  assert.deepEqual(texts.map(valuesOf), [["a cat"], ["blurry"]]);
});

test("a prompt from a node that is not known: the negative box is not taken for it", () => {
  const { graph, positive, negative } = simple();
  graph.add(new FakeNode("ShowText", { outputs: [["STRING"]] })).connect(0, positive, 1);
  assert.deepEqual(applyPrompt(canvas(graph), message), { status: "failed", code: "no_prompt_target" });
  graph.add(nodes.encode({ title: "Negative Prompt" }));
  assert.deepEqual(applyPrompt(canvas(graph), message), { status: "failed", code: "no_prompt_target" });
  graph.add(nodes.encode({ title: "other", text: "a  dog" }));
  assert.deepEqual(fill(graph), ["choose", "other: a dog"]);
  assert.deepEqual(valuesOf(negative), [""]);
});

test("fields that tell a node how to work are no prompt", () => {
  const boxes = {
    StringReplace: [textBox("string", "a dog"), textBox("find", "dog"), textBox("replace", "cat")],
    RegexReplace: [textBox("string", "a dog"), textBox("regex_pattern", "\\s+"), textBox("replace", " ")],
  };
  for (const [type, widgets] of Object.entries(boxes)) {
    const { graph, positive } = simple();
    const text = graph.add(nodes.text(type, widgets));
    text.connect(0, positive, 1);
    graph.add(nodes.text("PrimitiveStringMultiline", [textBox("value", "a dog")], { title: "prompt" })).connect(0, text, 0);
    const answer = fill(graph);
    assert.deepEqual(answer, ["choose", `${type}: ${widgets[2].value.trim()}`, "prompt: a dog"], type);
  }
  const { graph, positive } = simple();
  const extract = graph.add(nodes.text("RegexExtract", [textBox("string"), textBox("regex_pattern", "x")]));
  extract.connect(0, positive, 1);
  const llm = graph.add(nodes.text("TextGenerate", [textBox("prompt"), textBox("system_prompt", "You are")]));
  llm.connect(0, extract, 0);
  assert.deepEqual(fill(graph), ["done", "TextGenerate"]);
  assert.deepEqual([valuesOf(llm), valuesOf(extract)], [["a cat", "You are"], ["", "x"]]);
});

test("a prompt put together from two boxes: the user chooses by the text", () => {
  const { graph, positive } = simple();
  const join = graph.add(nodes.text("StringConcatenate", [textBox("string_a", "a dog,"), textBox("string_b", "oil on canvas")]));
  join.connect(0, positive, 1);
  const answer = applyPrompt(canvas(graph), message);
  assert.deepEqual(answer.candidates.map(({ title, text }) => [title, text]),
    [["StringConcatenate #5 string_a", "a dog,"], ["StringConcatenate #5 string_b", "oil on canvas"]]);
  assert.equal(applyPrompt(canvas(graph, [join]), message).status, "choose");
  assert.deepEqual(applyPrompt(canvas(graph), { ...message, node_id: answer.candidates[0].node_id }).params.set, all);
  assert.deepEqual(valuesOf(join), ["a cat", "oil on canvas"]);
});

test("the trigger words of the own node in front of the prompt are no second box", () => {
  const { graph, positive } = simple();
  const join = graph.add(nodes.text("StringConcatenate", [textBox("string_a"), textBox("string_b")]));
  graph.add(nodes.plus()).connect(2, join, 0);
  join.connect(0, positive, 1);
  assert.deepEqual(fill(graph), ["done", "StringConcatenate"]);
  assert.deepEqual(valuesOf(join), ["", "a cat"]);
});

test("a number that is put into the prompt is no second text", () => {
  const { graph, positive } = simple();
  const inner = subgraph("prompt", [["prompt", "STRING"], ["width", "INT"], ["height", "INT"]], [["STRING"]]);
  const preview = () => inner.add(new FakeNode("PreviewAny", { inputs: [["source", "*"]], outputs: [["STRING"]] }));
  const replace = [0, 1].map(() => inner.add(nodes.text("StringReplace", [textBox("string"), textBox("find", "{size}"), textBox("replace")])));
  inner.link(-10, 0, replace[0].id, 0);
  replace[0].connect(0, replace[1], 0);
  replace.forEach((node, i) => {
    const text = preview();
    inner.link(-10, i + 1, text.id, 0);
    text.connect(0, node, 2);
  });
  inner.link(replace[1].id, 0, -20, 0);
  const box = graph.add(host(inner, {
    inputs: [["prompt", "STRING", "prompt"], ["width", "INT", "width"], ["height", "INT", "height"]],
    widgets: [textBox("prompt"), number("width", 1024), number("height", 768)],
  }));
  graph.add(new FakeNode("PrimitiveInt", { outputs: [["INT"]], widgets: [number("value", 768)] })).connect(0, box, 2);
  box.connect(0, positive, 1);
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all);
  assert.deepEqual(valuesOf(box), ["a cat", 1024, 768]);
});

test("a box that tells a language model what to do with a picture: the user is asked", () => {
  const { graph, positive } = simple();
  const llm = graph.add(nodes.text("VisionNode", [textBox("prompt", "Describe this")], { inputs: [["images", "IMAGE"]] }));
  llm.connect(0, positive, 1);
  assert.deepEqual(fill(graph), ["done", "VisionNode"]);
  llm.widgets[0].value = "Describe this";
  graph.add(new FakeNode("LoadImage", { outputs: [["IMAGE"]] })).connect(0, llm, 0);
  assert.deepEqual(fill(graph), ["choose", "VisionNode: Describe this"]);
});

test("follows reroutes, and bypassed text nodes to their first text", () => {
  const { graph, positive, negative, sampler } = simple();
  const reroute = () => graph.add(new FakeNode("Reroute", { inputs: [["", "*"]], outputs: [["", "*"]] }));
  const [one, two] = [reroute(), reroute()];
  positive.connect(0, one, 0);
  one.connect(0, two, 0);
  two.connect(0, sampler, 1);
  const preview = graph.add(new FakeNode("PreviewAny", { mode: 4, inputs: [["source", "*"]], outputs: [["STRING"]] }));
  const text = graph.add(nodes.text("PrimitiveStringMultiline", [textBox("value")]));
  text.connect(0, preview, 0);
  preview.connect(0, positive, 1);
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all);
  assert.deepEqual([valuesOf(text), valuesOf(positive), valuesOf(negative)], [["a cat"], [""], ["blurry"]]);
});

test("follows nodes that hand a link on without being connected", () => {
  const { graph, positive, negative, sampler } = simple();
  for (const [slot, encoder] of [[1, positive], [2, negative]]) {
    const set = graph.add(new FakeNode("SetNode", { inputs: [["CONDITIONING", "CONDITIONING"]], outputs: [["*"]] }));
    const get = graph.add(new FakeNode("GetNode", { outputs: [["CONDITIONING"]] }));
    Object.assign(get, { isVirtualNode: true, getInputLink: (i) => graph.getLink(set.inputs[i].link) });
    encoder.connect(0, set, 0);
    get.connect(0, sampler, slot);
  }
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all);
  assert.deepEqual([valuesOf(positive), valuesOf(negative)], [["a cat"], ["blurry"]]);
});

test("a negative prompt made from nothing, or used for the prompt too, is left alone", () => {
  const { graph, positive, negative, sampler } = simple();
  const zero = graph.add(new FakeNode("ConditioningZeroOut", { inputs: [["conditioning", "CONDITIONING"]], outputs: [["CONDITIONING"]] }));
  positive.connect(0, zero, 0);
  zero.connect(0, sampler, 2);
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all.filter((name) => name !== "negative_prompt"));
  positive.connect(0, sampler, 2);
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all.filter((name) => name !== "negative_prompt"));
  assert.deepEqual([valuesOf(positive), valuesOf(negative)], [["a cat"], [""]]);
});

test("a guider with three prompts: the middle one belongs to both sides", () => {
  const { graph, positive, negative, sampler } = simple();
  const guider = graph.add(new FakeNode("DualCFGGuider", {
    inputs: [["model", "MODEL"], ["cond1", "CONDITIONING"], ["cond2", "CONDITIONING"], ["negative", "CONDITIONING"]], outputs: [["GUIDER"]],
  }));
  positive.connect(0, guider, 1);
  negative.connect(0, guider, 2);
  negative.connect(0, guider, 3);
  sampler.inputs.push({ name: "guider", type: "GUIDER", link: null });
  guider.connect(0, sampler, sampler.inputs.length - 1);
  assert.deepEqual(fill(graph), ["done", "CLIPTextEncode"]);
  assert.deepEqual([valuesOf(positive), valuesOf(negative)], [["a cat"], ["blurry"]]);
});

test("two prompts: the user chooses, or the selection decides", () => {
  const { graph, positive } = simple();
  const other = graph.add(nodes.encode({ title: "other" }));
  const second = graph.add(nodes.sampler());
  other.connect(0, second, 1);
  const answer = applyPrompt(canvas(graph), message);
  assert.deepEqual([answer.status, answer.candidates.map(({ title }) => title)], ["choose", ["CLIPTextEncode", "other"]]);
  assert.equal(applyPrompt(canvas(graph), { ...message, node_id: answer.candidates[1].node_id }).params.title, "other");
  assert.deepEqual([valuesOf(positive), valuesOf(second)[1]], [[""], 30]);
  assert.equal(applyPrompt(canvas(graph, [positive]), message).params.title, "CLIPTextEncode");
  second.mode = 2;
  other.widgets[0].value = "";
  assert.equal(applyPrompt(canvas(graph), message).params.title, "CLIPTextEncode");
  assert.deepEqual(valuesOf(other), [""]);
});

test("custom sampler: guider, sampler, sigmas and noise nodes", () => {
  const graph = new FakeGraph();
  const add = (type, options) => graph.add(new FakeNode(type, options));
  const sampler = add("SamplerCustomAdvanced", {
    inputs: [["noise", "NOISE"], ["guider", "GUIDER"], ["sampler", "SAMPLER"], ["sigmas", "SIGMAS"], ["latent_image", "LATENT"]], outputs: [["output", "LATENT"]],
  });
  const noise = add("RandomNoise", { outputs: [["NOISE"]], widgets: [number("noise_seed", 1)] });
  const guider = add("CFGGuider", {
    inputs: [["model", "MODEL"], ["positive", "CONDITIONING"], ["negative", "CONDITIONING"]], outputs: [["GUIDER"]], widgets: [number("cfg", 1)],
  });
  const select = add("KSamplerSelect", { outputs: [["SAMPLER"]], widgets: [combo("sampler_name", "euler", ["euler", "dpmpp_2m"])] });
  const scheduler = add("BasicScheduler", { outputs: [["SIGMAS"]], widgets: [combo("scheduler", "simple", () => ["simple", "karras"]), number("steps", 20)] });
  const split = add("SplitSigmas", { inputs: [["sigmas", "SIGMAS"]], outputs: [["high_sigmas", "SIGMAS"], ["low_sigmas", "SIGMAS"]] });
  const flux = add("CLIPTextEncodeFlux", { outputs: [["CONDITIONING"]], widgets: [textBox("clip_l"), textBox("t5xxl")] });
  const negative = graph.add(nodes.encode());
  [noise, guider, select].forEach((node, slot) => node.connect(0, sampler, slot));
  scheduler.connect(0, split, 0);
  split.connect(0, sampler, 3);
  flux.connect(0, guider, 1);
  negative.connect(0, guider, 2);
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, all);
  assert.deepEqual([noise, guider, select, scheduler, flux, negative].map(valuesOf), [[5], [6.5], ["dpmpp_2m"], ["karras", 30], ["a cat", "a cat"], ["blurry"]]);
});

function promoted() {
  const inner = subgraph("generate", [["text", "STRING"], ["seed", "INT"], ["negative", "CONDITIONING"]], [["LATENT"]]);
  const encode = inner.add(nodes.encode());
  const sampler = inner.add(nodes.sampler());
  encode.connect(0, sampler, 1);
  inner.link(-10, 0, encode.id, 1);
  inner.link(-10, 1, sampler.id, 4);
  inner.link(-10, 2, sampler.id, 2);
  inner.link(sampler.id, 0, -20, 0);
  const make = (options) => host(inner, {
    inputs: [["text", "STRING", "text"], ["seed", "INT", "seed"], ["negative", "CONDITIONING"]],
    widgets: [textBox("text"), number("seed", 0)], ...options,
  });
  return { inner, sampler, encode, make };
}

test("promoted widgets are written on the subgraph node, the rest inside", () => {
  const { sampler, encode, make } = promoted();
  const graph = new FakeGraph();
  const box = graph.add(make({ title: "Generate" }));
  const negative = graph.add(nodes.encode());
  negative.connect(0, box, 2);
  const answer = applyPrompt(canvas(graph), message);
  assert.deepEqual(answer.params, { title: "Generate", set: all });
  assert.deepEqual([valuesOf(box), valuesOf(negative), valuesOf(encode)], [["a cat", 5], ["blurry"], [""]]);
  assert.deepEqual(valuesOf(sampler), [0, 30, 6.5, "dpmpp_2m", "karras"]);
});

test("the same subgraph used twice gives two choices; a muted one gives none", () => {
  const { make } = promoted();
  const graph = new FakeGraph();
  const [one, two] = [graph.add(make({ title: "one" })), graph.add(make({ title: "two" }))];
  assert.deepEqual(applyPrompt(canvas(graph), message).candidates.map(({ title }) => title), ["one", "two"]);
  one.mode = 2;
  assert.equal(applyPrompt(canvas(graph), message).params.title, "two");
  assert.deepEqual([valuesOf(one), valuesOf(two)], [["", 0], ["a cat", 5]]);
});

test("ids reach into subgraphs", () => {
  const { inner, encode, make } = promoted();
  const graph = new FakeGraph();
  const box = graph.add(make());
  const screen = screenScope(graph);
  const place = locate(screen, `root/${box.id}/${encode.id}`);
  assert.equal(place.node, encode);
  assert.equal(place.scope.graph, inner);
  assert.equal(placeId(place), `root/${box.id}/${encode.id}`);
  assert.equal(locate(screen, "root/99"), null);
});

test("without a sampler: the only text box, but no note, hidden, linked or LoRA text", () => {
  const graph = new FakeGraph();
  graph.add(nodes.plus());
  graph.add(new FakeNode("Note", { widgets: [textBox("text")] }));
  graph.add(new FakeNode("Director", { widgets: [{ ...textBox("prompt"), hidden: true }] }));
  const view = canvas(graph, graph.nodes);
  assert.deepEqual(applyPrompt(view, message), { status: "failed", code: "no_prompt_target" });
  assert.equal(view.undoSteps, 0);
  const own = graph.add(new FakeNode("Own", { widgets: [textBox("negative_prompt"), textBox("prompt")] }));
  assert.deepEqual(applyPrompt(canvas(graph), message).params.set, ["prompt", "negative_prompt"]);
  assert.deepEqual(valuesOf(own), ["blurry", "a cat"]);
});

// ---------------------------------------------------------------- a real workflow

function h3Workflow() {
  const data = JSON.parse(readFileSync(new URL("./h3_workflow.json", import.meta.url), "utf8"));
  const fill = (graph, { nodes: list, links }) => {
    for (const { type, inputs, outputs, ...options } of list) {
      const inside = data.subgraphs[type];
      const node = inside
        ? host(fill(subgraph(type, inside.inputs, inside.outputs), inside), { ...options, inputs: inputs.map(([name, slot, , widget]) => [name, slot, widget]) })
        : new FakeNode(type, { ...options, inputs: inputs.map(([name, slot, , widget]) => [name, slot, widget]), outputs });
      graph.add(node);
    }
    for (const [id, from, fromSlot, to, toSlot] of links) graph.link(from, fromSlot, to, toSlot, { id });
    graph.lastLink = 100000;
    return graph;
  };
  const graph = fill(new FakeGraph(), data.root);
  // MiniMaxH3Director hides its prompt text box and draws its own.
  graph.getNodeById(2693).widgets = [{ ...textBox("prompt"), hidden: true }];
  return graph;
}

test("H3 workflow: a MODEL line that runs through a subgraph and back", () => {
  const graph = h3Workflow();
  assert.equal(applyPrompt(canvas(graph), message).code, "no_prompt_target");
  assert.equal(findInsertionPoint(screenScope(graph)).id, 2678);
  assert.equal(send(canvas(graph)).code, "node_inserted");
  const [loader, box, node] = [graph.getNodeById(2678), graph.getNodeById(1512), graph.nodes.at(-1)];
  assert.deepEqual([source(graph, node, 0), source(graph, node, 1)], [[loader, 0], [loader, 1]]);
  assert.deepEqual([source(graph, box, 28), source(graph, box, 26)], [[node, 0], [node, 1]]);
});
