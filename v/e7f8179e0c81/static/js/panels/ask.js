// "Ask about this setup": the operator assistant. The element persists so typing survives polls.

import { h, clear, tierBadge, state as stateTag } from "../dom.js";
import { state } from "../store.js";
import { api } from "../api.js";

export function createAsk(root) {
  const history = new Map(); // job id -> [{question, answer, tier, model, error}]
  const input = h("input", { type: "text", "aria-label": "Question about this setup", placeholder: "How do I set Z zero for T2?", maxlength: 2000 });
  const button = h("button", { type: "submit" }, "Ask");
  const answers = h("div", { class: "answers", "aria-live": "polite" });
  const form = h("form", {
    onsubmit: async (e) => {
      e.preventDefault();
      const question = input.value.trim();
      const id = state.jobId;
      if (!question || !id) return;
      const entry = { question };
      if (!history.has(id)) history.set(id, []);
      history.get(id).push(entry);
      input.value = "";
      button.disabled = true;
      render();
      try {
        Object.assign(entry, await api.ask(id, question));
      } catch (err) {
        entry.error = err.message;
        if (!input.value) input.value = question;
      }
      button.disabled = false;
      render();
    },
  }, input, button);
  root.append(h("details", { class: "ask" },
    h("summary", null, "Ask about this setup"),
    h("div", { class: "ask-panel" }, answers, form)));

  let shownFor = null;
  function render() {
    clear(answers);
    const entries = history.get(state.jobId) || [];
    if (!entries.length) {
      answers.append(h("p", { class: "answers-empty muted" }, "No questions yet for this job."));
    }
    for (const e of entries) {
      answers.append(h("div", { class: "answer" },
        h("p", { class: "question" }, e.question),
        e.error
          ? h("p", { class: "answer-error" }, stateTag("error", e.error))
          : e.answer === undefined
            ? h("p", { class: "answer-pending muted", role: "status" }, stateTag("running", "Waiting for an answer..."))
            : [h("p", { class: "answer-text" }, e.answer),
              h("p", { class: "answered-by muted" }, "Answered by ", tierBadge(e.tier), " ",
                h("span", { class: "mono" }, e.tier === "rules" ? "no model call" : e.model || ""))]));
    }
    answers.scrollTop = answers.scrollHeight;
  }

  return {
    update() {
      if (shownFor !== state.jobId) {
        shownFor = state.jobId;
        input.value = "";
        render();
      }
    },
  };
}
