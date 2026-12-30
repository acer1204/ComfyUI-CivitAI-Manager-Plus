// The part of LiteGraph that web/comfyui uses, as plain objects.

export class FakeNode {
  constructor(type, { id, mode = 0, title = type, pos = [0, 0], size = [200, 100], inputs = [], outputs = [], widgets = [] } = {}) {
    Object.assign(this, { id, type, mode, title, pos, size, widgets });
    this.inputs = inputs.map(([name, slotType, widget]) => ({ name, type: slotType, link: null, ...(widget && { widget: { name: widget } }) }));
    this.outputs = outputs.map(([name, slotType = name]) => ({ name, type: slotType, links: [] }));
  }

  connect(slot, target, targetSlot, parentId) {
    this.graph.link(this.id, slot, target.id, targetSlot, { parentId });
  }
}

export class FakeGraph {
  constructor(id = "root") {
    Object.assign(this, { id, nodes: [], links: new Map(), inputs: [], outputs: [], lastLink: 0, lastNode: 0 });
  }

  add(node) {
    node.id ??= String(++this.lastNode);
    node.graph = this;
    this.nodes.push(node);
    return node;
  }

  getNodeById(id) {
    return this.nodes.find((node) => String(node.id) === String(id)) ?? null;
  }

  getLink(id) {
    return this.links.get(id);
  }

  /** Ends inside a subgraph: -10 is its input side, -20 its output side. Replaces an existing link of the target. */
  link(originId, originSlot, targetId, targetSlot, { id = ++this.lastLink, parentId } = {}) {
    const target = targetId === -20 ? this.outputs[targetSlot] : this.getNodeById(targetId).inputs[targetSlot];
    const old = targetId === -20 ? target.linkIds[0] : target.link;
    if (old != null) {
      const { origin_id, origin_slot } = this.links.get(old);
      if (origin_id !== -10) {
        const output = this.getNodeById(origin_id).outputs[origin_slot];
        output.links = output.links.filter((link) => link !== old);
      }
      this.links.delete(old);
    }
    this.links.set(id, { id, origin_id: originId, origin_slot: originSlot, target_id: targetId, target_slot: targetSlot, parentId });
    if (targetId === -20) target.linkIds = [id];
    else target.link = id;
    if (originId === -10) this.inputs[originSlot].linkIds.push(id);
    else this.getNodeById(originId).outputs[originSlot].links.push(id);
  }
}

/** A subgraph with inputs and outputs given as [name, type]. host() makes a node that uses it. */
export function subgraph(id, inputs, outputs) {
  const graph = new FakeGraph(id);
  graph.inputs = inputs.map(([name, type]) => ({ name, type, linkIds: [] }));
  graph.outputs = outputs.map(([name, type = name]) => ({
    name, type, linkIds: [],
    connect(output, node) {
      graph.link(node.id, node.outputs.indexOf(output), -20, graph.outputs.indexOf(this));
    },
  }));
  return graph;
}

/** `inputs` may add the name of a promoted widget: [name, type, widget]. */
export function host(graph, { inputs = graph.inputs.map(({ name, type }) => [name, type]), ...options } = {}) {
  const node = new FakeNode(graph.id, { ...options, inputs, outputs: graph.outputs.map(({ name, type }) => [name, type]) });
  return Object.assign(node, { subgraph: graph, isVirtualNode: true });
}

export const textBox = (name, value = "", options = {}) => ({ name, type: "customtext", value, options, element: {} });
export const number = (name, value, options = {}) => ({ name, type: "number", value, options });
export const combo = (name, value, values) => ({ name, type: "combo", value, options: { values } });

export const nodes = {
  checkpoint: (options) => new FakeNode("CheckpointLoaderSimple", { outputs: [["MODEL"], ["CLIP"], ["VAE"]], ...options }),
  unet: (options) => new FakeNode("UNETLoader", { outputs: [["MODEL"]], ...options }),
  lora: (options) => new FakeNode("LoraLoader", {
    inputs: [["model", "MODEL"], ["clip", "CLIP"]], outputs: [["MODEL"], ["CLIP"]], ...options,
  }),
  plus: ({ text = "", ...options } = {}) => new FakeNode("LMP_LoraLoader", {
    title: "LoRA Loader Plus", size: [400, 200],
    inputs: [["model", "MODEL"], ["clip", "CLIP"], ["loras", "STRING", "loras"]],
    outputs: [["MODEL"], ["CLIP"], ["trigger_words", "STRING"], ["loaded_loras", "STRING"]],
    widgets: [textBox("loras", text, { hidden: true })], ...options,
  }),
  encode: ({ text = "", ...options } = {}) => new FakeNode("CLIPTextEncode", {
    inputs: [["clip", "CLIP"], ["text", "STRING", "text"]], outputs: [["CONDITIONING"]], widgets: [textBox("text", text)], ...options,
  }),
  sampler: (options) => new FakeNode("KSampler", {
    inputs: [["model", "MODEL"], ["positive", "CONDITIONING"], ["negative", "CONDITIONING"], ["latent_image", "LATENT"],
      ["seed", "INT", "seed"], ["steps", "INT", "steps"], ["cfg", "FLOAT", "cfg"]],
    outputs: [["LATENT"]],
    widgets: [number("seed", 0, { min: 0, max: 2 ** 53 }), number("steps", 20, { min: 1, max: 10000 }), number("cfg", 8, { min: 0, max: 100 }),
      combo("sampler_name", "euler", ["euler", "dpmpp_2m"]), combo("scheduler", "simple", ["simple", "karras"])],
    ...options,
  }),
  /** A sampler that can run a part of the steps: base and refiner, high and low noise. */
  part: ({ start = 0, end = 10000, steps = 20, cfg = 8, ...options } = {}) => new FakeNode("KSamplerAdvanced", {
    inputs: [["model", "MODEL"], ["positive", "CONDITIONING"], ["negative", "CONDITIONING"], ["latent_image", "LATENT"],
      ["steps", "INT", "steps"], ["end_at_step", "INT", "end_at_step"], ["start_at_step", "INT", "start_at_step"]],
    outputs: [["LATENT"]],
    widgets: [number("noise_seed", 0), number("steps", steps), number("cfg", cfg), combo("sampler_name", "euler", ["euler", "dpmpp_2m"]),
      combo("scheduler", "simple", ["simple", "karras"]), number("start_at_step", start), number("end_at_step", end)],
    ...options,
  }),
  /** Text in, text out: `boxes` are its own fields, `inputs` the linked ones. */
  text: (type, boxes, options) => new FakeNode(type, {
    inputs: boxes.map((box) => [box.name, "STRING", box.name]), outputs: [["STRING"]], widgets: boxes, ...options,
  }),
};

/** app.canvas with the calls that change the undo history counted in `undoSteps`. */
export function canvas(graph, selected = []) {
  let depth = 0;
  return {
    graph, undoSteps: 0, ds: { visible_area: [1000, 2000, 400, 200] },
    selected_nodes: Object.fromEntries(selected.map((node) => [node.id, node])),
    emitBeforeChange() { depth += 1; },
    emitAfterChange() { if (--depth === 0) this.undoSteps += 1; },
    setDirty() {},
  };
}
