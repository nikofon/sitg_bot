import { ApiError } from "../api/client";
import { element, replaceChildren } from "./dom";
import type { KnowledgeActions, KnowledgeI18n, KnowledgeMessageKey } from "./knowledge";

export const ankiMessageKeys = [
  "knowledge.anki.title", "knowledge.anki.file", "knowledge.anki.import", "knowledge.anki.export",
  "knowledge.anki.limits", "knowledge.anki.losses", "knowledge.anki.export_limits",
  "knowledge.anki.size", "knowledge.anki.invalid_file", "knowledge.anki.staged",
  "knowledge.anki.skipped", "knowledge.anki.skipped.invalid_notes", "knowledge.anki.skipped.unknown_model_notes",
  "knowledge.anki.skipped.links", "knowledge.anki.skipped.tags", "knowledge.anki.skipped.media",
  "knowledge.anki.skipped.images", "knowledge.anki.skipped.audio", "knowledge.anki.skipped.other",
  "knowledge.anki.tagging", "knowledge.anki.tagging_hint", "knowledge.anki.palette",
  "knowledge.anki.suggestions", "knowledge.anki.classification_failed", "knowledge.anki.status_unknown",
  "knowledge.anki.refund", "knowledge.imports.type.anki", "knowledge.anki.unit",
  "error.anki_unsupported", "error.anki_invalid_package", "error.feature_disabled",
  "error.quota_exceeded", "error.queued_cap_exceeded", "error.forbidden", "error.authentication_required",
] as const;

/** Only stable local copy, never archive names, imported HTML or model error text. */
export function ankiError(error: unknown, i18n: KnowledgeI18n): string {
  if (error instanceof ApiError) {
    if (error.messageKey === "error.anki_unsupported" || error.messageKey === "error.anki_invalid_package") {
      return i18n.t(error.messageKey);
    }
    const key = `error.${error.code}`;
    if ((ankiMessageKeys as readonly string[]).includes(key)) return i18n.t(key as KnowledgeMessageKey);
  }
  return i18n.t("knowledge.error");
}

/** Plain staging is deliberately independent of all AI entitlements. */
export function createAnkiControls(
  i18n: KnowledgeI18n, actions: KnowledgeActions, staged: () => void,
): HTMLElement {
  const picker = element("input", { type: "file", accept: ".apkg",
    "aria-label": i18n.t("knowledge.anki.file") });
  const size = element("p", { className: "field-help", role: "status" });
  const report = element("div", { role: "status", "aria-live": "polite" });
  const error = element("p", { className: "error-text", role: "alert" });
  const start = element("button", { type: "button", className: "primary-button knowledge-anki-import", disabled: true },
    i18n.t("knowledge.anki.import"));
  const download = element("button", { type: "button", className: "secondary-button knowledge-anki-export" },
    i18n.t("knowledge.anki.export"));
  let file: File | undefined;
  let busy = false;
  let reader: FileReader | undefined;
  let objectUrl: string | undefined;
  let revokeTimer: number | undefined;
  const revoke = (): void => {
    window.clearTimeout(revokeTimer);
    revokeTimer = undefined;
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    objectUrl = undefined;
  };
  const cleanup = (): void => { reader?.abort(); revoke(); };
  actions.signal?.addEventListener("abort", cleanup, { once: true });
  picker.addEventListener("change", () => {
    file = picker.files?.[0];
    error.textContent = "";
    size.textContent = file ? i18n.t("knowledge.anki.size", { size: (file.size / 1048576).toFixed(2) }) : "";
    const valid = file && file.size > 0 && file.size <= 4 * 1048576 && /\.apkg$/i.test(file.name);
    start.disabled = !valid || !actions.importAnki || busy;
    if (file && !valid) error.textContent = i18n.t("knowledge.anki.invalid_file");
  });
  start.addEventListener("click", () => {
    if (!file || start.disabled || !actions.importAnki || actions.signal?.aborted) return;
    const selected = file;
    busy = true;
    picker.disabled = start.disabled = true;
    error.textContent = "";
    replaceChildren(report);
    const read = new Promise<string>((resolve, reject) => {
      reader = new FileReader();
      reader.onload = () => resolve(String(reader!.result).split(",")[1] ?? "");
      reader.onerror = () => reject(new Error("read_failed"));
      reader.onabort = () => reject(new DOMException("Aborted", "AbortError"));
      reader.readAsDataURL(selected);
    });
    void read.then((source) => {
      if (actions.signal?.aborted) throw new DOMException("Aborted", "AbortError");
      return actions.importAnki!(source, selected.name);
    }).then((result) => {
      if (actions.signal?.aborted) return;
      report.append(element("p", {}, i18n.t("knowledge.anki.staged")),
        element("p", {}, i18n.t("knowledge.anki.skipped", { count: result.skipped_count })));
      const reasons = element("ul");
      for (const skip of result.skipped_details) {
        const key = `knowledge.anki.skipped.${skip.reason}`;
        reasons.append(element("li", {}, i18n.t((ankiMessageKeys as readonly string[]).includes(key)
          ? key as KnowledgeMessageKey : "knowledge.anki.skipped.other", { count: skip.count })));
      }
      report.append(reasons);
      staged();
    }).catch((failure: unknown) => {
      if (!actions.signal?.aborted) error.textContent = ankiError(failure, i18n);
    }).finally(() => {
      reader = undefined;
      busy = false;
      if (!actions.signal?.aborted) { picker.disabled = false; start.disabled = false; }
    });
  });
  download.disabled = !actions.exportAnki;
  download.addEventListener("click", () => {
    if (!actions.exportAnki || download.disabled || actions.signal?.aborted) return;
    download.disabled = true;
    error.textContent = "";
    void actions.exportAnki().then((blob) => {
      if (actions.signal?.aborted) return;
      if (!blob.size || blob.size > 32 * 1048576) throw new Error("invalid_export");
      revoke();
      objectUrl = URL.createObjectURL(blob);
      const anchor = element("a", { href: objectUrl, download: "sitg-knowledge-library.apkg", rel: "noopener", hidden: true });
      document.body.append(anchor);
      try { anchor.click(); } finally { anchor.remove(); }
      // Allow the browser to consume the URL, but retain no private library blob after use/exit.
      revokeTimer = window.setTimeout(revoke, 1000);
    }).catch((failure: unknown) => {
      revoke();
      if (!actions.signal?.aborted) error.textContent = ankiError(failure, i18n);
    }).finally(() => { if (!actions.signal?.aborted) download.disabled = false; });
  });
  return element("details", { className: "knowledge-anki resource-card" },
    element("summary", {}, i18n.t("knowledge.anki.title")),
    element("div", { className: "stack" },
      element("p", { className: "field-help" }, i18n.t("knowledge.anki.limits")),
      element("p", { className: "field-help" }, i18n.t("knowledge.anki.losses")),
      element("label", {}, i18n.t("knowledge.anki.file"), picker), size,
      element("div", { className: "settings-actions" }, start, download),
      element("p", { className: "field-help" }, i18n.t("knowledge.anki.export_limits")), report, error));
}
