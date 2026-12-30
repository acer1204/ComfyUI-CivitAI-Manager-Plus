// report(text, problems)   one message after work on several models. What went wrong is one click away.
//   text: a full sentence · problems: [{name, code, params}] as in tasks and in the answers of models/…

import { errorText } from "../api.js";
import { h } from "../dom.js";
import { num, sentences, t } from "../i18n.js";
import "../i18n/library.js";
import { openDialog } from "../ui/dialog.js";
import { toast } from "../ui/toast.js";

export function report(text, problems = []) {
  if (!problems.length) {
    toast(text);
    return;
  }
  toast(sentences(text, t("library.problems.count", { n: num(problems.length) })), {
    kind: "warn", action: { label: t("view"), run: () => showProblems(problems) },
  });
}

function showProblems(problems) {
  openDialog({
    title: t("library.problems.title"),
    size: "s",
    body: h("ul", { class: "namelist" }, problems.map((item) => h("li", {},
      item.name && h("strong", {}, item.name), h("small", {}, errorText(item))))),
  });
}
