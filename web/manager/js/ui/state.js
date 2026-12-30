// What a view shows instead of its content.
//
// stateBox({icon, title, text, actions})   actions: [{label, icon, kind, write, run}]
// errorState(err, retry)                   one sentence and 重試

import { h, icon as drawIcon } from "../dom.js";
import { errorText } from "../api.js";
import { t } from "../i18n.js";
import { button } from "./button.js";

export function stateBox({ icon, title, text, actions = [], role = null }) {
  return h("div", { class: "state", role },
    drawIcon(icon),
    h("h2", {}, title),
    text && h("p", {}, text),
    actions.length > 0 && h("div", { class: "state-actions" },
      actions.map(({ label, run, ...options }) => button(label, { ...options, onClick: run }))));
}

export function errorState(err, retry) {
  const offline = err.code === "unreachable" || err.code === "offline" || err.code === "timeout";
  return stateBox({
    role: "alert",
    icon: offline ? "offline" : "warning",
    title: offline ? t("state.offline") : t("state.error"),
    text: errorText(err),
    actions: [{ label: t("retry"), icon: "refresh", run: retry }],
  });
}
