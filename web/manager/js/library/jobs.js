// Work on many models: starts it, shows it in lines below the toolbar and says how it ended.
//
// createJobs({show(patch), onEnd()}) → {el, checkUpdates(target, category), compareFiles(category), renew(category), resume(),
//                                       running(kind), showRepair(row)}
//   show(patch)       opens the library with these conditions, from the message at the end
//   onEnd()           some work has ended: models may have changed
//   checkUpdates(target, category)   {ids} of this category | {category, folder?}
//   renew(category)   looks for new files and completes what is not complete
//   resume()          also shows what was already running when the page was opened
//   showRepair(row)   the row of a run of 補齊資料與範例圖 over several models, or undefined

import { pollDownloads, showError, startRepair, viewDownloads } from "../actions.js";
import { errorText, post } from "../api.js";
import { h } from "../dom.js";
import { num, t } from "../i18n.js";
import { button } from "../ui/button.js";
import { progressBar } from "../ui/progress.js";
import { toast } from "../ui/toast.js";
import { reportDelete, reportMove } from "./files.js";
import { report } from "./report.js";
import { followTask, onTasks, stopTask, strayTasks } from "./tasks.js";

const TEXTS = {
  scan: "library.task.scan",
  check_updates: "library.task.updates",
  duplicates: "library.task.duplicates",
  file_ops: "library.task.move",
  delete: "library.task.delete",
};
// Shorter work gets no line: the cards below would jump down and up again.
const SHOW_AFTER = 1000;

export function createJobs({ show, onEnd }) {
  const lines = new Map();
  // Task id → its end. Every task is reported once, also when resume() finds it before the answer of its start is here.
  const ends = new Map();
  // Task id → {category, folder} that was asked about. The user may be somewhere else when the message comes.
  const places = new Map();
  const el = h("div", { class: "jobs" });
  // Kind → when it was first seen running.
  const since = new Map();
  let tasks = [];

  onTasks((running) => {
    tasks = running;
    // One line per kind: the first scan ever is one task per category.
    for (const kind of Object.keys(TEXTS)) {
      const task = running.find((item) => item.kind === kind);
      if (!task) since.delete(kind);
      else if (!since.has(kind)) since.set(kind, performance.now());
      drawLine(kind, task && performance.now() - since.get(kind) >= SHOW_AFTER && { text: t(TEXTS[kind]), detail: task.current, done: task.done, total: task.total, id: task.id }, {
        label: t("library.task.stop"), run: () => stopTask(tasks.find((item) => item.kind === kind)).catch(showError),
      });
    }
  });

  function showRepair(row) {
    drawLine("repair", row && { text: t("repair"), detail: "", done: row.done, total: row.count }, {
      label: t("view"), run: () => { location.hash = "#downloads"; },
    });
  }

  function drawLine(kind, now, action) {
    if (!now) {
      lines.get(kind)?.el.remove();
      lines.delete(kind);
      return;
    }
    if (!lines.has(kind)) {
      lines.set(kind, createLine(now.text, action));
      el.append(lines.get(kind).el);
    }
    lines.get(kind).set(now);
  }

  const reports = {
    check_updates({ id, result, status, errors }) {
      if (result.updates) {
        toast(t("library.updates.found", { n: num(result.updates) }), { action: { label: t("view"), run: () => show({ updates: true, ...places.get(id) }) } });
      } else if (status === "done") toast(t("library.updates.none"));
      if (result.importing) {
        pollDownloads();
        toast(t("library.updates.importing", { n: num(result.importing) }), { action: viewDownloads() });
      }
      if (errors.length) report("", errors);
    },
    duplicates({ result, errors }) {
      if (errors.length) report(t("library.duplicates.found", { n: num(result.groups) }), errors);
      else if (result.groups !== undefined) toast(t("library.duplicates.found", { n: num(result.groups) }));
    },
    file_ops: reportMove,
    delete: (task) => reportDelete(task),
  };

  function follow(task) {
    if (!ends.has(task.id)) ends.set(task.id, finish(task));
    return ends.get(task.id);
  }

  async function finish(task) {
    const done = await followTask(task);
    if (done.status === "error") toast(errorText(done.errors[done.errors.length - 1]), { kind: "error" });
    else reports[done.kind]?.(done);
    onEnd();
    return done;
  }

  async function start(path, body, place) {
    try {
      const { task } = await post(path, body);
      places.set(task.id, place);
      return await follow(task);
    } catch (err) {
      showError(err);
      return null;
    }
  }

  async function renew(category) {
    const done = await start("scan", { category });
    if (done?.status === "done") await startRepair({ category }, t("library.refresh.done"));
  }

  async function resume() {
    // Without an answer the list says why.
    for (const task of await strayTasks().catch(() => [])) follow(task);
  }

  return {
    el,
    showRepair,
    renew,
    resume,
    checkUpdates: (target, category = target.category) => start("updates/check", target, { category, folder: target.folder || "", ...(target.folder && { by: "folder" }) }),
    compareFiles: (category) => start("duplicates/scan", { category }),
    running: (kind) => tasks.some((task) => task.kind === kind),
  };
}

function createLine(text, action) {
  const count = h("span", { class: "job-count" });
  const detail = h("span", { class: "job-detail" });
  const bar = progressBar(null, { label: text });
  const el = h("div", { class: "job" }, h("strong", {}, text), bar, count, detail,
    button(action.label, { kind: "quiet", onClick: action.run }));
  return {
    el,
    set(now) {
      count.textContent = now.total ? `${num(now.done)} / ${num(now.total)}` : "";
      detail.textContent = now.detail;
      bar.set(now.total ? (now.done / now.total) * 100 : null);
    },
  };
}
