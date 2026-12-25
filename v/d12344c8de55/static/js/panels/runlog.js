// Tab 6: which agent ran what, on which model (or on none).

import { h, clear, fix, money, count, tierBadge, state as stateTag } from "../dom.js";
import { state } from "../store.js";

const STATUS = {
  running: ["running", "Running"],
  done: ["ok", "Done"],
  failed: ["error", "Failed"],
  fallback: ["warning", "Fell back to rules"],
};

export function statusTag(status) {
  const [kind, word] = STATUS[status] || ["info", status];
  return stateTag(kind, word);
}

const number = (n) => n.toLocaleString("en-US");

export function createRunlogPanel() {
  const el = h("div", { class: "runlog stack" });
  let signature = "";

  function totals(log) {
    return h("div", { class: "card totals-wrap" },
      h("table", { class: "totals" },
        h("caption", null, "Totals per tier"),
        h("thead", null, h("tr", null,
          h("th", null, "Ran on"), h("th", { class: "num" }, "Tasks"), h("th", { class: "num" }, "Seconds"),
          h("th", { class: "num" }, "Tokens in / out"), h("th", { class: "num" }, "Cost"))),
        h("tbody", null, ["sonnet", "haiku", "rules"].map((tier) => {
          const rows = log.filter((t) => t.tier === tier);
          const sum = (k) => rows.reduce((n, t) => n + (t[k] || 0), 0);
          const rules = tier === "rules";
          const unused = rules || !rows.length; // no model call, so no tokens or cost to show
          return h("tr", { class: rules ? "rules-row" : "" },
            h("td", null, tierBadge(tier), rules ? " no AI call" : ""),
            h("td", { class: "num mono" }, rows.length),
            h("td", { class: "num mono" }, fix(sum("seconds"), 1)),
            h("td", { class: "num mono" }, unused ? "-" : `${number(sum("input_tokens"))} / ${number(sum("output_tokens"))}`),
            h("td", { class: "num mono" }, unused ? "-" : money(sum("cost_usd"))));
        }))));
  }

  /** Long identical error text repeated on every task is shown once at the top, not as an error per task. */
  function repeatedErrors(log) {
    const counts = new Map();
    for (const t of log) if (t.error) counts.set(t.error, (counts.get(t.error) || 0) + 1);
    return new Map([...counts].filter(([, n]) => n > 1));
  }

  function taskCard(t, repeated) {
    const rules = t.tier === "rules";
    const shared = t.error && repeated.has(t.error);
    const tag = shared && t.status !== "failed" ? stateTag("warning", "Fell back to rules") : statusTag(t.status);
    return h("article", { class: "card task-card" },
      h("div", { class: "task-head" },
        h("strong", null, t.task.replace(/_/g, " ")),
        h("span", { class: "task-meta" }, t.agent),
        h("span", { class: "pill" }, tag),
        h("span", { class: "pill" }, tierBadge(t.tier))),
      h("p", { class: "task-detail" },
        h("span", { class: "mono" }, rules ? "no model call" : t.model || "model not reported"),
        " · ", h("span", { class: "mono" }, `${fix(t.seconds, 1)} s`),
        rules ? null : [" · ", h("span", { class: "mono" }, `${number(t.input_tokens)} / ${number(t.output_tokens)} tokens`), " · ", h("span", { class: "mono" }, money(t.cost_usd))]),
      h("p", { class: "task-detail" }, `Routed to ${t.requested_tier === "sonnet" ? "Sonnet" : "Haiku"}: ${t.route_reason}`),
      t.summary ? h("p", { class: "task-detail" }, t.summary) : null,
      t.error && !shared ? h("p", { class: "task-error" }, t.error) : null);
  }

  function render(job) {
    clear(el);
    const log = job.log || [];
    if (!log.length) return el.append(h("div", { class: "card" }, h("p", { class: "muted" }, "No agent tasks have run yet.")));
    const noModel = log.every((t) => t.tier === "rules");
    const repeated = repeatedErrors(log);
    el.append(
      noModel ? h("div", { class: "card" }, h("p", { class: "hint" }, "No model was called for this job. Every task ran on deterministic rules.")) : "",
      ...[...repeated].map(([text, n]) => h("div", { class: "runlog-info", role: "note" },
        stateTag("info", "Note"),
        h("p", null, `${text} Applies to ${count(n, "task")}; each one fell back to the deterministic rules.`))),
      totals(log),
      h("div", { class: "task-list" }, log.map((t) => taskCard(t, repeated))));
  }

  return {
    el,
    update() {
      const job = state.job;
      if (!job) return;
      const next = JSON.stringify([state.jobId, job.log]);
      if (next !== signature) {
        signature = next;
        render(job);
      }
    },
  };
}
