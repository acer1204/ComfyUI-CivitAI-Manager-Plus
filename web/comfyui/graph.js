// Reading a workflow graph: links, subgraphs, the place for a LoRA node, the fields that hold the prompt.
// Works on LiteGraph objects and on plain objects of the same shape. Nothing here changes the graph.

export const LORA_NODE = "LMP_LoraLoader";
export const LORA_WIDGET = "loras";

const MUTED = 2;
const BYPASSED = 4;
const SUBGRAPH_INPUT = -10; // node id of the input side inside a subgraph
export const SUBGRAPH_OUTPUT = -20;

/*
 * A scope is one graph seen from the graph on screen: `host` is the subgraph node that was entered.
 * A place is {scope, node}. The inside of a subgraph used twice gives two scopes with the same nodes.
 */
export function screenScope(graph) {
  return { graph, host: null, parent: null, path: String(graph.id ?? "") };
}

function enter(scope, host) {
  return { graph: host.subgraph, host, parent: scope, path: placeId({ scope, node: host }) };
}

/** Text that names a node for the manager page. Only locate() reads it. */
export function placeId({ scope, node }) {
  return `${scope.path}/${node.id}`;
}

/** The place with this id in the graph on screen or in its subgraphs, or null. */
export function locate(screen, id) {
  for (const place of places(screen, () => true)) {
    if (placeId(place) === id) return place;
  }
  return null;
}

function* places(scope, wanted = isActive) {
  for (const node of scope.graph.nodes) {
    if (!wanted(node)) continue;
    yield { scope, node };
    if (node.subgraph) yield* places(enter(scope, node), wanted);
  }
}

export function isActive(node) {
  return node.mode !== MUTED && node.mode !== BYPASSED;
}

function hasType(slot, type) {
  return String(slot.type).split(",").includes(type);
}

/**
 * Where the value of an input comes from: {scope, node, slot} for the output of a node,
 * {scope, node, input} for an open input of a subgraph node, or null.
 */
function origin(scope, input) {
  const link = scope.graph.getLink(input.link);
  if (!link) return null;
  if (Number(link.origin_id) === SUBGRAPH_INPUT) {
    // The user looks at the inside of a subgraph: which node uses it is not known.
    if (!scope.host) return null;
    const outer = scope.host.inputs[link.origin_slot];
    return outer.link == null ? { scope: scope.parent, node: scope.host, input: outer } : origin(scope.parent, outer);
  }
  const node = scope.graph.getNodeById(link.origin_id);
  if (!node) return null;
  if (node.type === "Reroute") return origin(scope, node.inputs[0]);
  // Other nodes that exist only on screen say themselves what they hand on: GetNode of KJNodes, for example.
  const passed = node.isVirtualNode && !node.subgraph && node.getInputLink?.(link.origin_slot);
  if (passed) return origin(scope, { link: passed.id });
  if (node.subgraph && isActive(node)) {
    return origin(enter(scope, node), { link: node.subgraph.outputs[link.origin_slot]?.linkIds[0] });
  }
  return { scope, node, slot: link.origin_slot };
}

/** Every place that feeds `place`, nearest first. With a type, only links of this type are followed. */
function* upstream(place, type) {
  const queue = [place];
  const seen = new Set([placeId(place)]);
  for (const { scope, node } of queue) {
    for (const input of node.inputs ?? []) {
      if (type && !hasType(input, type) && !hasType(input, "*")) continue;
      const from = origin(scope, input);
      if (!from || from.input || seen.has(placeId(from))) continue;
      seen.add(placeId(from));
      queue.push(from);
      yield from;
    }
  }
}

function feeds(source, place, type) {
  const id = placeId(source);
  for (const found of upstream(place, type)) {
    // A subgraph node is passed through: only the nodes inside it are found.
    if (placeId(found) === id || placeId(found).startsWith(`${id}/`)) return true;
  }
  return false;
}

// ---------------------------------------------------------------- place for a LoRA node

/**
 * The LoRA list to write to: {place}, or {choices: place[]} when only the user can tell, or {} without any.
 * A list inside a subgraph counts when there is none in use on screen: it works on the same MODEL.
 */
export function findLoraNode(screen, selected) {
  const here = screen.graph.nodes.filter((node) => node.type === LORA_NODE).map((node) => ({ scope: screen, node }));
  const inside = [...places(screen)].filter(({ scope, node }) => scope !== screen && node.type === LORA_NODE);
  const choices = [
    here.filter(({ node }) => selected.includes(node)),
    here.filter(hasEffect),
    inside.filter(({ node }, i) => inside.findIndex((other) => other.node === node) === i), // a subgraph used twice
    here.filter(({ node }) => isActive(node)),
    here,
  ].find((group) => group.length) ?? [];
  return choices.length > 1 ? { choices } : { place: choices[0] };
}

/** False for a LoRA list that is switched off or connected to nothing. */
export function hasEffect({ scope, node }) {
  return isActive(node) && (isUsed(scope.graph, node, "MODEL") || isUsed(scope.graph, node, "CLIP"));
}

const isLoader = (node) => /lora/i.test(`${node.type} ${node.title}`) && (node.inputs ?? []).some((input) => hasType(input, "MODEL"));

/** False when the outputs of this type end nowhere, or only in LoRA loaders for which that is true. */
function isUsed(graph, node, type) {
  const links = (node.outputs ?? []).filter((output) => output.type === type).flatMap((output) => output.links ?? []);
  return links.some((id) => {
    const target = graph.getNodeById(graph.getLink(id)?.target_id);
    return !target || !isLoader(target) || isUsed(graph, target, type);
  });
}

/**
 * The node behind which a new LoRA node belongs: the last LoRA loader of the only chain,
 * else the only model loader. null when the place is not clear.
 */
export function findInsertionPoint(screen) {
  const nodes = screen.graph.nodes.filter((node) => isActive(node) && (!node.isVirtualNode || node.subgraph)
    && node.type !== "Reroute" && modelOutput(node) >= 0);
  const takesModel = (node) => (node.inputs ?? []).some((input) => hasType(input, "MODEL"));
  const loaders = nodes.filter((node) => isLoader(node) && isUsed(screen.graph, node, "MODEL"));
  const place = (node) => ({ scope: screen, node });
  const last = loaders.filter((node) => !loaders.some((other) => other !== node && feeds(place(node), place(other), "MODEL")));
  const candidates = loaders.length ? last : nodes.filter((node) => !takesModel(node));
  return candidates.length === 1 ? candidates[0] : null;
}

/** Slot of the MODEL output in use, or -1 when there is none or several are linked. */
export function modelOutput(node) {
  const slots = [...(node.outputs ?? []).keys()].filter((slot) => node.outputs[slot].type === "MODEL");
  const linked = slots.filter((slot) => node.outputs[slot].links?.length);
  if (slots.length > 1 && linked.length !== 1) return -1;
  return linked[0] ?? slots[0] ?? -1;
}

/** A free position to the right of `node`, moved down past the nodes that are in the way. */
export function freePosition(graph, node, size) {
  const x = node.pos[0] + node.size[0] + 40;
  let y = node.pos[1];
  const others = graph.nodes.filter((other) => other.pos[0] < x + size[0] && other.pos[0] + other.size[0] > x)
    .sort((a, b) => a.pos[1] - b.pos[1]);
  const title = 30; // the title bar is drawn above pos
  for (const other of others) {
    if (other.pos[1] - title < y + size[1] && other.pos[1] + other.size[1] > y - title) {
      y = other.pos[1] + other.size[1] + title + 20;
    }
  }
  return [x, y];
}

// ---------------------------------------------------------------- widgets

export function isLinked(node, widget) {
  return node.inputs?.find((input) => input.widget?.name === widget.name)?.link != null;
}

function isHidden(widget) {
  return !!(widget.hidden || widget.options?.hidden);
}

/** Text boxes of a node that may be written. */
function textBoxes(node) {
  if (node.type === LORA_NODE || node.type === "Note") return [];
  return (node.widgets ?? []).filter((widget) => widget.type === "customtext" && !isHidden(widget)
    && !isLinked(node, widget) && !widget.element?.readOnly && !widget.options?.read_only);
}

/** The widget behind an open input of a subgraph node. */
function hostWidget({ node, input }) {
  return node.widgets?.find((widget) => widget.name === (input.widget?.name ?? input.name));
}

// ---------------------------------------------------------------- prompt

const PARAMS = {
  seed: { names: ["seed", "noise_seed"], type: "NOISE" },
  steps: { names: ["steps"], type: "SIGMAS" },
  cfg_scale: { names: ["cfg"], type: "GUIDER" },
  comfy_sampler: { names: ["sampler_name"], type: "SAMPLER" },
  comfy_scheduler: { names: ["scheduler"], type: "SIGMAS" },
};

const NEGATIVE = /negative|負面|负面|反向/i;
const MAIN = /(^|\.)(prompt|text|tags)$|positive|negative/i;
// Boxes that tell a node how to work. A prompt has no place there.
const HELPER = /find|regex|pattern|expression|prefix|suffix|system|json|shader/i;

/**
 * Where a prompt goes: {targets: found[], negatives: found[], passes: place[]} with found = {scope, node, boxes},
 * {choices: found[]} when only the user can tell, or null when there is no field for it.
 */
export function findPromptTarget(screen, selected, chosenId) {
  const samplers = [...places(screen)].filter(({ node }) => isSampler(node)).map((place) => {
    const negative = tracePrompt(place, "negative");
    const both = tracePrompt(place, "positive");
    const own = without(both, negative);
    const positive = visible(own.length ? own : both);
    return { place, positive, negative: visible(without(negative, positive)) };
  });
  const traced = unique(samplers.flatMap(({ positive }) => positive).sort((a, b) => b.certain - a.certain));
  const loose = without(looseTexts(screen), traced);

  const chosen = [...traced, ...loose].find((found) => promptId(found) === chosenId);
  if (chosen) return plan(chosen, samplers);

  const isSelected = ({ node }) => selected.includes(node);
  const picked = traced.filter((found) => found.certain && isSelected(found));
  const others = loose.filter(isSelected);
  const isFound = traced.some(({ scope, certain }) => certain || scope === screen);
  const targets = picked.length ? picked : [...traced, ...(isFound || others.length ? others : loose)];
  if (!targets.length) return null;
  // The only box on screen may belong to anything when there is a sampler and it does not lead there.
  const isKnown = isFound || others.length || !samplers.length;
  const plans = targets.map((found) => ({ found, ...plan(found, samplers) }));
  // Boxes that are written together are one choice.
  const options = plans.filter(({ found }, i) => !plans.slice(0, i).some((earlier) => has(earlier.targets, found)));
  return options.length === 1 && options[0].found.certain && isKnown ? options[0] : { choices: options.map(({ found }) => found) };
}

/** Like placeId(), for one box of the node. */
export function promptId(found) {
  return `${placeId(found)}:${found.boxes[0].name}`;
}

const has = (list, found) => list.some((other) => other.boxes[0] === found.boxes[0]);
const without = (list, others) => list.filter((found) => !has(others, found));
const unique = (list) => list.filter((found, i) => !has(list.slice(0, i), found));

/** What the maker of a subgraph shows on its node is there to be changed, unlike the texts that stay inside. */
function visible(list) {
  const onScreen = list.filter(({ scope }) => !scope.parent);
  return onScreen.length ? onScreen : list;
}

/** The prompt boxes on screen, whatever they are for, except those known to be negative. */
function looseTexts(screen) {
  const negatives = [...places(screen, () => true)].flatMap((place) => (isSampler(place.node) ? tracePrompt(place, "negative")
    : searchBoxes("negative", ({ read }) => read(place, texts(place.node).filter(({ name }) => NEGATIVE.test(name))))));
  const found = screen.graph.nodes.filter((node) => isActive(node) && !NEGATIVE.test(node.title)).flatMap((node) => {
    const wanted = promptTexts(node, "positive");
    return wanted.filter(({ boxes }) => boxes).map(({ boxes }) => ({ scope: screen, node, boxes, certain: wanted.length === 1 }));
  });
  return without(found, negatives);
}

/** What is written for `target`: the stages of one picture get the same prompt when each has one box that is certain. */
function plan(target, samplers) {
  const usersOf = (targets) => samplers.filter(({ positive }) => positive.some((found) => has(targets, found)));
  const firstOf = (list) => list.filter(({ place }) => !list.some((other) => other.place !== place && feeds(other.place, place)));
  const isClear = (list) => list.length === 1 && list[0].certain;

  const start = firstOf(usersOf([target]));
  const stages = start.length === 1 ? stagesOf(start[0], samplers) : [];
  const isWhole = stages.length > 1 && stages.every(({ positive }) => isClear(positive));
  const targets = isWhole ? unique(stages.flatMap(({ positive }) => positive)) : [target];

  const users = usersOf(targets);
  const others = users.map(({ negative }) => negative).filter((list) => list.length);
  const negatives = users.length ? unique((isWhole ? stages.map(({ negative }) => negative) : others.slice(0, 1)).flat()) : negativeBox(target);
  const first = firstOf(users);
  return {
    targets, negatives: others.every((list) => isClear(list) && has(negatives, list[0])) ? negatives : [],
    passes: first.length === 1 ? passesOf(first[0].place, users.map(({ place }) => place), samplers.map(({ place }) => place)) : [],
  };
}

function negativeBox({ scope, node }) {
  const [found] = texts(node).filter(({ name, boxes }) => boxes && NEGATIVE.test(name));
  return found ? [{ scope, node, boxes: found.boxes }] : [];
}

/** The samplers that share the steps of one schedule with `sampler`, in the order they run (base and refiner, high and low noise). */
function stagesOf(sampler, samplers) {
  const stages = [sampler];
  const grow = (add, isNeighbour) => {
    for (;;) {
      const found = samplers.filter((other) => !stages.includes(other) && isNeighbour(other.place));
      if (found.length !== 1) return; // the end, or two pictures that begin with the same steps
      add(found[0]);
    }
  };
  grow((stage) => stages.unshift(stage), (place) => goesOn(stages[0].place, place));
  grow((stage) => stages.push(stage), (place) => goesOn(place, stages.at(-1).place));
  return stages;
}

/** True when `place` goes on with the schedule of `other` at the step where that one stops. */
function goesOn(place, other) {
  const [end, start] = [stepOf(other, "end_at_step"), stepOf(place, "start_at_step")];
  const [high, low] = [other, place].map(({ scope, node }) => origin(scope, node.inputs.find((input) => hasType(input, "SIGMAS")) ?? {}));
  const isSplit = high && low && high.slot === 0 && low.slot === 1 && placeId(high) === placeId(low); // SplitSigmas
  const isHandOver = end != null && end === start && stepOf(other, "steps") === stepOf(place, "steps");
  return (isSplit || isHandOver) && feeds(other, place, "LATENT");
}

/** A number that can be compared: the value of the widget, or the output it is linked to. */
function stepOf(place, name) {
  const found = paramWidget(place, [name]);
  if (found !== null) return found?.widget.value;
  const from = origin(place.scope, place.node.inputs.find((input) => input.widget?.name === name) ?? {});
  return from && !from.input ? `${placeId(from)}:${from.slot}` : null;
}

/**
 * The samplers that make one picture together, in the order they run: those that share the steps of one schedule
 * (base and refiner, high and low noise), and later passes on the same latent with the same prompt (hires fix).
 */
function passesOf(sampler, own, samplers) {
  const follows = (place, other) => feeds(other, place, "LATENT");
  const passes = samplers.filter((place) => place === sampler || (own.includes(place) && follows(place, sampler))
    || (isPart(place) && isPart(sampler) && (follows(place, sampler) || follows(sampler, place))));
  const first = passes.find((place) => !passes.some((other) => follows(place, other)));
  return [first, ...passes.filter((place) => place !== first)];
}

/** True for a sampler that runs only some of the steps of its schedule. */
function isPart(place) {
  const [start, end, steps] = ["start_at_step", "end_at_step", "steps"].map((name) => paramWidget(place, [name]));
  if (start === undefined) return false;
  return !start || !end || !steps || start.widget.value > 0 || end.widget.value < steps.widget.value;
}

function isSampler(node) {
  const takes = (type) => (node.inputs ?? []).some((input) => hasType(input, type));
  return (node.outputs ?? []).some((output) => hasType(output, "LATENT"))
    && (takes("GUIDER") || (takes("MODEL") && takes("CONDITIONING")));
}

function conditioningInputs(node, role) {
  const inputs = (node.inputs ?? []).filter((input) => hasType(input, "CONDITIONING"));
  const named = inputs.filter((input) => input.name === role);
  if (named.length) return named;
  return role === "positive" ? inputs.filter((input) => input.name !== "negative") : [];
}

const isText = (input) => hasType(input, "STRING") || hasType(input, "*");
const isNumber = (slot) => ["INT", "FLOAT", "BOOLEAN"].includes(slot.type);

/** The texts a node works with: {name, boxes} for a box that may be written, {name, input} for a linked text. */
function texts(node) {
  const linked = (node.inputs ?? []).filter((input) => input.link != null && isText(input));
  return [
    ...textBoxes(node).map((box) => ({ name: box.name, boxes: [box] })),
    ...linked.map((input) => ({ name: input.widget?.name ?? input.name, input })),
  ];
}

/** The texts of a node that can be the prompt of this side. Several when the names do not tell which one it is. */
function promptTexts(node, role) {
  const all = texts(node);
  const boxes = all.flatMap((text) => text.boxes ?? []);
  // One box per text model, all for the same prompt.
  if (node.type.startsWith("CLIPTextEncode") && boxes.length > 1 && boxes.length === all.length) return [{ ...all[0], boxes }];
  const named = all.filter(({ name }) => (role === "negative" ? NEGATIVE.test(name) : /positive/i.test(name)));
  if (named.length) return named;
  const others = all.filter(({ name }) => !NEGATIVE.test(name) && !HELPER.test(name));
  // The names on a subgraph node say nothing: they are numbered.
  const main = node.subgraph ? [] : others.filter(({ name }) => MAIN.test(name));
  return main.length ? main : others;
}

function tracePrompt(sampler, role) {
  const guider = sampler.node.inputs.find((input) => hasType(input, "GUIDER"));
  const start = guider ? origin(sampler.scope, guider) : sampler;
  return start && !start.input ? searchBoxes(role, ({ follow }) => follow(start.scope, conditioningInputs(start.node, role))) : [];
}

/**
 * The boxes a prompt is written in: {scope, node, boxes, certain}[]. `begin` starts the search with
 * follow(scope, conditioning inputs) or read(place, texts of its node).
 * Not certain: the prompt is put together from several boxes, or a part of it has no box that may be written.
 */
function searchBoxes(role, begin) {
  const found = new Map(); // first box -> place
  const seen = new Map(); // id of a place -> the boxes behind it
  let certain = true;

  const add = ({ scope, node }, boxes) => {
    if (!found.has(boxes[0])) found.set(boxes[0], { scope, node, boxes });
    return [found.get(boxes[0])];
  };
  const boxesOf = (place, parts) => parts.flatMap(({ boxes, input }) => (boxes ? add(place, boxes) : behind(place, input)));

  function read(place, parts) {
    if (visible([...new Set(boxesOf(place, parts))]).length > 1) certain = false;
  }

  /** The boxes a linked text comes from, through all the text nodes on the way. */
  function behind({ scope }, input) {
    const from = origin(scope, input);
    if (from && isNumber(from.input ?? from.node.outputs[from.slot])) return []; // like the trigger words, no part of the prompt
    if (from?.input) {
      const box = hostWidget(from);
      if (textBoxes(from.node).includes(box)) return add(from, [box]);
    } else if (from?.node.type === LORA_NODE) {
      return []; // trigger words are no part of the prompt
    } else if (from && from.node.mode !== MUTED) {
      const id = placeId(from);
      // One node can hold the texts of both sides. The name of the output tells which one is linked here.
      const side = /positive/i.test(from.node.outputs[from.slot].name) ? "positive" : role;
      // A bypassed node hands its first text on.
      const parts = isActive(from.node) ? promptTexts(from.node, side) : texts(from.node).filter((text) => text.input).slice(0, 1);
      // With a picture or a model linked the node writes a text of its own: its box holds an instruction.
      if (parts.some(({ boxes }) => boxes) && from.node.inputs?.some((other) => other.link != null && !isText(other))) certain = false;
      if (!seen.has(id)) {
        seen.set(id, []);
        seen.set(id, boxesOf(from, parts));
      }
      if (parts.length) return seen.get(id);
    }
    certain = false;
    return [];
  }

  function follow(scope, inputs) {
    for (const input of inputs) {
      if (input.link == null) continue;
      const from = origin(scope, input);
      if (!from) certain = false;
      else if (!from.input && !seen.has(placeId(from))) {
        seen.set(placeId(from), []);
        conditioning(from);
      }
    }
  }

  function conditioning({ scope, node, slot }) {
    const inputs = (node.inputs ?? []).filter((input) => hasType(input, "CONDITIONING"));
    if (isActive(node)) {
      if (node.type === "ConditioningZeroOut") return; // nothing of the text is left
      const parts = promptTexts(node, role).filter(({ name }) => !inputs.length || MAIN.test(name));
      if (!parts.length && !inputs.length) certain = false;
      read({ scope, node }, parts);
    }
    // ControlNet and similar nodes pass both prompts on: stay on the side this output belongs to.
    const side = inputs.filter((input) => input.name === node.outputs[slot].name);
    const other = role === "positive" ? "negative" : "positive";
    follow(scope, side.length ? side : inputs.filter(({ name }) => name !== other));
  }

  begin({ read, follow });
  return [...found.values()].map((place) => ({ ...place, certain }));
}

/** The widgets that take a parameter in all passes of a picture: {node, widget, value}[], empty when that is not clear. */
export function paramWrites(passes, key, value) {
  const params = (key === "seed" ? passes.slice(0, 1) : passes).map((place) => findParam(place, key));
  const [first] = params;
  if (!first) return [];
  const now = first.widget.value;
  // A later pass that is set in its own way stays as it is, but passes that share one schedule must agree.
  const same = passes.filter((place, i) => params[i]?.widget.value === now);
  if (isPart(passes[0]) && params.some((param, i) => isPart(passes[i]) && !same.includes(passes[i]))) return [];
  const writes = params.filter((param) => param?.widget.value === now).map((param) => ({ ...param, value }));
  if (key !== "steps") return writes;

  // The steps where one pass hands over to the next move along.
  const points = same.flatMap((place) => [place, ...upstream(place, "SIGMAS")])
    .flatMap((place) => ["start_at_step", "end_at_step", "step"].map((name) => paramWidget(place, [name])))
    .filter((point) => point !== undefined);
  if (points.includes(null)) return [];
  const move = (step) => (step >= now ? Math.max(step, value) : Math.round((step * value) / now));
  const before = new Set([0, now, ...points.map(({ widget }) => widget.value)]);
  if (new Set([...before].map(move)).size < before.size) return []; // a pass would be left without steps
  return [...writes, ...points.map((point) => ({ ...point, value: move(point.widget.value) }))];
}

/** The widget for one generation parameter of a sampler: {node, widget}, or null when there is none to write. */
function findParam(sampler, key) {
  const { names, type } = PARAMS[key];
  const direct = paramWidget(sampler, names);
  if (direct !== undefined) return direct;
  const input = sampler.node.inputs.find((candidate) => hasType(candidate, type));
  const start = input && origin(sampler.scope, input);
  if (!start || start.input) return null;
  for (const place of [start, ...upstream(start, type)]) {
    const found = isActive(place.node) ? paramWidget(place, names) : undefined;
    if (found !== undefined) return found;
  }
  return null;
}

/** undefined: the node has no such widget. null: it has one that gets its value from somewhere else. */
function paramWidget({ scope, node }, names) {
  const widget = node.widgets?.find((candidate) => names.includes(candidate.name));
  if (!widget) return undefined;
  if (!isLinked(node, widget)) return isHidden(widget) ? null : { node, widget };
  const from = origin(scope, node.inputs.find((input) => input.widget?.name === widget.name));
  const outer = from?.input && hostWidget(from);
  return outer && !isHidden(outer) ? { node: from.node, widget: outer } : null;
}

export const PARAM_KEYS = Object.keys(PARAMS);
