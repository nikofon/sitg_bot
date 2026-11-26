import { element, replaceChildren } from "./dom";
import type { KnowledgeActions, KnowledgeClassification, KnowledgeI18n, KnowledgeImportDetail, KnowledgeMessageKey } from "./knowledge";
import { ankiError } from "./knowledge-anki";
import { tagChip } from "./knowledge-shared";

const statusKeys: Record<KnowledgeClassification["status"], KnowledgeMessageKey> = {
  queued: "knowledge.dissection.status.queued", running: "knowledge.dissection.status.running",
  succeeded: "knowledge.dissection.status.succeeded", partially_succeeded: "knowledge.dissection.status.partially_succeeded",
  failed: "knowledge.dissection.status.failed", cancelled: "knowledge.dissection.status.cancelled",
};

/** Opening/reopening only observes durable work. AI starts exclusively on the opt-in button. */
export function createAnkiClassification(
  detail: KnowledgeImportDetail, i18n: KnowledgeI18n, actions: KnowledgeActions,
  signal: AbortSignal, suggestionsChanged: (detail: KnowledgeImportDetail) => void,
): HTMLElement {
  const root = element("section", { className: "knowledge-anki-classification stack" });
  const state = element("p", { role: "status", "aria-live": "polite" });
  const error = element("p", { className: "error-text", role: "alert" });
  const palette = element("p", { className: "knowledge-fact-tags" });
  const start = element("button", { type: "button", className: "secondary-button knowledge-anki-classify" },
    i18n.t("knowledge.anki.tagging"));
  const cancel = element("button", { type: "button", className: "secondary-button knowledge-anki-cancel" },
    i18n.t("knowledge.cancel"));
  let classification = detail.ai_classification;
  let timer: number | undefined;
  let busy = false;
  let observationRevision = 0;
  const active = (): boolean => classification?.status === "queued" || classification?.status === "running";
  const render = (): void => {
    state.textContent = classification ? i18n.t(statusKeys[classification.status] ?? "knowledge.anki.status_unknown") : "";
    if (classification?.status === "failed") state.textContent += ` · ${i18n.t("knowledge.anki.classification_failed")}`;
    start.hidden = detail.status !== "pending" || !actions.classifyAnki;
    start.disabled = busy || active();
    cancel.hidden = !active() || !actions.cancel;
    cancel.disabled = busy;
  };
  const retry = (): void => {
    window.clearTimeout(timer);
    if (!signal.aborted) timer = window.setTimeout(() => { void poll(); }, 3000);
  };
  const reload = async (): Promise<void> => {
    const revision = observationRevision;
    const loaded = await actions.loadImportDetail?.(detail.id, signal);
    if (signal.aborted || revision !== observationRevision || !loaded) return;
    classification = loaded.ai_classification;
    suggestionsChanged(loaded);
    render();
  };
  const poll = async (): Promise<void> => {
    if (signal.aborted || !classification || !actions.loadAnalysis) return;
    const revision = observationRevision;
    const requestId = classification.request_id;
    try {
      // This read reconciles stale leases; review detail alone does not.
      const observed = await actions.loadAnalysis(requestId, signal);
      if (signal.aborted || revision !== observationRevision) return;
      if (!observed) throw new Error("missing_status");
      classification = observed;
      render();
      error.textContent = "";
      if (active()) retry();
      else await reload();
    } catch {
      if (signal.aborted || revision !== observationRevision) return;
      // A failed read is not proof of failure/cancellation. Keep the durable state and retry.
      error.textContent = i18n.t("knowledge.anki.status_unknown");
      retry();
    }
  };
  start.addEventListener("click", () => {
    if (start.disabled || signal.aborted || !actions.classifyAnki) return;
    ++observationRevision;
    window.clearTimeout(timer);
    busy = true;
    error.textContent = "";
    render();
    void actions.classifyAnki(detail.id).then(async (result) => {
      if (signal.aborted) return;
      classification = result;
      render();
      if (active()) await poll();
      else await reload();
    }).catch((failure: unknown) => {
      if (!signal.aborted) error.textContent = ankiError(failure, i18n);
    }).finally(() => { busy = false; if (!signal.aborted) render(); });
  });
  cancel.addEventListener("click", () => {
    if (cancel.disabled || signal.aborted || !classification || !actions.cancel) return;
    ++observationRevision;
    window.clearTimeout(timer);
    busy = true;
    render();
    void actions.cancel(classification.request_id).then(async () => {
      if (signal.aborted) return;
      window.clearTimeout(timer);
      await poll();
    }).catch((failure: unknown) => {
      if (!signal.aborted) {
        error.textContent = ankiError(failure, i18n);
        if (active()) retry();
      }
    }).finally(() => { busy = false; if (!signal.aborted) render(); });
  });
  signal.addEventListener("abort", () => window.clearTimeout(timer), { once: true });
  void actions.loadTags?.().then((pool) => {
    if (!signal.aborted) replaceChildren(palette, i18n.t("knowledge.anki.palette"), " ",
      ...pool.items.map((tag) => tagChip(tag)));
  }).catch(() => { /* Palette observation is optional; the server rechecks it on explicit start. */ });
  root.append(element("h4", {}, i18n.t("knowledge.anki.tagging")),
    element("p", { className: "field-help" }, i18n.t("knowledge.anki.tagging_hint")), palette,
    state, element("div", { className: "settings-actions" }, start, cancel),
    element("p", { className: "field-help" }, i18n.t("knowledge.anki.refund")), error);
  render();
  if (active()) void poll();
  return root;
}
