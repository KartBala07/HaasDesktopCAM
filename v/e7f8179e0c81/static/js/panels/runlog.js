// Tab 6: which agent ran what, on which model (or on none).

import { h, clear, append, fix, money, count, tierBadge, state as stateTag } from "../dom.js";
import { state, isRunning } from "../store.js";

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

function skeleton(status) {
  const line = (width) => h("span", { class: `skeleton-line skeleton-${width}` });
  return h("div", { class: "card loading" },
    h("p", { class: "loading-status", role: "status" }, status),
    h("div", { class: "skeleton", "aria-hidden": "true" },
      [0, 1, 2].map((i) => h("div", { class: "skeleton-row" },
        line(i % 2 ? "mid" : "wide"), line(i % 2 ? "narrow" : "short")))));
}

export function createRunlogPanel() {
  const el = h("div", { class: "runlog stack" });
  let signature = "";
  const openTasks = new Set(); // details disclosure stays open across poll re-renders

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

  function taskCard(t, repeated, i) {
    const rules = t.tier === "rules";
    const shared = t.error && repeated.has(t.error);
    const tag = shared && t.status !== "failed" ? stateTag("warning", "Fell back to rules") : statusTag(t.status);
    const key = `${t.id ?? i}:${t.task}`;
    const running = t.status === "running";
    return h("article", { class: `task-card${running ? " is-running" : ""}`, dataset: { task: t.task } },
      h("div", { class: "task-row" },
        h("div", { class: "task-head" },
          h("strong", null, t.task.replace(/_/g, " ")),
          h("span", { class: "task-meta" }, t.agent),
          h("span", { class: "task-model mono" }, rules ? "Rules" : t.model || "model not reported"),
          h("span", { class: "task-tier" }, tierBadge(t.tier))),
        h("div", { class: "task-status" }, tag, running ? h("span", { class: "task-pulse", "aria-hidden": "true" }) : null),
        h("div", { class: "task-nums" },
          h("span", { class: "mono" }, `${fix(t.seconds, 1)} s`),
          h("span", { class: "mono" }, rules ? "-" : `${number(t.input_tokens)} / ${number(t.output_tokens)} tokens`))),
      h("details", {
        class: "task-more",
        open: openTasks.has(key),
        ontoggle: (e) => { if (e.currentTarget.open) openTasks.add(key); else openTasks.delete(key); },
      },
        h("summary", null, "Details"),
        h("div", { class: "task-detail" },
          h("p", null, h("span", { class: "mono" }, `Routed to ${t.requested_tier === "sonnet" ? "Sonnet" : "Haiku"}: ${t.route_reason}`)),
          t.summary ? h("p", null, t.summary) : null,
          rules ? h("p", null, "No model call, so no tokens or cost.") : null)),
      t.error && !shared ? h("p", { class: "task-error" }, stateTag("error", "Error"), " ", t.error) : null);
  }

  function render(job) {
    const panel = el.closest(".panel");
    const scroll = panel ? panel.scrollTop : 0;
    clear(el);
    const log = job.log || [];
    if (!log.length) {
      if (job.status === "failed") {
        el.append(h("div", { class: "card state-block" },
          h("p", null, stateTag("error", "This job failed"), " ", h("span", { class: "muted" }, job.error || "No reason was given."))));
      } else if (isRunning()) {
        el.append(skeleton("Waiting for the first agent task..."));
      } else {
        el.append(h("div", { class: "card state-block" }, h("p", { class: "muted" }, "No agent tasks have run yet.")));
      }
      if (panel) panel.scrollTop = scroll;
      return;
    }
    const noModel = log.every((t) => t.tier === "rules");
    const repeated = repeatedErrors(log);
    const failed = log.filter((t) => t.status === "failed").length;
    const active = log.filter((t) => t.status === "running").length;
    append(el, [
      h("div", { class: "card" },
        h("p", { class: "log-state" },
          failed ? stateTag("error", `${count(failed, "step")} failed`)
            : active || isRunning() ? stateTag("running", active ? `${count(active, "step")} running` : "Running")
              : stateTag("ok", `All ${log.length} steps finished`)),
        noModel ? h("p", { class: "hint" }, "No model was called for this job. Every task ran on deterministic rules.") : null),
      repeated.size ? [...repeated].map(([text, n]) => h("div", { class: "card runlog-info", role: "note" },
        stateTag("info", "Note"),
        h("p", null, `${text} Applies to ${count(n, "task")}; each one fell back to the deterministic rules.`))) : null,
      h("div", { class: "task-list" }, log.map((t, i) => taskCard(t, repeated, i))),
      totals(log),
    ]);
    if (panel) panel.scrollTop = scroll;
  }

  return {
    el,
    update() {
      const job = state.job;
      if (!job) return;
      const next = JSON.stringify([state.jobId, job.log, job.status, job.error]);
      if (next !== signature) {
        signature = next;
        render(job);
      }
    },
  };
}
