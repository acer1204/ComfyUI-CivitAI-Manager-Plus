// Changes to the workflow on screen: messages from the manager page and edits of the LoRA list.
// `canvas` is app.canvas. Every change is one undo step.

import {
  LORA_NODE, LORA_WIDGET, PARAM_KEYS, SUBGRAPH_OUTPUT, findInsertionPoint, findLoraNode, findPromptTarget, freePosition,
  hasEffect, isLinked, locate, modelOutput, paramWrites, placeId, promptId, screenScope,
} from "./graph.js";
import { format, merge, parse, stripLoras } from "./lora_syntax.js";

/** graph.beforeChange() alone does not record an undo step in ComfyUI; these two do. */
export function withUndo(canvas, change) {
  canvas.emitBeforeChange();
  try {
    return change();
  } finally {
    canvas.emitAfterChange();
    canvas.setDirty(true, true);
  }
}

export function loraWidget(node) {
  return node.widgets?.find((widget) => widget.name === LORA_WIDGET);
}

function setWidget(canvas, node, widget, value) {
  widget.value = value;
  // The value setter of DOM widgets calls the callback itself.
  if (!widget.element) widget.callback?.(value, canvas, node);
}

function title(node) {
  return String(node.title || node.type);
}

/** "Base + Refiner", or "CLIP Text Encode ×2" for nodes with the same title. */
function countTitles(titles) {
  const count = (name) => titles.filter((other) => other === name).length;
  return [...new Set(titles)].map((name) => (count(name) > 1 ? `${name} ×${count(name)}` : name)).join(" + ");
}

/** The answer that lets the user choose: options are {node, box, id}. The beginning of the text tells them apart. */
function choose(options) {
  let titles = options.map(({ node }) => title(node));
  for (const more of [({ node }) => ` #${node.id}`, ({ box }) => ` ${box.label ?? box.name}`]) {
    titles = titles.map((name, i) => (titles.indexOf(name) === titles.lastIndexOf(name) ? name : name + more(options[i])));
  }
  const candidates = options.map(({ box, id }, i) => ({
    node_id: id, title: titles[i], text: [...String(box.value).replace(/\s+/g, " ").trim()].slice(0, 80).join(""),
  }));
  return { status: "choose", code: "choose_node", candidates };
}

/**
 * Message lmp.loras: {mode: "append"|"replace", node_id?, entries: [{name, strength_model, strength_clip}]}.
 * Returns the answer for the manager page.
 */
export function applyLoras(canvas, message, createNode) {
  const screen = screenScope(canvas.graph);
  const selected = Object.values(canvas.selected_nodes ?? {});
  const chosen = message.node_id && locate(screen, message.node_id);
  const { place, choices } = chosen?.node.type === LORA_NODE ? { place: chosen } : findLoraNode(screen, selected);
  if (choices) return choose(choices.map((choice) => ({ node: choice.node, box: loraWidget(choice.node), id: placeId(choice) })));
  if (!place) return withUndo(canvas, () => insertLoraNode(canvas, screen, message.entries, createNode));

  const { node } = place;
  const widget = loraWidget(node);
  if (isLinked(node, widget)) return { status: "failed", code: "widget_linked", params: { title: title(node) } };
  const replace = message.mode === "replace";
  const entries = merge(replace ? [] : parse(widget.value), message.entries);
  withUndo(canvas, () => setWidget(canvas, node, widget, format(entries)));
  return {
    status: "done", code: replace ? "loras_replaced" : "loras_added",
    params: { title: title(node), count: message.entries.length, off: !hasEffect(place) },
  };
}

function insertLoraNode(canvas, screen, added, createNode) {
  const { graph } = screen;
  const source = findInsertionPoint(screen);
  const node = createNode(LORA_NODE);
  node.pos = source ? freePosition(graph, source, node.size) : viewCentre(canvas);
  graph.add(node);
  setWidget(canvas, node, loraWidget(node), format(merge([], added)));
  const params = { title: title(node), count: added.length };
  if (!source) return { status: "done", code: "node_unconnected", params };
  takeOver(graph, source, modelOutput(source), node, "MODEL");
  const clip = source.outputs.findIndex((output) => output.type === "CLIP" && output.links?.length);
  if (clip >= 0) takeOver(graph, source, clip, node, "CLIP");
  return { status: "done", code: "node_inserted", params: { ...params, after: title(source) } };
}

/** Put `node` between an output of `source` and everything that output is connected to. */
function takeOver(graph, source, slot, node, type) {
  const links = (source.outputs[slot].links ?? []).map((id) => graph.getLink(id)).filter(Boolean);
  source.connect(slot, node, node.inputs.findIndex((input) => input.type === type));
  const output = node.outputs.findIndex((candidate) => candidate.type === type);
  // parentId keeps the reroute points of the old link.
  for (const { target_id, target_slot, parentId } of links) {
    if (Number(target_id) === SUBGRAPH_OUTPUT) graph.outputs[target_slot].connect(node.outputs[output], node, parentId);
    else node.connect(output, graph.getNodeById(target_id), target_slot, parentId);
  }
}

function viewCentre(canvas) {
  const [x, y, width, height] = canvas.ds.visible_area;
  const pixels = Math.max(globalThis.devicePixelRatio ?? 1, 1);
  return [x + width / pixels / 2, y + height / pixels / 2];
}

/**
 * Message lmp.prompt: {prompt, negative_prompt, params, node_id?}. `params` uses the names of the image data:
 * seed, steps, cfg_scale, comfy_sampler, comfy_scheduler. What the image or the workflow lacks is skipped.
 */
export function applyPrompt(canvas, message) {
  const screen = screenScope(canvas.graph);
  const found = findPromptTarget(screen, Object.values(canvas.selected_nodes ?? {}), message.node_id);
  if (!found) return { status: "failed", code: "no_prompt_target" };
  if (found.choices) return choose(found.choices.map((choice) => ({ node: choice.node, box: choice.boxes[0], id: promptId(choice) })));

  const { targets, negatives, passes } = found;
  const set = [];
  withUndo(canvas, () => {
    const write = (name, text, places) => {
      const clean = stripLoras(text ?? "");
      if (!clean || !places.length) return;
      for (const { node, boxes } of places) for (const box of boxes) setWidget(canvas, node, box, clean);
      set.push(name);
    };
    write("prompt", message.prompt, targets);
    write("negative_prompt", message.negative_prompt, negatives);
    for (const key of PARAM_KEYS) {
      const value = message.params?.[key];
      const writes = value == null ? [] : paramWrites(passes, key, value);
      if (!writes.length || !writes.every((param) => isValid(param.widget, param.value, param.node))) continue;
      for (const param of writes) setWidget(canvas, param.node, param.widget, param.value);
      set.push(key);
    }
  });
  return { status: "done", code: "prompt_applied", params: { title: countTitles(targets.map(({ node }) => title(node))), set } };
}

function isValid(widget, value, node) {
  const { min = -Infinity, max = Infinity } = widget.options ?? {};
  if (typeof value === "number") return value >= min && value <= max;
  const { values } = widget.options ?? {};
  const list = typeof values === "function" ? values(widget, node) : values;
  return Array.isArray(list) && list.includes(value);
}
