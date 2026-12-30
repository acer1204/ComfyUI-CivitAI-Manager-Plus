// Long work of the server: scan, updates, duplicates, moving files. One poll serves everybody who waits.
//
// followTask(task) → Promise<task>   the task object of an answer, until it has ended
// onTasks(fn) → off()                fn([running tasks]) after every answer
// strayTasks() → Promise<[task]>     what is running and followed by nobody, for example started in another window
// stopTask(task)                     it stops between two files

import { get, post } from "../api.js";

const FIRST_PAUSE = 200;
const PAUSE = 1000;

// id → {task, ended: Promise, finish(task)}
const followed = new Map();
const listeners = new Set();
let timer = 0;
let pause = FIRST_PAUSE;

export function followTask(task) {
  if (!followed.has(task.id)) {
    const { promise: ended, resolve: finish } = Promise.withResolvers();
    followed.set(task.id, { task, ended, finish });
    // Most work is short: ask soon, then less often.
    pause = FIRST_PAUSE;
    plan();
    tell();
  }
  return followed.get(task.id).ended;
}

export function onTasks(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export async function strayTasks() {
  const { tasks } = await get("tasks");
  return tasks.filter((task) => task.status === "running" && !followed.has(task.id));
}

export const stopTask = (task) => post(`tasks/${task.id}/cancel`);

function tell() {
  const running = [...followed.values()].map((entry) => entry.task);
  for (const fn of listeners) fn(running);
}

function plan() {
  clearTimeout(timer);
  if (followed.size) timer = setTimeout(poll, pause);
}

async function poll() {
  if (!document.hidden) {
    // A task that is started while the answer is on its way is not in it.
    const asked = [...followed];
    try {
      take((await get("tasks")).tasks, asked);
    } catch {
      // The page says that ComfyUI does not answer; the next try may work.
    }
    pause = Math.min(PAUSE, pause * 2);
  }
  plan();
}

function take(tasks, asked) {
  const known = new Map(tasks.map((task) => [task.id, task]));
  for (const [id, entry] of asked) {
    // A task that nobody knows any more ended with the ComfyUI that ran it.
    entry.task = known.get(id) || { ...entry.task, status: "cancelled" };
    if (entry.task.status === "running") continue;
    followed.delete(id);
    entry.finish(entry.task);
  }
  tell();
}
