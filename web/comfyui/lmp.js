// LoRA Manager Plus inside ComfyUI: the button for the manager page, the list on the node,
// and the messages the manager page sends to this workflow. Only this file has side effects.

import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";
import { request } from "./backend.js";
import { el } from "./dom.js";
import { applyLoras, applyPrompt } from "./edit.js";
import { LORA_NODE } from "./graph.js";
import { t } from "./i18n.js";
import { addLoraList, replaceOldLists } from "./lora_list.js";
import { rememberLoras } from "./picker.js";

const MANAGER_WINDOW = "lora-manager-plus";
const TOAST_MS = 6000;

function toast(severity, summary, detail) {
  app.extensionManager.toast.add({ severity, summary, detail, life: TOAST_MS });
}

function openManager() {
  // An empty address brings an open manager tab to the front without loading it again.
  const tab = window.open("", MANAGER_WINDOW);
  if (!tab) return toast("warn", t("popup_blocked"));
  const url = new URL(api.fileURL("/loras-plus"), location.href);
  let current = "";
  try {
    current = tab.location.pathname;
  } catch {
    // The tab was moved to another site.
  }
  if (current !== url.pathname) tab.location.href = url.href;
  tab.focus();
}

// ---------------------------------------------------------------- messages of the manager page

const HANDLERS = {
  "lmp.loras": (data) => applyLoras(app.canvas, data, (type) => window.LiteGraph.createNode(type)),
  "lmp.prompt": (data) => applyPrompt(app.canvas, data),
};
const answers = new Map(); // request id -> answer, so that a message that comes twice, also much later, is applied once
let ready = false;

async function receive({ event, data }) {
  const { request_id } = data;
  const known = answers.has(request_id);
  if (!known) {
    if (answers.size >= 1000) answers.delete(answers.keys().next().value);
    answers.set(request_id, handle(event, data));
  }
  const answer = answers.get(request_id);
  const { in_time: inTime } = await request("workflow/ack", { body: { request_id, ...answer } });
  // The manager page did not wait until this tab was looked at again.
  if (!inTime && !known && isForThePage(answer)) toast("warn", t(answer.code));
}

/** The manager page asks which node is meant, and copies a prompt that has no place here. */
const isForThePage = ({ status, code }) => status === "choose" || code === "no_prompt_target";

function handle(event, data) {
  let answer;
  try {
    answer = HANDLERS[event](data);
  } catch (error) {
    console.error("LoRA Manager Plus:", error);
    answer = { status: "failed", code: "internal" };
  }
  const { status, code, params } = answer;
  if (isForThePage(answer)) return answer;
  const set = params?.set?.map((name) => t(name)).join(t("separator"));
  const severity = status === "failed" ? "error" : code === "node_unconnected" || params?.off ? "warn" : "success";
  toast(severity, t(params?.off ? "loras_off" : code, { ...params, set }), status === "done" ? t("undo_hint") : undefined);
  if (status === "done" && event === "lmp.loras") rememberLoras(data.entries.map((entry) => entry.name));
  return answer;
}

/** Tell the server that this tab was used last. The answer holds the messages that waited for it, in their order. */
async function announce() {
  if (!ready || !api.clientId) return;
  const { messages } = await request("workflow/active", { body: { client_id: api.clientId } });
  await Promise.all(messages.map(receive));
}

/** The manager may be missing or locked; ComfyUI goes on without it. */
const quietly = (task) => () => task().catch((error) => console.warn("LoRA Manager Plus:", error));

// ---------------------------------------------------------------- extension

const command = "LoraManagerPlus.Open";

app.registerExtension({
  name: "LoraManagerPlus",
  commands: [{ id: command, label: () => t("open_manager_tip"), icon: "lmp-toolbar-icon", function: openManager }],
  menuCommands: [{ path: ["Extensions"], commands: [command] }],
  get actionBarButtons() {
    return [{ icon: "lmp-toolbar-icon", label: t("open_manager"), tooltip: t("open_manager_tip"), onClick: openManager }];
  },

  init() {
    document.head.append(el("link", { rel: "stylesheet", href: new URL("./lmp.css", import.meta.url).href }));
  },

  setup() {
    for (const event of Object.keys(HANDLERS)) {
      // Before the first workflow is there, the server keeps the message for announce().
      api.addEventListener(event, ({ detail }) => { if (ready) quietly(() => receive({ event, data: detail }))(); });
    }
    const report = quietly(announce);
    api.addEventListener("status", function first() {
      if (!api.clientId) return;
      api.removeEventListener("status", first);
      report();
    });
    api.addEventListener("reconnected", report);
    window.addEventListener("focus", report);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) report(); });
  },

  nodeCreated(node) {
    if (node.comfyClass === LORA_NODE) addLoraList(node);
  },

  afterConfigureGraph() {
    replaceOldLists(app.canvas.graph);
    if (ready) return;
    ready = true;
    quietly(announce)();
  },
});
