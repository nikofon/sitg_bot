import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiClient, ApiError } from "../api/client";
import { I18n } from "../i18n";
import { renderKnowledge, type KnowledgeActions, type KnowledgeImportDetail, type KnowledgeViewData } from "./knowledge";
import { renderKnowledgePage } from "./knowledge-page";

// Existing Vitest/jsdom runner, fake HTTP/actions only: not Anki/live-provider/browser acceptance.
const i18n = new I18n("en");
const initial: KnowledgeViewData = {
  facts: { state: "empty", items: [], total: 0, next_cursor: null, order: "title_asc" },
  sharing: { grants: [], links: [] }, dissection: { packets: [], requests: [] },
};
const detail: KnowledgeImportDetail = {
  id: "import-1", type: "anki", author: "Owner", status: "pending", fact_count: 2,
  packet_name: "PRIVATE MUST NOT APPEAR", created_at: "2026-11-01T00:00:00Z", request_id: null,
  approved_count: 0, ai_classification: null,
  sections: {
    new: [{ id: "new-1", title: "<img src=x onerror=alert(1)>", description: "<script>private()</script>",
      author: "", links: [], images: [], tag_names: ["original"], selected: true }],
    potential_duplicates: [],
    duplicates: [{ id: "duplicate-1", title: "Duplicate", description: "Same content", author: "",
      links: [], images: [], tag_names: [], selected: false }],
  },
};
const controllers: AbortController[] = [];
const controller = (): AbortController => { const value = new AbortController(); controllers.push(value); return value; };
const button = (text: string, root: ParentNode = document): HTMLButtonElement =>
  [...root.querySelectorAll("button")].find((node) => node.textContent === text)!;
const flush = async (): Promise<void> => { for (let index = 0; index < 16; ++index) await Promise.resolve(); };
const pick = (root: ParentNode, file: File): void => {
  const picker = root.querySelector<HTMLInputElement>('input[type="file"][accept=".apkg"]')!;
  Object.defineProperty(picker, "files", { configurable: true, value: [file] });
  picker.dispatchEvent(new Event("change"));
};
function setup(overrides: Partial<KnowledgeActions> = {}) {
  const life = controller();
  const actions: KnowledgeActions = {
    signal: life.signal, loadFacts: vi.fn().mockResolvedValue(initial.facts), loadFact: vi.fn(), dissect: vi.fn(),
    loadTags: vi.fn().mockResolvedValue({ items: [{ tag_id: "history", name: "history", colour: "#123456" }] }),
    loadImports: vi.fn().mockResolvedValue({ items: [detail], next_cursor: null }),
    loadImportDetail: vi.fn().mockResolvedValue(structuredClone(detail)),
    decideImport: vi.fn().mockResolvedValue({ import_id: detail.id, status: "approved", approved_count: 1, skipped_count: 1 }),
    importAnki: vi.fn().mockResolvedValue({ import_id: detail.id, status: "pending", imported_count: 0,
      skipped_count: 1, skipped_details: [{ reason: "invalid_notes", count: 1 }, { reason: "audio", count: 3 }] }),
    exportAnki: vi.fn().mockResolvedValue(new Blob(["PK-deck"], { type: "application/octet-stream" })),
    classifyAnki: vi.fn().mockResolvedValue({ request_id: "job-1", status: "queued" }),
    loadAnalysis: vi.fn().mockResolvedValue({ request_id: "job-1", status: "running" }),
    cancel: vi.fn().mockResolvedValue(undefined), ...overrides,
  };
  const root = renderKnowledge(structuredClone(initial), i18n, actions);
  document.body.append(root);
  const review = async (): Promise<HTMLDialogElement> => {
    button("Pending imports", root).click();
    await flush();
    root.querySelector<HTMLButtonElement>(".knowledge-import-review")!.click();
    await flush();
    return document.querySelector<HTMLDialogElement>("dialog")!;
  };
  return { root, actions, life, review };
}
afterEach(() => {
  for (const life of controllers.splice(0)) life.abort();
  vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren();
});

describe("Anki plain import/export", () => {
  it("validates package name/size, shows loss counts, and stages without AI or automatic approval", async () => {
    const { root, actions } = setup();
    const start = root.querySelector<HTMLButtonElement>(".knowledge-anki-import")!;
    expect(start.disabled).toBe(true);
    for (const file of [new File(["x"], "bad.colpkg"), new File([], "empty.apkg"), new File([new Uint8Array(4 * 1048576 + 1)], "large.apkg")]) {
      pick(root, file);
      expect(start.disabled).toBe(true);
      expect(root.textContent).toContain("no larger than 4 MiB");
    }
    pick(root, new File(["PK"], "deck.apkg"));
    expect(root.textContent).toContain("Selected package: 0.00 MiB / 4 MiB");
    start.click(); start.click();
    await vi.waitFor(() => expect(actions.importAnki).toHaveBeenCalledOnce());
    expect(actions.importAnki).toHaveBeenCalledWith("UEs=", "deck.apkg");
    await vi.waitFor(() => expect(root.textContent).toContain("Skipped notes: 1"));
    expect(root.textContent).toContain("Audio: 3");
    expect(root.textContent).toContain("Invalid notes: 1");
    expect(actions.classifyAnki).not.toHaveBeenCalled();
    expect(actions.decideImport).not.toHaveBeenCalled();
    expect(root.textContent).toContain("collection.anki21b");
    expect(root.textContent).toContain("Tag spaces become underscores");
    // The selected file survives staging and tab switches; filters are untouched.
    const search = root.querySelector<HTMLInputElement>('[aria-label="Search facts"]')!;
    search.value = "keep draft"; search.dispatchEvent(new Event("input"));
    button("Pending imports", root).click(); button("Library", root).click();
    expect(search.value).toBe("keep draft");
    expect(root.querySelector<HTMLInputElement>('input[accept=".apkg"]')!.files?.[0]?.name).toBe("deck.apkg");
  });

  it("localizes package errors without rendering server/archive markup and preserves the picker", async () => {
    const { root, actions } = setup({ importAnki: vi.fn().mockRejectedValue(new ApiError("feature_disabled", 400, false,
      undefined, "error.anki_unsupported", { private: "<img src=x>" })) });
    pick(root, new File(["PK"], "deck.apkg"));
    root.querySelector<HTMLButtonElement>(".knowledge-anki-import")!.click();
    await vi.waitFor(() => expect(root.querySelector(".knowledge-anki [role=alert]")!.textContent).toContain("Re-export"));
    expect(root.querySelector(".knowledge-anki img")).toBeNull();
    expect(root.textContent).not.toContain("<img src=x>");
    expect(actions.classifyAnki).not.toHaveBeenCalled();
    expect(root.querySelector<HTMLInputElement>('input[accept=".apkg"]')!.files?.length).toBe(1);
  });

  it.each(["timer", "navigation"])("downloads a fixed .apkg filename and revokes private object URLs on %s", async (cleanup) => {
    vi.useFakeTimers();
    const create = vi.fn(() => "blob:private-deck"); const revoke = vi.fn();
    vi.stubGlobal("URL", class extends URL { static createObjectURL = create; static revokeObjectURL = revoke; });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      expect(this.download).toBe("sitg-knowledge-library.apkg");
      expect(this.href).toBe("blob:private-deck");
      expect(this.isConnected).toBe(true);
    });
    const { root, life, actions } = setup();
    root.querySelector<HTMLButtonElement>(".knowledge-anki-export")!.click();
    root.querySelector<HTMLButtonElement>(".knowledge-anki-export")!.click();
    await flush();
    expect(actions.exportAnki).toHaveBeenCalledOnce(); expect(click).toHaveBeenCalledOnce();
    expect(document.querySelector('a[download]')).toBeNull();
    if (cleanup === "navigation") life.abort();
    else await vi.advanceTimersByTimeAsync(1000);
    expect(revoke).toHaveBeenCalledWith("blob:private-deck");
    expect(vi.getTimerCount()).toBe(0);
  });

  it("aborts an in-flight file read on navigation without uploading or starting AI", async () => {
    const abort = vi.spyOn(FileReader.prototype, "abort");
    const { root, actions, life } = setup();
    pick(root, new File(["PK"], "deck.apkg"));
    root.querySelector<HTMLButtonElement>(".knowledge-anki-import")!.click();
    life.abort(); await flush();
    expect(abort).toHaveBeenCalledOnce();
    expect(actions.importAnki).not.toHaveBeenCalled(); expect(actions.classifyAnki).not.toHaveBeenCalled();
  });

  it("ignores late export completion after navigation", async () => {
    let resolve!: (value: Blob) => void;
    const pending = new Promise<Blob>((done) => { resolve = done; });
    const create = vi.fn(); vi.stubGlobal("URL", class extends URL { static createObjectURL = create; });
    const { root, life } = setup({ exportAnki: () => pending });
    root.querySelector<HTMLButtonElement>(".knowledge-anki-export")!.click();
    life.abort(); resolve(new Blob(["PK"])); await flush();
    expect(create).not.toHaveBeenCalled();
  });

  it("uses authenticated payloads and accepted-action haptics, never AI on upload, including disabled AI", async () => {
    const life = controller();
    const feedback = { notifySuccess: vi.fn(), notifyError: vi.fn() };
    const fetcher = vi.fn<typeof fetch>(async (url) => {
      const path = String(url).split("?")[0]!;
      let data: unknown = {};
      if (path.endsWith("/session")) data = { csrf_token: "csrf-test-token", expires_at: "2099-01-01", locale: "en" };
      else if (path.endsWith("/entitlements")) data = { features: { anki_tag_classification: { enabled: false, remaining: 0, limit: 0, unit: "runs" } } };
      else if (path.endsWith("/tags")) data = { items: [] };
      else if (path.endsWith("/imports")) data = { items: [], next_cursor: null };
      else if (path.endsWith("/anki_import")) data = { import_id: "staged", status: "pending", imported_count: 0, skipped_count: 0, skipped_details: [] };
      else throw new Error(`Unexpected ${path}`);
      return new Response(JSON.stringify(data), { headers: { "Content-Type": "application/json" } });
    });
    const root = renderKnowledgePage(structuredClone(initial), new ApiClient("signed", fetcher), i18n, life.signal, feedback);
    document.body.append(root);
    pick(root, new File(["PK"], "owner.apkg"));
    root.querySelector<HTMLButtonElement>(".knowledge-anki-import")!.click();
    await vi.waitFor(() => expect(root.textContent).toContain("Staged for review"));
    const call = fetcher.mock.calls.find(([url]) => String(url).endsWith("/anki_import"))!;
    expect(call[1]).toMatchObject({ method: "POST", credentials: "include", signal: life.signal });
    expect(call[1]?.headers).toMatchObject({ "X-CSRF-Token": "csrf-test-token", "X-Idempotency-Key": expect.any(String) });
    expect(JSON.parse(String(call[1]?.body))).toEqual({ source_base64: "UEs=", filename: "owner.apkg" });
    expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/anki_classify"))).toBe(false);
    expect(feedback.notifySuccess).toHaveBeenCalledOnce(); expect(feedback.notifyError).not.toHaveBeenCalled();
  });
});

describe("explicit optional Anki classification and selected review", () => {
  it("posts authenticated classify/cancel payloads and polls the existing analysis reconciler with accepted haptics", async () => {
    const life = controller();
    const feedback = { notifySuccess: vi.fn(), notifyError: vi.fn() };
    let status: "running" | "cancelled" = "running";
    let started = false;
    const fetcher = vi.fn<typeof fetch>(async (url) => {
      const path = String(url).split("?")[0]!;
      let data: unknown;
      if (path.endsWith("/session")) data = { csrf_token: "csrf-test-token", expires_at: "2099-01-01", locale: "en" };
      else if (path.endsWith("/entitlements")) data = { features: {} };
      else if (path.endsWith("/tags")) data = { items: [{ tag_id: "history", name: "history", colour: "#123456" }] };
      else if (path.endsWith("/imports")) data = { items: [detail], next_cursor: null };
      else if (path.endsWith("/imports/import-1")) data = { ...detail, ai_classification: started ? { request_id: "job-1", status } : null };
      else if (path.endsWith("/anki_classify")) { started = true; data = { request_id: "job-1", status }; }
      else if (path.endsWith("/cancel")) { status = "cancelled"; data = {}; }
      else if (path.endsWith("/analysis")) data = { request_id: "job-1", status };
      else throw new Error(`Unexpected ${path}`);
      return new Response(JSON.stringify(data), { headers: { "Content-Type": "application/json" } });
    });
    const root = renderKnowledgePage(structuredClone(initial), new ApiClient("signed", fetcher), i18n, life.signal, feedback);
    document.body.append(root);
    button("Pending imports", root).click();
    await vi.waitFor(() => expect(root.querySelector(".knowledge-import-review")).not.toBeNull());
    root.querySelector<HTMLButtonElement>(".knowledge-import-review")!.click();
    await vi.waitFor(() => expect(document.querySelector(".knowledge-anki-classify")).not.toBeNull());
    document.querySelector<HTMLButtonElement>(".knowledge-anki-classify")!.click();
    await vi.waitFor(() => expect(document.querySelector<HTMLButtonElement>(".knowledge-anki-cancel")?.disabled).toBe(false));
    document.querySelector<HTMLButtonElement>(".knowledge-anki-cancel")!.click();
    await vi.waitFor(() => expect(document.querySelector(".knowledge-anki-classification [role=status]")!.textContent).toBe("Cancelled"));
    for (const [command, body] of [["anki_classify", { import_id: "import-1" }], ["cancel", { request_id: "job-1" }]] as const) {
      const call = fetcher.mock.calls.find(([url]) => String(url).endsWith(`/${command}`))!;
      expect(call[1]).toMatchObject({ method: "POST", credentials: "include", signal: life.signal });
      expect(call[1]?.headers).toMatchObject({ "X-CSRF-Token": "csrf-test-token", "X-Idempotency-Key": expect.any(String) });
      expect(JSON.parse(String(call[1]?.body))).toEqual(body);
    }
    expect(fetcher.mock.calls.some(([url]) => String(url) === "/api/miniapp/training/analysis?request_id=job-1")).toBe(true);
    expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/import_decide"))).toBe(false);
    expect(feedback.notifySuccess).toHaveBeenCalledTimes(2); expect(feedback.notifyError).not.toHaveBeenCalled();
  });
  it("does not start AI on open, keeps review usable on quota denial, and saves selected facts without AI", async () => {
    const { review, actions } = setup({ classifyAnki: vi.fn().mockRejectedValue(new ApiError("quota_exceeded", 409, false)) });
    const dialog = await review();
    expect(dialog.textContent).toContain("Anki import");
    expect(dialog.textContent).not.toContain("PRIVATE MUST NOT APPEAR");
    expect(dialog.querySelector("img")).toBeNull();
    expect(actions.classifyAnki).not.toHaveBeenCalled();
    expect(dialog.textContent).toContain("Current palette: history");
    dialog.querySelector<HTMLButtonElement>(".knowledge-anki-classify")!.click(); await flush();
    expect(dialog.querySelector(".knowledge-anki-classification [role=alert]")!.textContent).toContain("limit is exhausted");
    expect(actions.decideImport).not.toHaveBeenCalled();
    const duplicate = dialog.querySelector<HTMLInputElement>('input[value="duplicate-1"]')!;
    expect(duplicate.checked).toBe(false);
    dialog.querySelector<HTMLButtonElement>(".knowledge-import-approve")!.click(); await flush();
    expect(actions.decideImport).toHaveBeenCalledWith("import-1", "approve", ["new-1"]);
  });

  it("reconciles an active durable job, updates suggestions without resetting review input, and stops on completion", async () => {
    vi.useFakeTimers();
    const loaded = structuredClone(detail);
    loaded.ai_classification = { request_id: "job-1", status: "running" };
    const done = structuredClone(loaded);
    done.ai_classification = { request_id: "job-1", status: "succeeded" };
    done.sections.new[0]!.suggested_tag_names = ["history", "<b>not executable</b>"];
    const load = vi.fn().mockResolvedValueOnce(loaded).mockResolvedValue(done);
    const analysis = vi.fn().mockResolvedValueOnce({ request_id: "job-1", status: "running" })
      .mockResolvedValue({ request_id: "job-1", status: "succeeded" });
    const { review, actions } = setup({ loadImportDetail: load, loadAnalysis: analysis });
    const dialog = await review();
    const selected = dialog.querySelector<HTMLInputElement>('input[value="new-1"]')!;
    selected.click();
    dialog.querySelector<HTMLButtonElement>(".knowledge-theme-toggle")!.click();
    await vi.advanceTimersByTimeAsync(3000); await flush();
    expect(analysis).toHaveBeenCalledTimes(2);
    expect(load).toHaveBeenCalledTimes(2);
    expect(selected.checked).toBe(false); expect(selected.isConnected).toBe(true);
    expect(dialog.querySelector<HTMLButtonElement>(".knowledge-theme-toggle")!.getAttribute("aria-expanded")).toBe("true");
    expect(dialog.textContent).toContain("Suggested tags: history<b>not executable</b>");
    expect(dialog.querySelector("b")).toBeNull();
    expect(dialog.textContent).toContain("Succeeded");
    expect(actions.classifyAnki).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it.each(["close", "navigation", "tab"])("cleans polling and its request signal on %s", async (exit) => {
    vi.useFakeTimers();
    const loaded = { ...structuredClone(detail), ai_classification: { request_id: "job-1", status: "running" as const } };
    const { review, actions, life, root } = setup({ loadImportDetail: vi.fn().mockResolvedValue(loaded) });
    const dialog = await review();
    expect(actions.loadAnalysis).toHaveBeenCalledOnce();
    const requestSignal = vi.mocked(actions.loadAnalysis!).mock.calls[0]![1];
    if (exit === "close") dialog.querySelector<HTMLButtonElement>('[aria-label="Close"]')!.click();
    else if (exit === "tab") button("Library", root).click();
    else life.abort();
    expect(requestSignal.aborted).toBe(true);
    await vi.advanceTimersByTimeAsync(10000);
    expect(actions.loadAnalysis).toHaveBeenCalledOnce();
    expect(document.querySelector("dialog")).toBeNull(); expect(vi.getTimerCount()).toBe(0);
  });

  it("starts only on explicit opt-in and cancels through the supported refundable endpoint", async () => {
    const active = { request_id: "job-1", status: "running" as const };
    const cancelled = { request_id: "job-1", status: "cancelled" as const };
    const { review, actions } = setup({
      classifyAnki: vi.fn().mockResolvedValue(active),
      loadAnalysis: vi.fn().mockResolvedValueOnce(active).mockResolvedValue(cancelled),
      loadImportDetail: vi.fn().mockResolvedValueOnce(structuredClone(detail)).mockResolvedValue({ ...detail, ai_classification: cancelled }),
    });
    const dialog = await review();
    dialog.querySelector<HTMLButtonElement>(".knowledge-anki-classify")!.click(); await flush();
    expect(actions.classifyAnki).toHaveBeenCalledWith("import-1");
    expect(dialog.querySelector<HTMLButtonElement>(".knowledge-anki-classify")!.disabled).toBe(true);
    dialog.querySelector<HTMLButtonElement>(".knowledge-anki-cancel")!.click(); await flush();
    expect(actions.cancel).toHaveBeenCalledWith("job-1");
    expect(dialog.textContent).toContain("Cancelled");
    expect(dialog.textContent).toContain("refunds its reserved AI run");
    expect(dialog.querySelector<HTMLButtonElement>(".knowledge-anki-classify")!.disabled).toBe(false);
    expect(actions.decideImport).not.toHaveBeenCalled();
  });

  it("does not let an older in-flight poll overwrite accepted cancellation", async () => {
    let resolveOld!: (value: { request_id: string; status: "running" }) => void;
    const old = new Promise<{ request_id: string; status: "running" }>((done) => { resolveOld = done; });
    const cancelled = { request_id: "job-1", status: "cancelled" as const };
    const loaded = { ...structuredClone(detail), ai_classification: { request_id: "job-1", status: "running" as const } };
    const { review } = setup({ loadImportDetail: vi.fn().mockResolvedValueOnce(loaded)
      .mockResolvedValue({ ...detail, ai_classification: cancelled }),
      loadAnalysis: vi.fn().mockReturnValueOnce(old).mockResolvedValue(cancelled) });
    const dialog = await review();
    dialog.querySelector<HTMLButtonElement>(".knowledge-anki-cancel")!.click(); await flush();
    expect(dialog.querySelector(".knowledge-anki-classification [role=status]")!.textContent).toBe("Cancelled");
    resolveOld({ request_id: "job-1", status: "running" }); await flush();
    expect(dialog.querySelector(".knowledge-anki-classification [role=status]")!.textContent).toBe("Cancelled");
    expect(dialog.querySelector<HTMLButtonElement>(".knowledge-anki-classify")!.disabled).toBe(false);
  });

  it("shows durable failed/completed/cancelled status on reopen, never raw model error text", async () => {
    for (const status of ["failed", "succeeded", "cancelled"] as const) {
      const { review, actions, root, life } = setup({ loadImportDetail: vi.fn().mockResolvedValue({ ...structuredClone(detail),
        ai_classification: { request_id: "job-1", status, error: "<img src=x onerror=alert(1)> private model text" } }) });
      const dialog = await review();
      expect(dialog.textContent).not.toContain("private model text"); expect(dialog.querySelector("img")).toBeNull();
      expect(dialog.querySelector<HTMLButtonElement>(".knowledge-anki-cancel")!.hidden).toBe(true);
      expect(actions.loadAnalysis).not.toHaveBeenCalled(); expect(actions.classifyAnki).not.toHaveBeenCalled();
      if (status === "failed") expect(dialog.textContent).toContain("You can retry or save without AI");
      life.abort(); root.remove();
    }
  });

  it("treats a polling failure as unknown rather than job failure and retries without triggering AI", async () => {
    vi.useFakeTimers();
    const active = { request_id: "job-1", status: "running" as const };
    const { review, actions } = setup({ loadImportDetail: vi.fn().mockResolvedValue({ ...detail, ai_classification: active }),
      loadAnalysis: vi.fn().mockRejectedValueOnce(new Error("secret server response")).mockResolvedValue(active) });
    const dialog = await review();
    expect(dialog.textContent).toContain("Unable to refresh tagging status");
    expect(dialog.textContent).not.toContain("secret server response");
    await vi.advanceTimersByTimeAsync(3000);
    expect(actions.loadAnalysis).toHaveBeenCalledTimes(2); expect(actions.classifyAnki).not.toHaveBeenCalled();
  });
});
