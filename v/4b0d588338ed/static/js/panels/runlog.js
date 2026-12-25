// Tab 6: which agent ran what, on which model (or on none).

import { h, clear, fix, money, tierBadge, state as stateTag } from "../dom.js";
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
  const el = h("div", { class: "runlog" });
  let signature = "";

  function totals(log) {
    return h("table", { class: "totals" },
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
      })));
  }

  function render(job) {
    clear(el);
    const log = job.log || [];
    if (!log.length) return el.append(h("p", { class: "muted pad" }, "No agent tasks have run yet."));
    const noModel = log.every((t) => t.tier === "rules");
    el.append(
      noModel ? h("p", { class: "pad-x" }, "No model was called for this job. Every task ran on deterministic rules.") : "",
      totals(log),
      h("table", { class: "tasks" },
        h("caption", null, "Tasks in order"),
        h("thead", null, h("tr", null,
          h("th", null, "Task"), h("th", null, "Ran on"), h("th", { class: "num" }, "Time"),
          h("th", { class: "num" }, "Tokens"), h("th", { class: "num" }, "Cost"))),
        log.map((t) => {
          const rules = t.tier === "rules";
          return h("tbody", { class: rules ? "rules-row" : "" },
            h("tr", null,
              h("td", null, h("strong", null, t.task.replace(/_/g, " ")), h("div", { class: "muted" }, t.agent)),
              h("td", null, tierBadge(t.tier)),
              h("td", { class: "num mono" }, `${fix(t.seconds, 1)} s`),
              h("td", { class: "num mono" }, rules ? "-" : `${number(t.input_tokens)} / ${number(t.output_tokens)}`),
              h("td", { class: "num mono" }, rules ? "-" : money(t.cost_usd))),
            h("tr", { class: "task-detail" }, h("td", { colspan: 5 },
              h("p", null, statusTag(t.status), " ",
                h("span", { class: "mono" }, rules ? "no model call" : t.model || "model not reported")),
              h("p", { class: "muted" }, `Routed to ${t.requested_tier === "sonnet" ? "Sonnet" : "Haiku"}: ${t.route_reason}`),
              t.summary ? h("p", null, t.summary) : null,
              t.error ? h("p", { class: "task-error" }, t.error) : null)));
        })));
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
