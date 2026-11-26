import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiClient } from "../api/client";
import { I18n } from "../i18n";
import { renderAdminAi } from "./admin-ai";

const SETTINGS_PATH = "/api/miniapp/admin/ai/settings";
const PROVIDER_PATH = "/api/miniapp/admin/ai/provider";
const PLAYERS_PATH = "/api/miniapp/admin/ai/players";
const TIER_PATH = "/api/miniapp/admin/ai/tier";
const RESET_PATH = "/api/miniapp/admin/ai/reset";

const settings = {
  version: 5,
  dissection_enabled: false,
  best_buzz_enabled: true,
  anki_import_enabled: true,
  anki_import_limit: 1000,
  anki_tagging_enabled: false,
  free: { dissection: 0, best_buzz: null, anki_tagging: 0 },
  premium: { dissection: 24, best_buzz: null, anki_tagging: null },
  reset_period: "day",
  reset_at: "2026-05-04T00:00:00Z",
  quota_generation: 3,
};
const provider = {
  provider: "openai",
  model: "gpt-test",
  configured: true,
  state: "responding",
  verified_at: "2026-05-03T12:00:00Z",
};

const reply = (data: unknown, status = 200): Response => new Response(JSON.stringify(data), {
  status, headers: { "Content-Type": "application/json" },
});

interface Call { path: string; method: string; body: Record<string, unknown> | null; url: string }

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((settled) => { resolve = settled; });
  return { promise, resolve };
}

function setup(handlers: Record<string, (call: Call) => Response | Promise<Response>> = {}, locale: "en" | "ru" = "en") {
  const controller = new AbortController();
  const calls: Call[] = [];
  const fetcher = vi.fn<typeof fetch>(async (url, options) => {
    const path = new URL(String(url), "https://app.local").pathname;
    const call: Call = {
      path, method: options?.method ?? "GET",
      body: options?.body ? JSON.parse(String(options.body)) : null, url: String(url),
    };
    calls.push(call);
    if (path === "/api/miniapp/session") return reply({
      csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en",
    });
    const handler = handlers[`${call.method} ${path}`];
    if (handler) return handler(call);
    throw new Error(`Unexpected ${call.method} ${url}`);
  });
  const api = new ApiClient("signed", fetcher);
  const actions = { reload: vi.fn(), confirm: vi.fn(() => true), message: vi.fn(),
    feedback: { notifySuccess: vi.fn(), notifyError: vi.fn() } };
  const navigate = vi.fn();
  const root = renderAdminAi(api, new I18n(locale), controller.signal, navigate, actions);
  const view = { controller, calls, fetcher, actions, navigate, root };
  const save = (): void => root.querySelector<HTMLFormElement>("form")!.requestSubmit();
  const button = (text: string): HTMLButtonElement =>
    [...root.querySelectorAll("button")].find((item) => item.textContent === text)!;
  const quota = (label: string): { number: HTMLInputElement; unlimited: HTMLInputElement } => {
    const row = [...root.querySelectorAll<HTMLDivElement>(".admin-ai-quota")]
      .find((item) => item.textContent!.includes(label))!;
    return {
      number: row.querySelector<HTMLInputElement>("input[type=number]")!,
      unlimited: row.querySelector<HTMLInputElement>("input[type=checkbox]")!,
    };
  };
  return { ...view, save, button, quota };
}

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  document.body.replaceChildren();
});

describe("admin AI functionality tab", () => {
  it("renders server settings once on open, distinguishing zero from Unlimited, without writes", async () => {
    const view = setup({
      [`GET ${SETTINGS_PATH}`]: () => reply(settings),
      [`GET ${PROVIDER_PATH}`]: () => reply(provider),
    });
    await vi.waitFor(() => expect(view.root.textContent).toContain("Quota generation: 3"));
    expect(view.quota("Dissection · Free").number.value).toBe("0");
    expect(view.quota("Dissection · Free").unlimited.checked).toBe(false);
    expect(view.quota("Best buzz · Free").unlimited.checked).toBe(true);
    expect(view.quota("Dissection · Premium").number.value).toBe("24");
    expect(view.root.querySelector<HTMLSelectElement>("select")!.value).toBe("day");
    expect(view.root.textContent).toContain("openai · gpt-test");
    expect(view.root.textContent).toContain("Responding");
    expect(view.root.textContent).toContain("Quota reset period");
    // Disabled policies stay disabled until an administrator saves.
    expect([...view.root.querySelectorAll<HTMLInputElement>("input[type=checkbox]")].some((input) => input.checked)).toBe(true);
    const posts = view.calls.filter((call) => call.method === "POST" && call.path !== "/api/miniapp/session");
    expect(posts).toEqual([]);
    expect(view.actions.feedback.notifySuccess).not.toHaveBeenCalled();
    // GET-only provider observation: exactly one provider read, no check call.
    expect(view.calls.filter((call) => call.path === PROVIDER_PATH)).toHaveLength(1);
  });

  it("saves the full editable replacement with expected_version and applies the returned settings", async () => {
    const view = setup({
      [`GET ${SETTINGS_PATH}`]: () => reply(settings),
      [`GET ${PROVIDER_PATH}`]: () => reply(provider),
      [`POST ${SETTINGS_PATH}`]: (call) => reply({ ...settings, ...call.body as object, version: 6, quota_generation: 3 }),
    });
    await vi.waitFor(() => expect(view.root.textContent).toContain("Quota generation: 3"));
    const dissection = [...view.root.querySelectorAll<HTMLInputElement>("input[type=checkbox]")]
      .find((input) => input.getAttribute("aria-label") === "Dissection enabled")!;
    dissection.checked = true;
    view.quota("Dissection · Free").number.value = "10";
    const premiumBuzz = view.quota("Best buzz · Premium");
    premiumBuzz.unlimited.checked = false;
    premiumBuzz.unlimited.dispatchEvent(new Event("change"));
    premiumBuzz.number.value = "7";
    view.root.querySelector<HTMLSelectElement>("select")!.value = "week";
    view.save();
    await vi.waitFor(() => expect(view.actions.message).toHaveBeenCalled());
    const post = view.calls.find((call) => call.method === "POST" && call.path === SETTINGS_PATH)!;
    expect(post.body).toEqual({
      dissection_enabled: true,
      best_buzz_enabled: true,
      anki_import_enabled: true,
      anki_import_limit: 1000,
      anki_tagging_enabled: false,
      free: { dissection: 10, best_buzz: null, anki_tagging: 0 },
      premium: { dissection: 24, best_buzz: 7, anki_tagging: null },
      reset_period: "week",
      expected_version: 5,
    });
    expect(view.root.textContent).toContain("Quota generation: 3");
    expect(view.actions.message).toHaveBeenCalledWith("Management", ["AI settings saved."]);
    expect(view.actions.feedback.notifySuccess).toHaveBeenCalledOnce();
  });

  it.each([
    ["Dissection · Free", "free", "dissection"],
    ["Best buzz · Free", "free", "best_buzz"],
    ["Dissection · Premium", "premium", "dissection"],
    ["Best buzz · Premium", "premium", "best_buzz"],
    ["Anki tagging · Free (runs)", "free", "anki_tagging"],
    ["Anki tagging · Premium (runs)", "premium", "anki_tagging"],
  ] as const)("requires a bounded value for %s while allowing zero and Unlimited", async (label, tier, feature) => {
    const view = setup({
      [`GET ${SETTINGS_PATH}`]: () => reply(settings),
      [`GET ${PROVIDER_PATH}`]: () => reply(provider),
      [`POST ${SETTINGS_PATH}`]: (call) => reply({ ...settings, ...call.body as object, version: 6 }),
    });
    await vi.waitFor(() => expect(view.root.textContent).toContain("Quota generation: 3"));
    const field = view.quota(label);
    const form = view.root.querySelector<HTMLFormElement>("form")!;
    const submit = vi.fn();
    form.addEventListener("submit", submit);
    field.unlimited.checked = false;
    field.unlimited.dispatchEvent(new Event("change"));
    field.number.value = "";
    expect(field.number.validity.valueMissing).toBe(true);
    expect(form.checkValidity()).toBe(false);
    view.save();
    expect(submit).not.toHaveBeenCalled();
    expect(view.calls.filter((call) => call.path === SETTINGS_PATH && call.method === "POST")).toHaveLength(0);

    field.number.value = "0";
    expect(form.checkValidity()).toBe(true);
    view.save();
    await vi.waitFor(() => expect(view.button("Save").disabled).toBe(false));
    const zeroPost = view.calls.find((call) => call.path === SETTINGS_PATH && call.method === "POST")!;
    expect(zeroPost.body?.[tier]).toMatchObject({ [feature]: 0 });

    field.number.value = "";
    field.unlimited.checked = true;
    field.unlimited.dispatchEvent(new Event("change"));
    expect(field.number.disabled).toBe(true);
    expect(form.checkValidity()).toBe(true);
    view.save();
    await vi.waitFor(() => expect(view.button("Save").disabled).toBe(false));
    const posts = view.calls.filter((call) => call.path === SETTINGS_PATH && call.method === "POST");
    expect(posts).toHaveLength(2);
    expect(posts[1]!.body?.[tier]).toMatchObject({ [feature]: null });

    field.unlimited.checked = false;
    field.unlimited.dispatchEvent(new Event("change"));
    expect(field.number.disabled).toBe(false);
    expect(form.checkValidity()).toBe(false);
    view.save();
    expect(submit).toHaveBeenCalledTimes(2);
    expect(view.calls.filter((call) => call.path === SETTINGS_PATH && call.method === "POST")).toHaveLength(2);
  });

  it("saves plain-import and optional tagging policy independently, with integer zero or Unlimited", async () => {
    const view = setup({
      [`GET ${SETTINGS_PATH}`]: () => reply(settings),
      [`GET ${PROVIDER_PATH}`]: () => reply(provider),
      [`POST ${SETTINGS_PATH}`]: (call) => reply({ ...settings, ...call.body as object, version: 6 }),
    });
    await vi.waitFor(() => expect(view.root.textContent).toContain("Quota generation: 3"));
    const field = view.quota("Anki import · newly approved facts");
    const form = view.root.querySelector<HTMLFormElement>("form")!;
    for (const value of ["", "-1", "1.5", "2147483648"]) {
      field.number.value = value;
      expect(form.checkValidity()).toBe(false);
      view.save();
    }
    expect(view.calls.filter((call) => call.path === SETTINGS_PATH && call.method === "POST")).toHaveLength(0);
    field.number.value = "0";
    view.root.querySelector<HTMLInputElement>('[aria-label="Plain Anki import enabled (all tiers)"]')!.checked = false;
    view.root.querySelector<HTMLInputElement>('[aria-label="Optional Anki AI tagging enabled"]')!.checked = true;
    view.save();
    await vi.waitFor(() => expect(view.button("Save").disabled).toBe(false));
    expect(view.calls.find((call) => call.path === SETTINGS_PATH && call.method === "POST")!.body)
      .toMatchObject({ anki_import_enabled: false, anki_import_limit: 0, anki_tagging_enabled: true });
    field.unlimited.checked = true;
    field.unlimited.dispatchEvent(new Event("change"));
    field.number.value = "";
    expect(form.checkValidity()).toBe(true);
    view.save();
    await vi.waitFor(() => expect(view.button("Save").disabled).toBe(false));
    expect(view.calls.filter((call) => call.path === SETTINGS_PATH && call.method === "POST").at(-1)!.body)
      .toMatchObject({ anki_import_limit: null, expected_version: 6 });
    expect(view.root.textContent).toContain("Reset all AI quotas does NOT reset this separate plain-import counter");
    expect(view.root.textContent).toContain("NO AI denies tagging, not ordinary imports");
  });

  it("shows a reload prompt on a stale save instead of overwriting the form", async () => {
    const view = setup({
      [`GET ${SETTINGS_PATH}`]: () => reply(settings),
      [`GET ${PROVIDER_PATH}`]: () => reply(provider),
      [`POST ${SETTINGS_PATH}`]: () => reply({ error: { code: "stale_write" } }, 409),
    });
    await vi.waitFor(() => expect(view.root.textContent).toContain("Quota generation: 3"));
    view.quota("Dissection · Premium").number.value = "30";
    view.quota("Anki import · newly approved facts").number.value = "456";
    view.quota("Anki tagging · Free (runs)").number.value = "9";
    view.save();
    await vi.waitFor(() => expect(document.querySelector("dialog")?.textContent).toContain("Settings changed"));
    expect(document.querySelector("dialog")!.textContent).toContain("unsaved edits will be lost");
    expect(view.actions.feedback.notifySuccess).not.toHaveBeenCalled();
    expect(view.actions.feedback.notifyError).toHaveBeenCalledOnce();
    // The unsaved draft is preserved, not blindly overwritten by the stale server data.
    expect(view.quota("Dissection · Premium").number.value).toBe("30");
    expect(view.quota("Anki import · newly approved facts").number.value).toBe("456");
    expect(view.quota("Anki tagging · Free (runs)").number.value).toBe("9");
    document.querySelector<HTMLButtonElement>("dialog .primary-button")!.click();
    expect(view.actions.reload).toHaveBeenCalledOnce();
  });

  it.each([
    ["unknown", "Not verified yet"],
    ["stale", "No recent response"],
    ["unconfigured", "Unconfigured"],
  ])("renders passive provider state %s without offering a probe", async (state, label) => {
    const view = setup({
      [`GET ${SETTINGS_PATH}`]: () => reply(settings),
      [`GET ${PROVIDER_PATH}`]: () => reply({ ...provider, state }),
    });
    await vi.waitFor(() => expect(view.root.textContent).toContain("openai · gpt-test"));
    expect(view.root.querySelector(".admin-ai-provider")!.textContent).toContain(label);
    expect(view.root.querySelector(".admin-ai-provider button")).toBeNull();
    expect(view.calls.filter((call) => call.method !== "GET" && call.path !== "/api/miniapp/session")).toEqual([]);
  });

  it.each(["reset", "save"])("preserves the entire settings draft during %s and updates metadata", async (operation) => {
    const pending = deferred<Response>();
    let submitted = 0;
    const view = setup({
      [`GET ${SETTINGS_PATH}`]: () => reply(settings),
      [`GET ${PROVIDER_PATH}`]: () => reply(provider),
      [`POST ${SETTINGS_PATH}`]: () => { ++submitted; return pending.promise; },
      [`POST ${RESET_PATH}`]: () => { ++submitted; return pending.promise; },
    });
    await vi.waitFor(() => expect(view.root.textContent).toContain("Quota generation: 3"));
    const dissection = view.root.querySelector<HTMLInputElement>('[aria-label="Dissection enabled"]')!;
    const bestBuzz = view.root.querySelector<HTMLInputElement>('[aria-label="Best buzz enabled"]')!;
    const period = view.root.querySelector<HTMLSelectElement>("select")!;
    dissection.checked = true;
    bestBuzz.checked = false;
    period.value = "week";
    for (const label of ["Dissection · Free", "Best buzz · Free", "Dissection · Premium", "Best buzz · Premium",
      "Anki tagging · Free (runs)", "Anki tagging · Premium (runs)", "Anki import · newly approved facts"]) {
      const field = view.quota(label);
      field.unlimited.checked = false;
      field.unlimited.dispatchEvent(new Event("change"));
      field.number.value = "11";
    }
    if (operation === "reset") view.button("Reset all AI quotas").click();
    else view.save();
    await vi.waitFor(() => expect(submitted).toBe(1));
    expect(view.button("Save").disabled).toBe(true);
    expect(view.button("Reset all AI quotas").disabled).toBe(true);
    view.quota("Dissection · Free").number.value = "12";
    view.quota("Best buzz · Premium").unlimited.checked = true;
    view.quota("Best buzz · Premium").unlimited.dispatchEvent(new Event("change"));
    pending.resolve(reply({ ...settings, version: 6, quota_generation: 4 }));
    await vi.waitFor(() => expect(view.root.textContent).toContain("Quota generation: 4"));
    expect(dissection.checked).toBe(true);
    expect(bestBuzz.checked).toBe(false);
    expect(period.value).toBe("week");
    expect(view.quota("Dissection · Free").number.value).toBe("12");
    expect(view.quota("Best buzz · Free").number.value).toBe("11");
    expect(view.quota("Best buzz · Free").unlimited.checked).toBe(false);
    expect(view.quota("Dissection · Premium").number.value).toBe("11");
    expect(view.quota("Best buzz · Premium").unlimited.checked).toBe(true);
    await vi.waitFor(() => expect(view.button("Save").disabled).toBe(false));
    view.save();
    await vi.waitFor(() => expect(view.calls.filter((call) => call.path === SETTINGS_PATH && call.method === "POST").at(-1)?.body).toEqual({
      dissection_enabled: true, best_buzz_enabled: false,
      anki_import_enabled: true, anki_import_limit: 11, anki_tagging_enabled: false,
      free: { dissection: 12, best_buzz: 11, anki_tagging: 11 },
      premium: { dissection: 11, best_buzz: null, anki_tagging: 11 },
      reset_period: "week", expected_version: 6,
    }));
  });

  it.each([
    ["en", "Next reset (UTC): May 4, 2026, 12:00 AM"],
    ["ru", "Следующий сброс (UTC): 4 мая 2026 г., 00:00"],
  ] as const)("withholds unsaved reset metadata and displays saved UTC metadata for %s", async (locale, expected) => {
    const i18n = new I18n(locale);
    const inherited = { ...settings, version: 6, reset_at: null };
    const view = setup({
      [`GET ${SETTINGS_PATH}`]: () => reply(inherited),
      [`GET ${PROVIDER_PATH}`]: () => reply(provider),
      [`POST ${RESET_PATH}`]: () => reply({ ...inherited, version: 7, quota_generation: 4 }),
      [`POST ${SETTINGS_PATH}`]: () => reply({ ...settings, version: 8, quota_generation: 4 }),
    }, locale);
    const metadata = view.root.querySelector("form [role=status]")!;
    await vi.waitFor(() => expect(metadata.textContent).toBe(i18n.t("admin_ai.generation", { count: 3 })));
    view.button(i18n.t("admin_ai.reset_all")).click();
    await vi.waitFor(() => expect(metadata.textContent).toBe(i18n.t("admin_ai.generation", { count: 4 })));
    await vi.waitFor(() => expect(view.button(i18n.t("admin_ai.save")).disabled).toBe(false));
    view.save();
    await vi.waitFor(() => expect(metadata.textContent).toContain(expected));
    const post = view.calls.find((call) => call.method === "POST" && call.path === SETTINGS_PATH)!;
    expect(post.body?.expected_version).toBe(7);
  });

  it("resets all AI quotas only after explicit confirmation and reflects the new generation", async () => {
    const pending = deferred<Response>();
    let released = false;
    const view = setup({
      [`GET ${SETTINGS_PATH}`]: () => reply(settings),
      [`GET ${PROVIDER_PATH}`]: () => reply(provider),
      [`POST ${RESET_PATH}`]: () => {
        if (released) throw new Error("duplicate reset dispatch");
        released = true;
        return pending.promise;
      },
    });
    await vi.waitFor(() => expect(view.root.textContent).toContain("Quota generation: 3"));
    view.actions.confirm.mockReturnValueOnce(false);
    view.button("Reset all AI quotas").click();
    expect(view.calls.filter((call) => call.path === RESET_PATH)).toHaveLength(0);
    expect(view.actions.confirm).toHaveBeenCalledWith(
      expect.stringContaining("dissection, Best buzz, common knowledge"));
    view.button("Reset all AI quotas").click();
    // Duplicate dispatch is prevented while the reset is outstanding.
    view.button("Reset all AI quotas").click();
    await vi.waitFor(() => expect(view.calls.filter((call) => call.path === RESET_PATH)).toHaveLength(1));
    pending.resolve(reply({ ...settings, version: 6, quota_generation: 4 }));
    await vi.waitFor(() => expect(view.root.textContent).toContain("Quota generation: 4"));
    expect(view.actions.message).toHaveBeenCalledWith("Management", ["Quotas reset. Generation: 4"]);
    const post = view.calls.find((call) => call.path === RESET_PATH)!;
    expect(post.body).toEqual({ confirm: true, expected_version: 5 });
  });

  it("searches players only past the minimum length, debounced and bounded", async () => {
    const view = setup({
      [`GET ${SETTINGS_PATH}`]: () => reply(settings),
      [`GET ${PROVIDER_PATH}`]: () => reply(provider),
      [`GET ${PLAYERS_PATH}`]: () => reply({
        items: [{ id: "11111111-1111-1111-1111-111111111111", name: "Alpha", tier: "free" }],
        limit: 20,
      }),
    });
    await vi.waitFor(() => expect(view.root.textContent).toContain("Quota generation: 3"));
    const settle = (): Promise<void> => new Promise((resolve) => setTimeout(resolve, 300));
    const search = view.root.querySelector<HTMLInputElement>("input[type=search]")!;
    search.value = "a";
    search.dispatchEvent(new Event("input"));
    await settle();
    expect(view.calls.filter((call) => call.path === PLAYERS_PATH)).toHaveLength(0);
    expect(view.root.textContent).toContain("Enter at least 2 characters.");
    search.value = "al";
    search.dispatchEvent(new Event("input"));
    await settle();
    expect(view.calls.filter((call) => call.path === PLAYERS_PATH)).toHaveLength(1);
    expect(view.calls.find((call) => call.path === PLAYERS_PATH)!.url).toContain("search=al&limit=20");
    expect(view.root.textContent).toContain("Alpha");
    expect(view.root.textContent).toContain("11111111-1111-1111-1111-111111111111");
  });

  it("applies a manual tier change to the matching player only", async () => {
    const view = setup({
      [`GET ${SETTINGS_PATH}`]: () => reply(settings),
      [`GET ${PROVIDER_PATH}`]: () => reply(provider),
      [`GET ${PLAYERS_PATH}`]: () => reply({
        items: [
          { id: "11111111-1111-1111-1111-111111111111", name: "Alpha", tier: "free" },
          { id: "22222222-2222-2222-2222-222222222222", name: "Beta", tier: "no_ai" },
        ],
        limit: 20,
      }),
      [`POST ${TIER_PATH}`]: (call) => reply({ id: (call.body as { player_id: string }).player_id, tier: "premium" }),
    });
    await vi.waitFor(() => expect(view.root.textContent).toContain("Quota generation: 3"));
    const search = view.root.querySelector<HTMLInputElement>("input[type=search]")!;
    search.value = "al";
    search.dispatchEvent(new Event("input"));
    await vi.waitFor(() => expect(view.root.textContent).toContain("Alpha"));
    const rows = [...view.root.querySelectorAll<HTMLLIElement>("[data-player-id]")];
    const select = rows[1]!.querySelector<HTMLSelectElement>("select")!;
    select.value = "premium";
    rows[1]!.querySelector<HTMLButtonElement>("button")!.click();
    await vi.waitFor(() => expect(view.calls.some((call) => call.path === TIER_PATH)));
    const post = view.calls.find((call) => call.path === TIER_PATH)!;
    expect(post.body).toEqual({ player_id: "22222222-2222-2222-2222-222222222222", tier: "premium" });
    await vi.waitFor(() => expect(rows[1]!.querySelector<HTMLSelectElement>("select")!.value).toBe("premium"));
    expect(rows[0]!.querySelector<HTMLSelectElement>("select")!.value).toBe("free");
  });

  it("never lands a late tier response on a player replaced by a newer search", async () => {
    const tierReply = deferred<Response>();
    let searched = 0;
    const view = setup({
      [`GET ${SETTINGS_PATH}`]: () => reply(settings),
      [`GET ${PROVIDER_PATH}`]: () => reply(provider),
      [`GET ${PLAYERS_PATH}`]: () => {
        ++searched;
        return searched === 1 ? reply({
          items: [{ id: "11111111-1111-1111-1111-111111111111", name: "Alpha", tier: "free" }],
          limit: 20,
        }) : reply({
          items: [{ id: "22222222-2222-2222-2222-222222222222", name: "Beta", tier: "no_ai" }],
          limit: 20,
        });
      },
      [`POST ${TIER_PATH}`]: () => tierReply.promise,
    });
    await vi.waitFor(() => expect(view.root.textContent).toContain("Quota generation: 3"));
    const search = view.root.querySelector<HTMLInputElement>("input[type=search]")!;
    search.value = "al";
    search.dispatchEvent(new Event("input"));
    await vi.waitFor(() => expect(view.root.textContent).toContain("Alpha"));
    const alphaRow = view.root.querySelector<HTMLLIElement>("[data-player-id]")!;
    alphaRow.querySelector<HTMLSelectElement>("select")!.value = "premium";
    alphaRow.querySelector<HTMLButtonElement>("button")!.click();
    // A new search replaces the row while the tier request is outstanding.
    search.value = "beta";
    search.dispatchEvent(new Event("input"));
    await new Promise((resolve) => setTimeout(resolve, 300));
    expect(view.root.textContent).toContain("Beta");
    expect(view.root.textContent).not.toContain("Alpha");
    tierReply.resolve(reply({ id: "11111111-1111-1111-1111-111111111111", tier: "premium" }));
    await new Promise((resolve) => setTimeout(resolve, 0));
    // The stale response is dropped: the visible player keeps its server tier.
    expect(view.root.querySelector<HTMLLIElement>("[data-player-id]")!
      .querySelector<HTMLSelectElement>("select")!.value).toBe("no_ai");
    expect(view.actions.message).not.toHaveBeenCalled();
  });
});
