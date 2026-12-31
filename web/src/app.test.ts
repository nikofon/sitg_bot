import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiClient } from "./api/client";
import { MiniAppShell } from "./app";
import type { MiniAppPlatform } from "./platform/telegram";
import { Router } from "./routing/router";
import { I18n } from "./i18n";
import type { MessageKey } from "./i18n/en";

const timingNames = [
  "ready_delay", "message_delay", "game_start_to_first_theme_delay",
  "theme_to_first_question_delay", "theme_author_to_commentary_delay",
  "theme_commentary_to_question_delay", "question_cost_announcement_delay",
  "question_token_delay", "buzz_timer_countdown_delay", "buzz_timeout", "answer_timeout",
  "between_questions_delay", "last_question_to_theme_complete_delay",
  "theme_complete_to_scoreboard_delay", "between_themes_delay",
];

const timingDescriptors = timingNames.map((name) => ({
  name, value: 1, value_type: "number", options: [],
  description_key: `ruleset.si.${name}.description`,
}));

function expectTimingControls(root: HTMLElement, locale: "en" | "ru"): void {
  const i18n = new I18n(locale);
  for (const name of timingNames) {
    const control = root.querySelector<HTMLInputElement>(`[name="setting:${name}"]`)!;
    expect(control).not.toBeNull();
    expect(control.type).toBe("number");
    expect(control.step).toBe("any");
    expect(control.closest(".descriptor-category-group")?.querySelector("h3")?.textContent)
      .toBe(i18n.t(name === "question_token_delay"
        ? "settings.category.question_appearance" : "settings.category.timings"));
    const label = i18n.t(`setting.${name}.label` as MessageKey);
    const description = i18n.t(`ruleset.si.${name}.description` as MessageKey);
    expect(label).toBeTruthy();
    expect(description).toBeTruthy();
    const panel = control.closest(".descriptor-panel")!;
    expect(panel.querySelector("h3")?.textContent).toBe(label);
    expect(panel.querySelector(".field-help")?.textContent).toBe(description);
    expect(panel.querySelector(".setting-demo")).not.toBeNull();
  }
}

function response(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

class FakePlatform implements MiniAppPlatform {
  readonly initData = "signed-init-data";
  readonly isTelegram = true;
  initialize = vi.fn();
  destroy = vi.fn();
  setBackHandler = vi.fn();
  setMainAction = vi.fn();
  notifySuccess = vi.fn();
  notifyError = vi.fn();
  returnToBot = vi.fn();
}

describe("MiniAppShell", () => {
  let shell: MiniAppShell | undefined;

  afterEach(() => {
    shell?.stop();
    shell = undefined;
    document.body.replaceChildren();
    sessionStorage.clear();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  const lobby = {
    kind: "lobby", state: "ready", id: "lobby-id", version: 7,
    tournament_id: "cup-id", tournament_name: "Autumn Cup", invitation_code: "invite-code",
    status: "assembling", max_players: 4, expires_at: "2099-01-01", searching: false,
    hybrid_matchmaking_available: false, settings: { theme_count: 3, ready_delay: 1 },
    selected_packets: [{ packet_id: "selected", name: "Selected packet", year: 2020, published_at: "2024-12-31T23:00:00Z", lead_author: "Anna", authors: ["Anna", "Boris"], fresh_play_unit_count: 2, total_play_unit_count: 5, playable_for_all: true, blocked: false }],
    packet_suggestions: [{ packet_id: "discoverable", name: "Discoverable packet", year: 2022, published_at: "2025-01-01T00:00:00Z", lead_author: "Carol", authors: ["Carol", "Dmitry"], fresh_play_unit_count: 4, total_play_unit_count: 6, playable_for_all: false, blocked: false }],
    members: [{ player_id: "alice", display_name: "Alice <b>", role: "player", ready: true }],
    viewer: { display_name: "Alice <b>", role: "player", ready: true },
    validation_violations: [{ code: "insufficient_fresh_content" }], available_actions: ["settings_update", "packet_select", "packet_remove", "unready", "invite"],
    mutable_parameters: ["theme_count"], poll_after_seconds: 5, last_event_sequence: 1,
    packet_catalogue_revision: 0,
    setting_descriptors: [
      { name: "theme_count", value: 3, value_type: "integer", description_key: "setting.theme_count.description", options: [] },
      { name: "ready_delay", value: 1, value_type: "number", description_key: "setting.ready_delay.description", options: [] },
    ],
  };

  function lobbyShell(section: string, overrides: Record<string, unknown> = {}, locale: "en" | "ru" = "en") {
    window.history.replaceState({}, "", `/lobbies/ref?section=${section}`);
    const resource = structuredClone(lobby);
    Object.assign(resource, structuredClone(overrides));
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url, options) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale });
      if (String(url).endsWith("/packet-select")) {
        const { packet_id } = JSON.parse(String(options?.body));
        resource.selected_packets.push(resource.packet_suggestions.find((packet) => packet.packet_id === packet_id)!);
        resource.version += 1;
        resource.last_event_sequence += 1;
        return response({ selected: true });
      }
      if (String(url).endsWith("/packet-remove")) {
        const { packet_id } = JSON.parse(String(options?.body));
        resource.selected_packets = resource.selected_packets.filter((packet) => packet.packet_id !== packet_id);
        resource.version += 1;
        resource.last_event_sequence += 1;
        return response({ removed: true });
      }
      if (String(url).includes("/events?")) {
        const after = Number(new URL(String(url), window.location.origin).searchParams.get("after"));
        return response({ items: resource.last_event_sequence > after ? [{ sequence: resource.last_event_sequence }] : [] });
      }
      if (String(url).includes("/packets?")) {
        const id = new URL(String(url), window.location.origin).searchParams.get("packet_id");
        const items = [...resource.selected_packets, ...resource.packet_suggestions];
        return response({ items: id ? items.filter((packet) => packet.packet_id === id) : items, next_cursor: null });
      }
      if (String(url).endsWith("/block")) {
        const id = String(url).split("/").at(-2);
        const packet = [...resource.selected_packets, ...resource.packet_suggestions].find((item) => item.packet_id === id)!;
        packet.blocked = true;
        packet.fresh_play_unit_count = 0;
        return response({ blocked: true });
      }
      return response({ locale, authorization: { allowed: true },
        resource: { ...resource, packet_suggestions: [] } });
    });
    const root = document.createElement("div");
    document.body.append(root);
    const router = new Router();
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), router, new FakePlatform(), false);
    shell.start();
    return { root, fetcher, resource, router };
  }

  function libraryShell(command: "view" | "download", confirm: boolean) {
    window.history.replaceState({}, "", command === "view" ? "/library/version" : "/library");
    vi.spyOn(window, "confirm").mockReturnValue(confirm);
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url, options) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" });
      if (String(url).endsWith(`/${command}`)) {
        const body = JSON.parse(String(options?.body));
        if (!body.confirm) return response({ confirmation_required: true, fresh_unit_count: 1 });
        return response(command === "download" ? { confirmation_required: false, queued: true } : {
          confirmation_required: false, name: "Packet", pages: [{ title: "Theme", author: "Writer", questions: [{
            value: 10, text: "Protected question", answer: "Protected answer", accepted_answers: [], commentary: "", author: "", form: "", source: "",
          }] }],
        });
      }
      return response({ locale: "en", authorization: { allowed: true }, resource: {
        kind: "library", state: "ready", items: [{ packet_id: "packet", version_id: "version", name: "Packet", year: 2020, published_at: "2026-01-01", lead_author: "Writer", authors: [], fresh_play_unit_count: 2, total_play_unit_count: 4, tournaments: [] }],
      } });
    });
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);
    shell.start();
    return { root, fetcher };
  }

  it.each(["create", "update", "link", "unlink", "merge"] as const)(
    "submits private tester management %s using the existing forms and mutation client", async (command) => {
      window.history.replaceState({}, "", "/admin/management?section=testers");
      const primary = "11111111-1111-1111-1111-111111111111";
      const secondary = "22222222-2222-2222-2222-222222222222";
      const player = "33333333-3333-3333-3333-333333333333";
      const resource = { kind: "admin_management", state: "ready", section: "testers", items: [
        { id: primary, display_name: "Namesake", version: "a".repeat(64), packet_count: 1,
          packets: [{ id: "v1", name: "First tested packet" }],
          players: [{ id: player, public_nickname: "Alice" }] },
        { id: secondary, display_name: "Namesake", version: "b".repeat(64), packet_count: 1,
          packets: [{ id: "v2", name: "Second tested packet" }], players: [] },
      ] };
      vi.spyOn(window, "confirm").mockReturnValue(true);
      vi.spyOn(window, "prompt").mockReturnValue(`  ${player}  `);
      const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url, options) => {
        if (String(url).endsWith("/session")) return response({
          csrf_token: "csrf-test-token", expires_at: "2099-01-01", locale: "en",
        });
        if (options?.method === "POST") return response({ saved: true });
        return response({ locale: "en", authorization: { allowed: true }, resource });
      });
      const root = document.createElement("div");
      document.body.append(root);
      shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);
      shell.start();
      await vi.waitFor(() => expect(root.querySelector("article")).not.toBeNull());
      const first = root.querySelector("article")!;
      const actionLabel = { create: "Create tester", update: "Edit tester", link: "Link",
        unlink: "Unlink: Alice", merge: "Join" }[command];
      const button = [...(command === "create" ? root : first).querySelectorAll<HTMLButtonElement>("button")]
        .find(item => item.textContent === actionLabel)!;
      button.click();
      if (command === "create" || command === "update") {
        const form = document.querySelector<HTMLFormElement>("dialog form")!;
        expect(form.textContent).toContain("save changes");
        form.querySelector<HTMLInputElement>('[name="display_name"]')!.value = " Updated tester ";
        form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
      } else if (command === "merge") {
        await vi.waitFor(() => expect(document.querySelectorAll("dialog select option")).toHaveLength(2));
        const select = document.querySelector<HTMLSelectElement>("dialog select")!;
        expect(select.options[1]!.textContent).toContain("Second tested packet");
        expect(select.options[1]!.textContent).toContain(secondary);
        expect(document.querySelector("dialog")!.textContent).not.toContain("statistics and attributions");
        select.value = secondary;
        document.querySelector("dialog form")!.dispatchEvent(new Event("submit", { cancelable: true }));
      }
      const endpoint = command === "create" ? "/api/miniapp/admin/management/testers"
        : `/api/miniapp/admin/management/testers/${primary}/${command}`;
      await vi.waitFor(() => expect(fetcher.mock.calls.some(([url, options]) =>
        String(url) === endpoint && options?.method === "POST")).toBe(true));
      const [, options] = fetcher.mock.calls.find(([url, options]) =>
        String(url) === endpoint && options?.method === "POST")!;
      const body = JSON.parse(String(options!.body));
      if (command === "create") expect(body).not.toHaveProperty("expected_version");
      if (command === "update") expect(body.expected_version).toBe("a".repeat(64));
      if (command === "link") expect(body).toEqual({ target: player });
      if (command === "unlink") expect(body).toEqual({ player_id: player, confirm: true });
      if (command === "merge") expect(body).toEqual({ merge_tester_id: secondary, confirm: true });
      expect(new Headers(options?.headers).get("X-CSRF-Token")).toBe("csrf-test-token");
      expect(new Headers(options?.headers).get("X-Idempotency-Key")).toBeTruthy();
      expect(fetcher.mock.calls.some(([url]) => String(url).includes("/authors?"))).toBe(false);
    },
  );

  it("loads the player directory and restores filters when returning from a profile", async () => {
    window.history.replaceState({}, "", "/players");
    const playerId = "11111111-1111-1111-1111-111111111111";
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async url => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01", locale: "en" });
      return response({ locale: "en", authorization: { allowed: true }, resource: {
        kind: "players", state: "ready", rulesets: [{ key: "si", name: "SI" }], ruleset_key: "si",
        items: [{ id: playerId, label: "Ada", rating: 1200, games: 3 }], total: 1, next_offset: null,
      } });
    });
    const root = document.createElement("div");
    document.body.append(root);
    const router = new Router();
    const platform = new FakePlatform();
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), router, platform, false);
    shell.start();
    await vi.waitFor(() => expect(root.querySelector("#players-search")).not.toBeNull());
    expect(root.querySelector("h1")?.textContent).toBe("Players");
    expect(platform.setBackHandler).toHaveBeenLastCalledWith(undefined);
    root.querySelector<HTMLInputElement>("#players-search")!.value = "Ada";
    root.querySelector("form")!.dispatchEvent(new Event("submit", { cancelable: true }));
    await vi.waitFor(() => expect(root.querySelector("a")).not.toBeNull());
    root.querySelector("a")!.click();
    expect(window.location.pathname).toBe(`/players/${playerId}`);
    expect(window.location.search).toBe("?ruleset=si");
    router.navigate("/players");
    await vi.waitFor(() => expect(root.querySelector<HTMLInputElement>("#players-search")?.value).toBe("Ada"));
    expect(window.location.search).toBe("?search=Ada");
    expect(fetcher.mock.calls.some(([url]) => decodeURIComponent(String(url)).endsWith("path=/players?search=Ada"))).toBe(true);
  });

  it("submits an author link request from the searchable window", async () => {
    window.history.replaceState({}, "", "/authors/link");
    const authorship = { packet_count: 1, theme_count: 2, question_count: 10,
      packet_names: ["Packet"], theme_names: ["Theme"], tournament_names: [], years: [2026] };
    let requests = [{
      request_id: "existing", player_id: "player-1", player_nickname: "Alice", status: "pending",
      author: { author_id: "a9", display_name: "Grace Hopper", authorship },
      request_note: "Old request", decision_note: null, decided_by_id: null,
      created_at: "2026-09-01T00:00:00Z", decided_at: null, cancelled_at: null,
    }];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url, options) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" });
      if (String(url).includes("/routes/resolve")) {
        return response({ locale: "en", authorization: { allowed: true },
          resource: { kind: "author_links", state: "ready", items: requests } });
      }
      if (String(url).includes("/api/miniapp/authors?query=")) {
        return response({ items: [
          { author_id: "a1", display_name: "Ada Lovelace", authorship },
        ], next_cursor: null });
      }
      if (String(url).endsWith("/api/miniapp/authors/link")) {
        const body = JSON.parse(String(options?.body));
        requests = [{
          request_id: "new", player_id: "player-1", player_nickname: "Alice", status: "pending",
          author: { author_id: body.author_id, display_name: "Ada Lovelace", authorship },
          request_note: body.note, decision_note: null, decided_by_id: null,
          created_at: "2026-09-02T00:00:00Z", decided_at: null, cancelled_at: null,
        }, ...requests];
        return response({ request_id: "new" });
      }
      return response({});
    });
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);
    shell.start();
    await vi.waitFor(() => expect(root.textContent).toContain("Grace Hopper"));
    const select = root.querySelector<HTMLSelectElement>("select")!;
    select.dispatchEvent(new Event("focus"));
    await vi.waitFor(() => expect(select.textContent).toContain("Ada Lovelace"));
    select.value = "a1";
    root.querySelector<HTMLInputElement>('[name="note"]')!.value = "I am this author";
    root.querySelector<HTMLFormElement>("form")!.requestSubmit();
    const submitted = await vi.waitFor(() => {
      const call = fetcher.mock.calls.find(([url]) => String(url) === "/api/miniapp/authors/link");
      expect(call).toBeDefined();
      return call!;
    });
    expect(JSON.parse(String(submitted[1]?.body))).toEqual({ author_id: "a1", note: "I am this author" });
    await vi.waitFor(() => expect(root.querySelectorAll("[data-request-id]")).toHaveLength(2));
    expect(root.querySelector('[data-request-id="new"] h2')?.textContent).toBe("Ada Lovelace");
  });

  it("requires confirmation before exposing a fresh packet", async () => {
    const { root, fetcher } = libraryShell("view", true);
    await vi.waitFor(() => expect(root.textContent).toContain("Protected answer"));
    const calls = fetcher.mock.calls.filter(([url]) => String(url).endsWith("/view"));
    expect(calls.map(([, options]) => JSON.parse(String(options?.body)))).toEqual([{ confirm: false }, { confirm: true }]);
    expect(window.confirm).toHaveBeenCalledWith(expect.stringContaining("prevent you from playing"));
  });

  it("returns to library without revealing content when confirmation is declined", async () => {
    const { root, fetcher } = libraryShell("view", false);
    await vi.waitFor(() => expect(root.querySelector("article button")?.textContent).toBe("View"));
    expect(root.textContent).not.toContain("Protected answer");
    expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/view"))).toHaveLength(1);
  });

  it("confirms a fresh download and reports that Telegram delivery is queued", async () => {
    const { root, fetcher } = libraryShell("download", true);
    await vi.waitFor(() => expect(root.querySelectorAll("article button")).toHaveLength(2));
    root.querySelectorAll<HTMLButtonElement>("article button")[1]!.click();
    await vi.waitFor(() => expect(document.body.textContent).toContain("queued for delivery in Telegram"));
    const calls = fetcher.mock.calls.filter(([url]) => String(url).endsWith("/download"));
    expect(calls.map(([, options]) => JSON.parse(String(options?.body)))).toEqual([{ confirm: false }, { confirm: true }]);
    expect(root.textContent).not.toContain("Protected answer");
  });

  it("opens the packet picker and submits a discoverable packet with the lobby version", async () => {
    const { root, fetcher } = lobbyShell("packets");
    await vi.waitFor(() => expect(root.textContent).toContain("Discoverable packet"));
    expect(root.querySelector('input[name="username"]')).toBeNull();
    const button = root.querySelector<HTMLButtonElement>('[data-packet-id="discoverable"] button');
    button?.click();
    await vi.waitFor(() => expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/packet-select"))).toBe(true));
    const call = fetcher.mock.calls.find(([url]) => String(url).endsWith("/packet-select"));
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ expected_version: 7, packet_id: "discoverable", include_snapshot: false });
    await vi.waitFor(() => expect(root.querySelector('[data-packet-id="discoverable"] button')?.textContent).toBe("Remove"));
    expect(root.querySelectorAll('[data-packet-id="discoverable"]')).toHaveLength(1);
    root.querySelector<HTMLButtonElement>('[data-packet-id="discoverable"] button')?.click();
    await vi.waitFor(() => expect(root.querySelector('[data-packet-id="discoverable"] button')?.textContent).toBe("Add packet"));
    const remove = fetcher.mock.calls.find(([url]) => String(url).endsWith("/packet-remove"));
    expect(JSON.parse(String(remove?.[1]?.body))).toEqual({ expected_version: 8, packet_id: "discoverable", include_snapshot: false });
    expect(fetcher.mock.calls.filter(([url]) => String(url).includes("/packets?"))).toHaveLength(1);
    expect(fetcher.mock.calls.filter(([url]) => String(url).includes("/routes/resolve"))).toHaveLength(3);
  });

  it.each(["selected", "discoverable"])("blocks %s in place and refreshes only a selected summary", async (id) => {
    const { root, fetcher } = lobbyShell("packets");
    await vi.waitFor(() => expect(root.querySelectorAll("article")).toHaveLength(2));
    const main = root.querySelector("main");
    const card = root.querySelector(`[data-packet-id="${id}"]`)!;
    const other = root.querySelector(`[data-packet-id="${id === "selected" ? "discoverable" : "selected"}"]`);
    const button = Array.from(card.querySelectorAll<HTMLButtonElement>("button")).find((item) => item.textContent === "Block")!;
    button.focus();
    button.click();
    await vi.waitFor(() => expect(button.textContent).toBe("Unblock"));
    expect(root.querySelector("main")).toBe(main);
    expect(root.querySelector(`[data-packet-id="${id}"]`)).toBe(card);
    expect(document.activeElement).toBe(button);
    expect(other?.isConnected).toBe(true);
    expect(fetcher.mock.calls.filter(([url]) => String(url).includes("/routes/resolve")))
      .toHaveLength(id === "selected" ? 2 : 1);
    expect(fetcher.mock.calls.some(([url]) => String(url).endsWith(`?limit=1&packet_id=${id}`))).toBe(true);
  });

  it("keeps the packet list, filters, sort and focused button mounted after actions and reconciliation", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { root, fetcher } = lobbyShell("packets");
    await vi.advanceTimersByTimeAsync(0);
    const main = root.querySelector("main");
    const card = root.querySelector('[data-packet-id="discoverable"]')!;
    const button = card.querySelector<HTMLButtonElement>("button")!;
    const search = root.querySelector<HTMLInputElement>('input[name="name"]')!;
    search.value = "packet";
    search.dispatchEvent(new Event("input"));
    const sort = root.querySelector<HTMLSelectElement>("select")!;
    sort.value = "fresh";
    sort.dispatchEvent(new Event("change"));
    button.focus();
    button.click();
    await vi.advanceTimersByTimeAsync(0);
    expect(button.textContent).toBe("Remove");
    await vi.advanceTimersByTimeAsync(30_000);
    expect(fetcher.mock.calls.filter(([url]) => String(url).includes("/routes/resolve"))).toHaveLength(3);
    expect(root.querySelector("main")).toBe(main);
    expect(root.querySelector('[data-packet-id="discoverable"]')).toBe(card);
    expect(card.querySelector("button")).toBe(button);
    expect(document.activeElement).toBe(button);
    expect(root.querySelector('input[name="name"]')).toBe(search);
    expect(search.value).toBe("packet");
    expect(root.querySelector("select")).toBe(sort);
    expect(sort.value).toBe("fresh");
  });

  it.each([
    ["readiness", false], ["observer", false], ["maximum", false],
    ["player", true], ["parameters", true], ["revision", true], ["legacy", true],
  ] as const)("invalidates the catalogue appropriately for %s changes", async (change, reload) => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { root, resource, fetcher } = lobbyShell("packets", change === "maximum" ? {
      setting_descriptors: [{ name: "theme_count", value: "max", value_type: "integer", description_key: "theme_count", options: [] }],
    } : {});
    await vi.advanceTimersByTimeAsync(0);
    const before = fetcher.mock.calls.filter(([url]) => String(url).includes("/packets?")).length;
    resource.last_event_sequence += 1;
    if (change === "readiness") {
      resource.members[0]!.ready = false;
      resource.available_actions = ["ready", "packet_select", "packet_remove"];
    } else if (change === "observer" || change === "player") {
      resource.members.push({ player_id: "bob", display_name: "Bob", role: change, ready: false });
    } else if (change === "maximum") {
      resource.settings.theme_count = 20;
    } else if (change === "parameters") {
      resource.settings.theme_count = 5;
      resource.setting_descriptors[0]!.value = 5;
    } else if (change === "revision") resource.packet_catalogue_revision += 1;
    else Reflect.deleteProperty(resource, "packet_catalogue_revision");
    await vi.advanceTimersByTimeAsync(5_000);
    expect(fetcher.mock.calls.filter(([url]) => String(url).includes("/packets?")))
      .toHaveLength(before + Number(reload));
    expect(root.querySelector('[data-packet-id="selected"]')).not.toBeNull();
  });

  it("keeps selected freshness from the snapshot when catalogue pages contain older data", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { root, resource, fetcher } = lobbyShell("packets");
    await vi.advanceTimersByTimeAsync(0);
    const original = fetcher.getMockImplementation()!;
    fetcher.mockImplementation((url, options) => String(url).includes("/packets?")
      ? Promise.resolve(response({ items: [{ ...resource.selected_packets[0], fresh_play_unit_count: 0 }], next_cursor: null }))
      : original(url, options));
    await vi.advanceTimersByTimeAsync(30_000);
    expect(root.querySelector('[data-packet-id="selected"]')?.textContent).toContain("2 / 5");
  });

  it("applies event-driven freshness and permission changes without disturbing a packet search", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { root, resource, fetcher } = lobbyShell("packets");
    await vi.advanceTimersByTimeAsync(0);
    const card = root.querySelector('[data-packet-id="discoverable"]');
    const search = root.querySelector<HTMLInputElement>('input[name="name"]')!;
    search.focus();
    search.value = "Discover";
    search.dispatchEvent(new Event("input"));
    resource.packet_suggestions[0]!.fresh_play_unit_count = 1;
    resource.packet_suggestions[0]!.playable_for_all = true;
    resource.available_actions = [];
    resource.last_event_sequence = 2;
    resource.packet_catalogue_revision = 2;
    await vi.advanceTimersByTimeAsync(5_000);
    expect(root.querySelector('[data-packet-id="discoverable"]')).toBe(card);
    expect(card?.textContent).toContain("1 / 6");
    expect(card?.textContent).toContain("Playable for all: Yes");
    expect([...(card?.querySelectorAll<HTMLButtonElement>("button") ?? [])].every((button) => button.textContent === "Block")).toBe(true);
    expect(document.activeElement).toBe(search);
    expect(search.value).toBe("Discover");
    await vi.advanceTimersByTimeAsync(5_000);
    expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/events?after=2"))).toBe(true);
  });

  it("updates joined and departed members, readiness, capacity and actions around mounted overview packets", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { root, resource } = lobbyShell("overview");
    await vi.advanceTimersByTimeAsync(0);
    const main = root.querySelector("main");
    const card = root.querySelector('[data-packet-id="selected"]');
    expect(card?.querySelector("button")?.textContent).toBe("Remove");
    resource.members.push({ player_id: "bob", display_name: "Bob", role: "player", ready: false });
    resource.members[0]!.ready = false;
    resource.available_actions = ["ready"];
    resource.validation_violations = [];
    resource.last_event_sequence = 2;
    await vi.advanceTimersByTimeAsync(5_000);
    expect(root.textContent).toContain("Bob");
    expect(root.textContent).toContain("2/4");
    expect(root.textContent).toContain("Alice <b> · Player · Not ready");
    expect(root.querySelector(".lobby-overview .settings-actions")?.textContent).toBe("Ready");
    expect([...(card?.querySelectorAll<HTMLButtonElement>("button") ?? [])].every((button) => button.textContent === "Block")).toBe(true);
    expect(root.querySelector('[role="alert"]')).toBeNull();
    resource.members.shift();
    resource.last_event_sequence = 3;
    await vi.advanceTimersByTimeAsync(5_000);
    expect(root.textContent).not.toContain("Alice <b>");
    expect(root.textContent).toContain("1/4");
    expect(root.querySelector("main")).toBe(main);
    expect(root.querySelector('[data-packet-id="selected"]')).toBe(card);
  });

  it.each([
    ["lobby.error.players_not_ready", {}, "some players are not ready"],
    ["lobby.readiness.insufficient_fresh_content", { available: 1, required: 3 }, "1 available, 3 required"],
    ["lobby.error.unknown", {}, "Check the entered values and try again."],
  ])("explains rejected lobby actions using %s", async (messageKey, details, expected) => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { root, fetcher } = lobbyShell("overview", { available_actions: ["start"] });
    await vi.advanceTimersByTimeAsync(0);
    fetcher.mockResolvedValueOnce(response({ error: {
      code: "validation_failed", message_key: messageKey, details,
    } }, 400));

    root.querySelector<HTMLButtonElement>(".lobby-overview .settings-actions button")!.click();
    await vi.advanceTimersByTimeAsync(0);

    expect(document.querySelector("dialog")?.textContent).toContain(expected);
    expect(root.querySelector(".lobby-overview")).not.toBeNull();
  });

  it("refreshes stale actions in place and uses the current version on retry", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { root, fetcher, resource } = lobbyShell("packets");
    await vi.advanceTimersByTimeAsync(0);
    const button = root.querySelector<HTMLButtonElement>('[data-packet-id="discoverable"] button')!;
    resource.version = 12;
    fetcher.mockResolvedValueOnce(response({ error: { code: "stale_write" } }, 409));
    button.click();
    await vi.advanceTimersByTimeAsync(0);
    expect(root.querySelector('[data-packet-id="discoverable"] button')).toBe(button);
    expect(button.textContent).toBe("Add packet");
    button.click();
    await vi.advanceTimersByTimeAsync(0);
    expect(button.textContent).toBe("Remove");
    const calls = fetcher.mock.calls.filter(([url]) => String(url).endsWith("/packet-select"));
    expect(calls.map(([, options]) => JSON.parse(String(options?.body)).expected_version)).toEqual([7, 12]);
  });

  it("ignores snapshots fetched before a packet action", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { root, fetcher, resource } = lobbyShell("packets");
    await vi.advanceTimersByTimeAsync(0);
    const original = fetcher.getMockImplementation()!;
    const oldSnapshot = response({ locale: "en", authorization: { allowed: true }, resource });
    let resolveSnapshot!: (value: Response) => void;
    let delaySnapshot = true;
    fetcher.mockImplementation((url, options) => {
      if (String(url).includes("/routes/resolve") && delaySnapshot) {
        delaySnapshot = false;
        return new Promise<Response>((resolve) => { resolveSnapshot = resolve; });
      }
      return original(url, options);
    });
    resource.last_event_sequence = 2;
    await vi.advanceTimersByTimeAsync(5_000);
    const button = root.querySelector<HTMLButtonElement>('[data-packet-id="discoverable"] button')!;
    button.click();
    await vi.advanceTimersByTimeAsync(0);
    expect(button.textContent).toBe("Remove");
    resolveSnapshot(oldSnapshot);
    await vi.advanceTimersByTimeAsync(0);
    expect(button.textContent).toBe("Remove");
    button.click();
    await vi.advanceTimersByTimeAsync(0);
    const remove = fetcher.mock.calls.find(([url]) => String(url).endsWith("/packet-remove"));
    expect(JSON.parse(String(remove?.[1]?.body)).expected_version).toBe(8);
  });

  it("keeps the listing on a transient refresh failure and retries later", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { root, fetcher, resource } = lobbyShell("packets");
    await vi.advanceTimersByTimeAsync(0);
    const main = root.querySelector("main");
    const original = fetcher.getMockImplementation()!;
    let fail = true;
    fetcher.mockImplementation((url, options) => {
      if (String(url).includes("/routes/resolve") && fail) {
        fail = false;
        return Promise.resolve(response({ error: { code: "internal_error" } }, 503));
      }
      return original(url, options);
    });
    resource.last_event_sequence = 2;
    resource.packet_catalogue_revision = 2;
    resource.packet_suggestions[0]!.fresh_play_unit_count = 1;
    await vi.advanceTimersByTimeAsync(5_000);
    expect(root.querySelector("main")).toBe(main);
    expect(root.querySelector('[data-packet-id="discoverable"]')?.textContent).toContain("4 / 6");
    await vi.advanceTimersByTimeAsync(5_000);
    expect(root.querySelector('[data-packet-id="discoverable"]')?.textContent).toContain("1 / 6");
  });

  it("does not return to a previous lobby section when an event request completes after navigation", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { root, fetcher, router } = lobbyShell("packets");
    await vi.advanceTimersByTimeAsync(0);
    let resolveEvents!: (value: Response) => void;
    fetcher.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveEvents = resolve; }));
    await vi.advanceTimersByTimeAsync(5_000);
    router.navigate("/lobbies/ref?section=overview");
    await vi.advanceTimersByTimeAsync(0);
    resolveEvents(response({ items: [{ sequence: 2 }] }));
    await vi.advanceTimersByTimeAsync(0);
    expect(root.querySelector(".lobby-overview")).not.toBeNull();
    expect(root.querySelector('input[name="name"]')).toBeNull();
    expect(fetcher.mock.calls.filter(([url]) => String(url).includes("/routes/resolve"))).toHaveLength(2);
    expect(vi.getTimerCount()).toBe(2);
  });

  it("preserves unsaved settings while polling", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { root, resource } = lobbyShell("settings");
    await vi.advanceTimersByTimeAsync(0);
    const input = root.querySelector<HTMLInputElement>('input[name="setting:theme_count"]')!;
    input.value = "5";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    resource.last_event_sequence = 2;
    await vi.advanceTimersByTimeAsync(30_000);
    expect(root.querySelector('input[name="setting:theme_count"]')).toBe(input);
    expect(input.value).toBe("5");
  });

  it.each(["game", "closed", "forbidden"])("ends live updates when the lobby becomes %s", async (transition) => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { root, fetcher, resource } = lobbyShell("packets");
    await vi.advanceTimersByTimeAsync(0);
    const original = fetcher.getMockImplementation()!;
    resource.last_event_sequence = 2;
    fetcher.mockImplementation((url, options) => String(url).includes("/routes/resolve")
      ? Promise.resolve(response({ locale: "en", authorization: { allowed: transition !== "forbidden" }, resource: {
        ...resource, game_id: transition === "game" ? "game-id" : null,
        status: transition === "closed" ? "cancelled" : "assembling",
      } })) : original(url, options));
    await vi.advanceTimersByTimeAsync(5_000);
    expect(root.querySelector(".lobby-packets")).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("shows all settings and edits only granted fields with typed controls", async () => {
    const { root, fetcher } = lobbyShell("settings");
    await vi.waitFor(() => expect(root.querySelector('input[name="setting:theme_count"]')).not.toBeNull());
    expect(root.querySelector(".save-reminder")?.textContent).toBe("Don't forget to save changes before exiting!");
    const input = root.querySelector<HTMLInputElement>('input[name="setting:theme_count"]')!;
    expect(input.type).toBe("number");
    expect(root.querySelector('input[name="setting:ready_delay"]')).toBeNull();
    expect(root.textContent).toContain("Game start countdown");
    input.value = "4";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.form?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await vi.waitFor(() => expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/settings"))).toBe(true));
    const call = fetcher.mock.calls.find(([url]) => String(url).endsWith("/settings"));
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ expected_version: 7, changes: { theme_count: 4 } });
  });

  it("submits the private lobby setting as a boolean", async () => {
    const { root, fetcher } = lobbyShell("settings", {
      settings: { ...lobby.settings, is_private: false },
      mutable_parameters: ["is_private"],
      setting_descriptors: [...lobby.setting_descriptors, {
        name: "is_private", value: false, value_type: "boolean",
        description_key: "lobby.is_private.description", options: [],
      }],
    });
    await vi.waitFor(() => expect(root.querySelector('[name="setting:is_private"]')).not.toBeNull());
    expect(root.textContent).toContain("Private lobby");
    expect(root.textContent).toContain("Hide this lobby and its game from Ongoing games");
    const control = root.querySelector<HTMLInputElement>('[name="setting:is_private"]')!;
    control.checked = true;
    control.dispatchEvent(new Event("change", { bubbles: true }));
    control.form?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await vi.waitFor(() => expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/settings"))).toBe(true));
    const call = fetcher.mock.calls.find(([url]) => String(url).endsWith("/settings"));
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ expected_version: 7, changes: { is_private: true } });
  });

  it("lists editable settings before fixed ones and previews message pacing options", async () => {
    const { root } = lobbyShell("settings", { mutable_parameters: ["ready_delay"] });
    await vi.waitFor(() => expect(root.querySelector('input[name="setting:ready_delay"]')).not.toBeNull());
    const form = root.querySelector("form.settings-form")!;
    expect(form.textContent).toContain("Settings you can change");
    expect(root.querySelector('input[name="setting:theme_count"]')).toBeNull();
    const fixed = root.querySelector(".resource-card")!;
    expect(fixed.textContent).toContain("Fixed settings");
    expect(fixed.textContent).toContain("Theme count");
    expect(fixed.querySelector("input, select, button")).toBeNull();
    expect(form.compareDocumentPosition(fixed) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const demos = root.querySelectorAll(".setting-demo");
    expect(demos).toHaveLength(1);
    expect(demos[0]!.textContent).toContain("Message flow preview");
    const input = root.querySelector<HTMLInputElement>('input[name="setting:ready_delay"]')!;
    input.value = "25";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    await vi.waitFor(() => expect(root.querySelector(".setting-demo-status")?.textContent).toContain("shortened for the preview"));
  });

  it("groups settings into categories and submits the maximum-themes sentinel", async () => {
    const { root, fetcher } = lobbyShell("settings", {
      settings: { theme_count: 3, ready_delay: 1, minimum_players: 4, question_values: [10, 20] },
      mutable_parameters: [
        "theme_count", "ready_delay", "minimum_players", "question_values", "minus_multiplier",
        "question_token_target_chars", "question_token_delay",
        "question_fully_read_indication",
      ],
      setting_descriptors: [
        { name: "theme_count", value: 3, value_type: "integer", description_key: "ruleset.si.theme_count.description", options: [] },
        { name: "ready_delay", value: 1, value_type: "number", description_key: "ruleset.si.ready_delay.description", options: [] },
        { name: "minimum_players", value: 4, value_type: "integer", description_key: "ruleset.si.minimum_players.description", options: [] },
        { name: "question_values", value: [10, 20], value_type: "array", description_key: "ruleset.si.question_values.description", options: [] },
        { name: "minus_multiplier", value: 1, value_type: "number", description_key: "ruleset.si.minus_multiplier.description", options: [] },
        { name: "question_token_target_chars", value: 18, value_type: "integer", description_key: "ruleset.si.question_token_target_chars.description", options: [] },
        { name: "question_token_delay", value: 0.6, value_type: "number", description_key: "ruleset.si.question_token_delay.description", options: [] },
        { name: "question_fully_read_indication", value: true, value_type: "boolean", description_key: "ruleset.si.question_fully_read_indication.description", options: [] },
      ],
    });
    await vi.waitFor(() => expect(root.querySelector('input[name="setting:theme_count"]')).not.toBeNull());
    const headings = Array.from(root.querySelectorAll(".descriptor-category"), (node) => node.textContent);
    expect(headings).toEqual([
      "Number of players", "Theme count", "Question values", "Question appearance", "Message timings",
    ]);
    const groups = Array.from(root.querySelectorAll(".descriptor-category-group"), (group) => group.textContent);
    expect(groups[2]).toContain("Question values");
    expect(groups[2]).toContain("Wrong-answer multiplier");
    expect(groups[3]).toContain("Question token size");
    expect(groups[3]).toContain("Question token delay");
    expect(groups[3]).toContain("Question fully read indication");
    expect(groups[3]).not.toContain("Question values");
    const indicator = root.querySelector<HTMLInputElement>('[name="setting:question_fully_read_indication"]')!;
    expect(indicator.type).toBe("checkbox");
    expect(indicator.checked).toBe(true);
    indicator.checked = false;
    indicator.dispatchEvent(new Event("change", { bubbles: true }));
    const maximum = root.querySelector<HTMLInputElement>('input[name="setting:theme_count:max"]')!;
    const count = root.querySelector<HTMLInputElement>('input[name="setting:theme_count"]')!;
    expect(maximum.checked).toBe(false);
    expect(root.textContent).toContain("Use all themes from the selected packets");
    maximum.checked = true;
    maximum.dispatchEvent(new Event("change", { bubbles: true }));
    expect(count.disabled).toBe(true);
    count.form?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await vi.waitFor(() => expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/settings"))).toBe(true));
    const call = fetcher.mock.calls.find(([url]) => String(url).endsWith("/settings"));
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({
      expected_version: 7,
      changes: {
        theme_count: "max",
        minus_multiplier: 1,
        question_token_target_chars: 18,
        question_token_delay: 0.6,
        question_fully_read_indication: false,
      },
    });
  });

  it.each([null, 18])("renders flat 7o3x lobby settings with question count %s", async (initialCount) => {
    const flatNames = [
      "correct_target", "incorrect_target", "ready_delay", "message_delay",
      "question_token_delay", "question_token_target_chars", "question_fully_read_indication",
      "buzz_timer_countdown_delay", "buzz_timeout", "answer_timeout", "between_questions_delay",
      "pausing_allowed", "minimum_players", "maximum_players", "question_count",
    ];
    const integerNames = new Set(["correct_target", "incorrect_target", "minimum_players",
      "maximum_players", "question_token_target_chars", "question_count"]);
    const booleanNames = new Set(["pausing_allowed", "question_fully_read_indication"]);
    const flatValues: Record<string, unknown> = {
      correct_target: 7, incorrect_target: 3, ready_delay: 3, message_delay: 3,
      question_token_delay: 0.6, question_token_target_chars: 18,
      question_fully_read_indication: true, buzz_timer_countdown_delay: 0, buzz_timeout: 10,
      answer_timeout: 15, between_questions_delay: 3, pausing_allowed: true,
      minimum_players: 4, maximum_players: 4, question_count: initialCount,
    };
    const { root, fetcher } = lobbyShell("settings", {
      settings: flatValues,
      mutable_parameters: flatNames,
      setting_descriptors: flatNames.map((name) => ({
        name, value: flatValues[name],
        value_type: booleanNames.has(name) ? "boolean" : integerNames.has(name) ? "integer" : "number",
        description_key: `ruleset.7o3x.${name}.description`, options: [],
      })),
    });
    await vi.waitFor(() => expect(root.querySelector('input[name="setting:correct_target"]')).not.toBeNull());
    const headings = Array.from(root.querySelectorAll(".descriptor-category"), (node) => node.textContent);
    expect(headings).toEqual([
      "Number of players", "7o3x rules", "Question appearance", "Message timings", "Other settings",
    ]);
    expect(headings).not.toContain("Theme count");
    expect(headings).not.toContain("Question values");
    // The SI theme-based message-flow preview is irrelevant for flat settings.
    expect(root.querySelector(".setting-demo")).toBeNull();
    // Targets render with typed integer editors and localized labels.
    const correct = root.querySelector<HTMLInputElement>('input[name="setting:correct_target"]')!;
    expect(correct.type).toBe("number");
    expect(correct.value).toBe("7");
    expect(root.textContent).toContain("Correct answers to win");
    expect(root.textContent).toContain("Incorrect answers to lose");
    const count = root.querySelector<HTMLInputElement>('input[name="setting:question_count"]')!;
    const all = root.querySelector<HTMLInputElement>('input[name="setting:question_count:max"]')!;
    expect(count.closest(".descriptor-category-group")).toBe(correct.closest(".descriptor-category-group"));
    expect(count.closest(".descriptor-category-group")?.textContent).not.toContain("Pausing allowed");
    expect(all.parentElement?.textContent).toContain("Use all fresh questions from the selected packets");
    expect(all.checked).toBe(initialCount === null);
    expect(count.disabled).toBe(all.checked);
    all.click();
    expect(count.disabled).toBe(initialCount !== null);
    if (initialCount === null) count.value = "18";
    count.form!.requestSubmit();
    await vi.waitFor(() => {
      const call = fetcher.mock.calls.find(([url]) => String(url).endsWith("/settings"));
      expect(JSON.parse(String(call?.[1]?.body))).toEqual({
        expected_version: 7, changes: { question_count: initialCount === null ? 18 : null },
      });
    });
    // No SI-only controls leak into the flat form.
    expect(root.querySelector('input[name="setting:theme_count"]')).toBeNull();
    expect(root.querySelector('input[name="setting:question_values"]')).toBeNull();
    expect(root.querySelector('input[name="setting:minus_multiplier"]')).toBeNull();
  });

  it.each(["en", "ru"] as const)("exposes every lobby timing control with %s labels and saves fractional delays", async (locale) => {
    const { root, fetcher } = lobbyShell("settings", {
      settings: Object.fromEntries(timingNames.map((name) => [name, 1])),
      mutable_parameters: timingNames,
      setting_descriptors: timingDescriptors,
    }, locale);
    await vi.waitFor(() => expect(root.querySelector('[name="setting:question_cost_announcement_delay"]')).not.toBeNull());
    expectTimingControls(root, locale);
    for (const name of ["question_cost_announcement_delay", "theme_author_to_commentary_delay"]) {
      const control = root.querySelector<HTMLInputElement>(`[name="setting:${name}"]`)!;
      control.value = "2.5";
      control.dispatchEvent(new Event("input", { bubbles: true }));
    }
    root.querySelector("form.settings-form")!.dispatchEvent(new Event("submit", { cancelable: true }));
    await vi.waitFor(() => expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/settings"))).toBe(true));
    const call = fetcher.mock.calls.find(([url]) => String(url).endsWith("/settings"));
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ expected_version: 7, changes: {
      question_cost_announcement_delay: 2.5, theme_author_to_commentary_delay: 2.5,
    } });
  });

  it.each(["en", "ru"] as const)("exposes every tournament timing control with %s labels", async (locale) => {
    window.history.replaceState({}, "", "/manager/tournaments/ref/settings");
    const resource = {
      kind: "manager_settings", state: "ready", settings_version: 4, finalized_at: null,
      available_actions: ["update_metadata"], policies: {},
      default_parameters: Object.fromEntries(timingNames.map((name) => [name, 1])),
      setting_descriptors: timingDescriptors, policy_descriptors: [],
      player_mutable_parameters: timingNames, author_names: [], authors: [], registration_requirements: [],
      type_options: ["ladder"], ruleset_options: ["si"], registration_enabled: false,
      ignore_late_registrations: false, packet_assignment_count: 0, membership_count: 0,
      manager_count: 1, classic: null,
      tournament: { id: "cup", name: "Cup", slug: "cup", description: "", status: "active",
        type_key: "ladder", ruleset_key: "si", visibility: "public", language: locale,
        payment_type: "free", pricing_plans: [], authors: [] },
    };
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01", locale });
      return response({ locale, authorization: { allowed: true }, resource });
    });
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);
    shell.start();
    await vi.waitFor(() => expect(root.querySelector('[name="setting:question_cost_announcement_delay"]')).not.toBeNull());
    expectTimingControls(root, locale);
    const control = root.querySelector<HTMLInputElement>('[name="setting:theme_commentary_to_question_delay"]')!;
    control.value = "1.25";
    root.querySelector("form.settings-form")!.dispatchEvent(new Event("submit", { cancelable: true }));
    await vi.waitFor(() => expect(fetcher.mock.calls.some(([url, options]) =>
      String(url).endsWith("/settings") && options?.method === "POST")).toBe(true));
    const call = fetcher.mock.calls.find(([url, options]) =>
      String(url).endsWith("/settings") && options?.method === "POST");
    expect(JSON.parse(String(call?.[1]?.body)).default_parameters)
      .toMatchObject({ theme_commentary_to_question_delay: 1.25 });
  });

  it("shows the maximum-themes sentinel as a fixed value without edit controls", async () => {
    const { root } = lobbyShell("settings", {
      settings: { theme_count: "max", ready_delay: 1 },
      mutable_parameters: [],
      setting_descriptors: [
        { name: "theme_count", value: "max", value_type: "integer", description_key: "ruleset.si.theme_count.description", options: [] },
        { name: "ready_delay", value: 1, value_type: "number", description_key: "ruleset.si.ready_delay.description", options: [] },
      ],
    });
    await vi.waitFor(() => expect(root.textContent).toContain("Fixed settings"));
    const fixed = root.querySelector(".resource-card")!;
    expect(fixed.textContent).toContain("All themes from the selected packets");
    expect(root.querySelector('input[name="setting:theme_count"]')).toBeNull();
  });

  it("saves player-editable minimum and maximum together", async () => {
    const { root, fetcher } = lobbyShell("settings", {
      settings: { minimum_players: 4, maximum_players: 4 },
      mutable_parameters: ["minimum_players", "maximum_players"],
      setting_descriptors: ["minimum_players", "maximum_players"].map((name) => ({
        name, value: 4, value_type: "integer", options: [],
        description_key: `ruleset.si.${name}.description`,
      })),
    });
    await vi.waitFor(() => expect(root.querySelector("[name='setting:minimum_players']")).not.toBeNull());
    const minimum = root.querySelector<HTMLInputElement>("[name='setting:minimum_players']")!;
    const maximum = root.querySelector<HTMLInputElement>("[name='setting:maximum_players']")!;
    expect(minimum.min).toBe("1");
    expect(maximum.max).toBe("12");
    minimum.value = "1";
    maximum.value = "6";
    minimum.form!.dispatchEvent(new Event("submit", { cancelable: true }));
    await vi.waitFor(() => expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/settings"))).toBe(true));
    const call = fetcher.mock.calls.find(([url]) => String(url).endsWith("/settings"));
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({
      expected_version: 7, changes: { minimum_players: 1, maximum_players: 6 },
    });
  });

  it.each(["player", "observer"])("lets owners confirm kicking a %s", async (role) => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const { root, fetcher } = lobbyShell("overview", {
      available_actions: ["kick"],
      viewer: { player_id: "owner", display_name: "Owner", role: "player" },
      members: [
        { player_id: "owner", display_name: "Owner", role: "player" },
        { player_id: "guest", display_name: "Guest", role },
      ],
    });
    await vi.waitFor(() => expect(root.querySelectorAll("li .danger-button")).toHaveLength(1));
    const kick = root.querySelector<HTMLButtonElement>("li .danger-button")!;
    expect(kick.parentElement?.textContent).toContain("Guest");
    kick.click();
    expect(confirm).toHaveBeenCalledWith("Remove Guest from the lobby?");
    expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/kick"))).toBe(false);
    confirm.mockReturnValue(true);
    kick.click();
    await vi.waitFor(() => expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/kick"))).toBe(true));
    const call = fetcher.mock.calls.find(([url]) => String(url).endsWith("/kick"));
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ expected_version: 7, player_id: "guest" });
  });

  it("does not offer kick controls without owner capability", async () => {
    const { root } = lobbyShell("overview", {
      available_actions: ["leave"],
      viewer: { player_id: "guest" },
      members: [{ player_id: "owner", display_name: "Owner", role: "player" }],
    });
    await vi.waitFor(() => expect(root.textContent).toContain("Owner"));
    expect(root.querySelector("li .danger-button")).toBeNull();
  });

  it("shows lobby membership without an invite-player form", async () => {
    const { root, fetcher } = lobbyShell("overview");
    await vi.waitFor(() => expect(root.textContent).toContain("Alice <b>"));
    expect(root.querySelector("li b")).toBeNull();
    expect(root.textContent).toContain("Selected packet");
    expect(root.querySelector('input[name="username"]')).toBeNull();
    expect(root.textContent).not.toContain("Invite player");
    expect(root.textContent).not.toContain("Discoverable packet");
    expect(root.querySelector("form")).toBeNull();
    const remove = root.querySelector<HTMLButtonElement>(".lobby-packet-card button")!;
    expect(remove.textContent).toBe("Remove");
    const packetButtons = root.querySelectorAll<HTMLButtonElement>(".lobby-packet-card button");
    expect([...packetButtons].slice(1).every((button) => button.textContent === "Block")).toBe(true);
    expect(root.textContent).toContain("Game start countdown");
    expect(root.querySelector('[role="alert"]')?.textContent).toContain("Not enough themes");
    expect(root.querySelector(".lobby-overview")?.lastElementChild?.getAttribute("role")).toBe("alert");
    const overview = root.querySelector(".lobby-overview");
    remove.click();
    await vi.waitFor(() => expect(root.querySelector('[data-packet-id="selected"]')).toBeNull());
    const call = fetcher.mock.calls.find(([url]) => String(url).endsWith("/packet-remove"));
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ expected_version: 7, packet_id: "selected", include_snapshot: false });
    expect(fetcher.mock.calls.some(([url]) => String(url).includes("/packets?"))).toBe(false);
    expect(root.querySelector(".lobby-overview")).toBe(overview);
    expect(root.querySelector(".lobby-packet-card")).toBeNull();
  });

  it.each(["lobby", "tournament"])("pauses invalid filters and resumes corrected searches in %s packets", async (listing) => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    let root: HTMLElement;
    let fetcher: ReturnType<typeof vi.fn<typeof fetch>>;
    if (listing === "lobby") {
      ({ root, fetcher } = lobbyShell("packets"));
    } else {
      const tournamentId = "11111111-1111-1111-1111-111111111111";
      window.history.replaceState({}, "", `/tournaments/${tournamentId}/packets`);
      fetcher = vi.fn<typeof fetch>(async (url) => {
        if (String(url).endsWith("/session")) return response({
          csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en",
        });
        if (String(url).includes("/packets?")) return response({ items: [], next_cursor: null });
        return response({ locale: "en", authorization: { allowed: true }, resource: {
          kind: "tournament_packets", state: "empty", tournament_id: tournamentId,
          tournament_name: "Cup", items: [],
        } });
      });
      root = document.createElement("div");
      document.body.append(root);
      shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);
      shell.start();
    }
    await vi.advanceTimersByTimeAsync(0);
    const pageCalls = (): number => fetcher.mock.calls.filter(([url]) => String(url).includes("/packets?")).length;
    for (const [name, invalid, valid] of [["year_from", "20", "2020"], ["name", "x".repeat(201), "packet"]] as const) {
      const field = root.querySelector<HTMLInputElement>(`input[name="${name}"]`)!;
      const before = pageCalls();
      field.value = invalid;
      field.dispatchEvent(new Event("input"));
      await vi.advanceTimersByTimeAsync(5_000);
      expect(pageCalls()).toBe(before);
      expect(root.querySelector('.lobby-packets[aria-busy="true"]')).toBeNull();
      field.value = valid;
      field.dispatchEvent(new Event("input"));
      await vi.advanceTimersByTimeAsync(250);
      expect(pageCalls()).toBe(before + 1);
      expect(root.querySelector(`input[name="${name}"]`)).toBe(field);
    }
    expect(root.querySelector<HTMLInputElement>('input[name="name"]')!.maxLength).toBe(200);
  });

  it("renders tournament packets with library links and block toggles", async () => {
    const tournamentId = "11111111-1111-1111-1111-111111111111";
    window.history.replaceState({}, "", `/tournaments/${tournamentId}/packets`);
    const items = [
      { packet_id: "packet-1", version_id: "version-1", name: "Cup packet", year: 2024, published_at: "2025-02-01T00:00:00Z", lead_author: "Anna", authors: ["Anna"], playable: true, blocked: false, library_viewable: true, total_play_unit_count: 5, fresh_play_unit_count: 3 },
      { packet_id: "packet-2", version_id: "version-2", name: "Hidden packet", year: 2023, published_at: "2025-03-01T00:00:00Z", lead_author: "Boris", authors: ["Boris"], playable: false, blocked: true, library_viewable: false, total_play_unit_count: 4, fresh_play_unit_count: 0 },
    ];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" });
      if (String(url).includes("/packets?")) {
        const id = new URL(String(url), window.location.origin).searchParams.get("packet_id");
        return response({ items: id ? items.filter((item) => item.packet_id === id) : items, next_cursor: null });
      }
      if (String(url).endsWith("/block")) {
        items[0]!.blocked = true;
        items[0]!.fresh_play_unit_count = 0;
        return response({ blocked: true });
      }
      return response({ locale: "en", authorization: { allowed: true }, resource: {
        kind: "tournament_packets", state: "ready", tournament_id: tournamentId, tournament_name: "Cup", items: [],
      } });
    });
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);
    shell.start();
    await vi.waitFor(() => expect(root.querySelectorAll(".lobby-packet-card")).toHaveLength(2));
    const cards = root.querySelectorAll<HTMLElement>(".lobby-packet-card");
    expect(cards[0]?.textContent).toContain("Cup packet");
    expect(cards[0]?.textContent).not.toContain("Blocked");
    expect(cards[1]?.textContent).toContain("Blocked");
    const libraryButton = cards[0]?.querySelector<HTMLButtonElement>("button");
    const blockButton = cards[0]?.querySelectorAll<HTMLButtonElement>("button")[1];
    expect(libraryButton?.textContent).toBe("View in library");
    expect(blockButton?.textContent).toBe("Block");
    blockButton?.focus();
    blockButton?.click();
    await vi.waitFor(() => expect(
      fetcher.mock.calls.some(([url]) => String(url).endsWith(`/tournaments/${tournamentId}/packets/packet-1/block`)),
    ).toBe(true));
    await vi.waitFor(() => expect(blockButton?.textContent).toBe("Unblock"));
    expect(root.querySelector('[data-packet-id="packet-1"]')).toBe(cards[0]);
    expect(root.querySelector('[data-packet-id="packet-2"]')).toBe(cards[1]);
    expect(document.activeElement).toBe(blockButton);
    expect(fetcher.mock.calls.filter(([url]) => String(url).includes("/routes/resolve"))).toHaveLength(1);
    const hiddenButtons = cards[1]?.querySelectorAll<HTMLButtonElement>("button");
    expect(hiddenButtons?.[0]?.disabled).toBe(true);
    expect(hiddenButtons?.[1]?.textContent).toBe("Unblock");
    libraryButton?.click();
    await vi.waitFor(() => expect(window.location.pathname).toBe("/library/version-1"));
  });

  it("shows selected cards first with metadata, shared freshness, and independent playability", async () => {
    const { root } = lobbyShell("packets");
    await vi.waitFor(() => expect(root.querySelectorAll(".lobby-packet-card")).toHaveLength(2));
    const cards = root.querySelectorAll(".lobby-packet-card");
    expect(cards[0]?.textContent).toContain("Selected packet");
    expect(cards[0]?.textContent).toContain("2020");
    expect(cards[0]?.textContent).toContain("Anna, Boris");
    expect(cards[0]?.textContent).toContain("2 / 5");
    expect(cards[0]?.textContent).toContain("Playable for all: Yes");
    expect(cards[1]?.textContent).toContain("4 / 6");
    expect(cards[1]?.textContent).toContain("Playable for all: No");
  });

  it("combines title, author, and inclusive year ranges and preserves filters after mutation", async () => {
    const { root } = lobbyShell("packets");
    await vi.waitFor(() => expect(root.querySelector('input[name="name"]')).not.toBeNull());
    const filter = (name: string, value: string): void => {
      const input = root.querySelector<HTMLInputElement>(`input[name="${name}"]`)!;
      input.value = value;
      input.dispatchEvent(new Event("input", { bubbles: true }));
    };
    const ids = (): Array<string | null> => Array.from(root.querySelectorAll(".lobby-packet-card"), (card) => card.getAttribute("data-packet-id"));
    filter("name", "DISCOVERABLE");
    filter("author", "dmitry");
    filter("year_from", "2022");
    filter("year_to", "2022");
    filter("publication_from", "2025");
    filter("publication_to", "2025");
    expect(ids()).toEqual(["discoverable"]);
    for (const [name, value, restore] of [
      ["author", "Anna", "Carol"], ["year_from", "2023", "2022"],
      ["year_to", "2021", "2022"], ["publication_from", "2026", "2025"],
      ["publication_to", "2024", "2025"],
    ] as const) {
      filter(name, value);
      expect(ids()).toEqual([]);
      expect(root.textContent).toContain("No packets match");
      filter(name, restore);
      expect(ids()).toEqual(["discoverable"]);
    }
    root.querySelector<HTMLButtonElement>('[data-packet-id="discoverable"] button')?.click();
    await vi.waitFor(() => expect(root.querySelector('[data-packet-id="discoverable"] button')?.textContent).toBe("Remove"));
    expect(ids()).toEqual(["discoverable"]);
    expect(root.querySelector<HTMLInputElement>('input[name="name"]')?.value).toBe("DISCOVERABLE");
    Array.from(root.querySelectorAll("button")).find((button) => button.textContent === "Reset filters")?.click();
    expect(ids()).toEqual(["selected", "discoverable"]);
  });

  it("authenticates, re-authorizes a route, localizes it, and renders untrusted text safely", async () => {
    window.history.replaceState({}, "", "/history");
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" }),
      )
      .mockResolvedValueOnce(
        response({
          locale: "en",
          authorization: { allowed: true },
          resource: {
            state: "ready",
            items: [{ id: "one", label: "<b>Result</b>", description: "Player & score" }],
          },
        }),
      );
    const root = document.createElement("div");
    document.body.append(root);
    const platform = new FakePlatform();
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), platform, false);

    shell.start();

    await vi.waitFor(() => expect(root.querySelector("h1")?.textContent).toBe("History"));
    expect(root.querySelector("h2")?.textContent).toBe("<b>Result</b>");
    expect(root.querySelector("h2 b")).toBeNull();
    expect(root.querySelector(".shell-nav")).toBeNull();
    expect(fetcher.mock.calls[1]?.[0]).toBe("/api/miniapp/routes/resolve?path=%2Fhistory");
    expect(platform.initialize).toHaveBeenCalledOnce();
  });

  it("renders ongoing game cards with ruleset identity and flat lobby packets", async () => {
    window.history.replaceState({}, "", "/ongoing");
    const resource = {
      kind: "ongoing", state: "ready",
      lobbies: [{
        id: "lobby-1", version: 1, tournament_id: "cup", tournament_name: "Flat Cup",
        invitation_code: "invite", max_players: 4, searching: false, expires_at: "2099-01-01T00:00:00Z",
        members: [{ display_name: "Alice", role: "player", ready: true }],
        selected_packets: [{
          packet_id: "f1", name: "Flat One", lead_author: "A", year: 2021,
          fresh_play_unit_count: 8, total_play_unit_count: 12, playable_for_all: true,
          content_schema: "7o3x.packet.v1", question_count: 12, whole_packet_fresh: false,
        }],
        is_member: true, viewer_role: "player", viewer_manages: false,
      }],
      games: [{
        id: "game-1", tournament_id: "cup", tournament_name: "Flat Cup", status: "active",
        phase: "question", ruleset: { key: "7o3x", version: 1 }, participant_count: 2,
        participants: ["Alice", "Bob"], observing: false, observing_policy: "unlimited",
        managed: false, fresh_content_count: 0, confirmation_required: false, can_observe: true,
      }],
    };
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01", locale: "en" });
      return response({ locale: "en", authorization: { allowed: true }, resource });
    });
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);
    shell.start();
    await vi.waitFor(() => expect(root.textContent).toContain("Flat Cup"));
    // Game card shows the pinned ruleset identity.
    expect(root.textContent).toContain("7o3x v1");
    expect(root.textContent).toContain("Fresh questions / total: 8/12");
  });

  it("renders a canonical access error without retrying a forbidden action", async () => {
    window.history.replaceState({}, "", "/manager/appeals");
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "ru" }),
      )
      .mockResolvedValueOnce(
        response({
          locale: "ru",
          authorization: { allowed: false, reason_code: "forbidden" },
          resource: { state: "empty" },
        }),
      );
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();

    await vi.waitFor(() => expect(root.querySelector("[role=alert]")).not.toBeNull());
    expect(root.querySelector("[role=alert]")?.textContent).toContain("больше нет доступа");
    expect(root.querySelector("[role=alert] button")).toBeNull();
  });

  it("renders permission-derived tournament actions and opens localized info in-app", async () => {
    window.history.replaceState({}, "", "/tournaments?role=player");
    const tournament = {
      id: "00000000-0000-0000-0000-000000000001",
      name: "Autumn Open",
      slug: "autumn-open",
      status: "active",
      phase: "ongoing",
      visibility: "public",
      starts_at: "2026-09-10T12:00:00Z",
      planned_ends_at: null,
      actual_ends_at: null,
      language: "en",
      payment_type: "free",
      pricing_plans: [],
      registration_open: true,
      registration_starts_at: null,
      registration_ends_at: null,
      authors: ["Author One"],
      type_key: "ladder",
      type_version: 1,
      ruleset_key: "si",
      ruleset_version: 1,
      membership_status: null,
      managed: false,
      policy_version: 2,
      available_actions: ["info", "register"],
    };
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" }),
      )
      .mockResolvedValueOnce(
        response({
          locale: "en",
          authorization: { allowed: true },
          resource: {
            kind: "tournaments",
            state: "ready",
            role: "player",
            navigation_version: 4,
            total: 1,
            items: [tournament],
          },
        }),
      )
      .mockResolvedValueOnce(
        response({
          locale: "en",
          authorization: { allowed: true },
          resource: {
            kind: "tournament_profile",
            state: "ready",
            type_key: "ladder",
            tournament: {
              id: "00000000-0000-0000-0000-000000000001",
              name: "Autumn Open",
              slug: "autumn-open",
            },
            general: {
              name: "Autumn Open",
              slug: "autumn-open",
              description: "",
              status: "active",
              moderation_status: "normal",
              visibility: "public",
              language: "en",
              payment_type: "free",
              type: { key: "ladder", name: "Ladder", version: 1 },
              ruleset: { key: "si", name: "Своя игра", version: 1 },
              starts_at: null,
              planned_ends_at: null,
              actual_starts_at: null,
              actual_ends_at: null,
              finalized_at: null,
              settings_version: 1,
              registration: { open: true, starts_at: null, ends_at: null },
              managers: [],
              authors: ["Author One"],
              registration_count: 0,
              participant_count: 0,
            },
            registrations: [],
            participants: null,
            games: { kind: "ladder", items: [] },
            leaders: { kind: "ladder", items: [] },
          },
        }),
      );
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();

    await vi.waitFor(() => expect(root.querySelector("h2")?.textContent).toBe("Autumn Open"));
    expect(root.querySelector<HTMLSelectElement>("#filter-ruleset")?.value).toBe("");
    expect(Array.from(root.querySelectorAll(".tournament-actions button"), (item) => item.textContent)).toEqual([
      "Info",
      "Register",
    ]);
    (root.querySelector(".tournament-actions button") as HTMLButtonElement).click();
    await vi.waitFor(() => expect(root.querySelector(".tournament-profile .tournament-name")?.textContent).toBe("Autumn Open"));
    expect(window.location.pathname).toBe("/tournaments/00000000-0000-0000-0000-000000000001");
    expect(fetcher.mock.calls[2]?.[0]).toContain("/api/miniapp/routes/resolve");
  });

  it("changes the tournament ruleset filter and resets pagination", async () => {
    window.history.replaceState({}, "", "/tournaments?role=manager&relationship=managed&ruleset=si&cursor=next");
    const fetcher = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "ru" }))
      .mockImplementation(async () => response({
        locale: "ru", authorization: { allowed: true },
        resource: { kind: "tournaments", state: "empty", role: "manager", total: 0, items: [] },
      }));
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);
    shell.start();

    const filter = () => root.querySelector<HTMLSelectElement>("#filter-ruleset")!;
    const resolvedPath = () => new URL(String(fetcher.mock.calls.at(-1)?.[0]), window.location.origin)
      .searchParams.get("path");
    await vi.waitFor(() => expect(root.querySelector(".status-empty")).not.toBeNull());
    expect(filter().value).toBe("si");
    expect(Array.from(filter().options, (option) => [option.value, option.text])).toEqual([
      ["", "Все"], ["si", "Своя игра (SI)"], ["7o3x", "7o3x"],
    ]);
    filter().value = "7o3x";
    filter().dispatchEvent(new Event("change"));
    await vi.waitFor(() => {
      expect(resolvedPath()).toBe("/tournaments?role=manager&relationship=managed&ruleset=7o3x");
      expect(root.querySelector(".status-empty")).not.toBeNull();
    });
    filter().value = "";
    filter().dispatchEvent(new Event("change"));
    await vi.waitFor(() => expect(resolvedPath()).toBe("/tournaments?role=manager&relationship=managed"));
  });

  it("selects a managed tournament with the authoritative navigation version", async () => {
    window.history.replaceState({}, "", "/tournaments?role=manager&relationship=managed");
    const platform = new FakePlatform();
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "ru" }),
      )
      .mockResolvedValueOnce(
        response({
          locale: "ru",
          authorization: { allowed: true },
          resource: {
            kind: "tournaments",
            state: "ready",
            role: "manager",
            navigation_version: 7,
            total: 1,
            items: [{
              id: "00000000-0000-0000-0000-000000000002",
              name: "Кубок",
              slug: "cup",
              status: "active",
              phase: "ongoing",
              visibility: "private",
              language: "ru",
              payment_type: "free",
              pricing_plans: [],
              registration_open: false,
              authors: [],
              type_key: "classic",
              type_version: 1,
              ruleset_key: "si",
              ruleset_version: 1,
              managed: true,
              policy_version: 1,
              available_actions: ["info", "select_manager"],
            }],
          },
        }),
      )
      .mockResolvedValueOnce(response({ ok: true }));
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), platform, false);

    shell.start();
    await vi.waitFor(() => expect(root.querySelector("h2")?.textContent).toBe("Кубок"));
    const select = Array.from(root.querySelectorAll<HTMLButtonElement>(".tournament-actions button"))
      .find((button) => button.textContent === "Выбрать");
    select?.click();

    await vi.waitFor(() => expect(platform.returnToBot).toHaveBeenCalledOnce());
    const request = fetcher.mock.calls[2];
    expect(request?.[0]).toContain("/select");
    expect(JSON.parse(String(request?.[1]?.body))).toEqual({ mode: "manager", expected_version: 7 });
  });

  it("renders manager settings from capabilities and locks competition after finalization", async () => {
    window.history.replaceState({}, "", "/manager/tournaments/opaque-reference/settings");
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" }),
      )
      .mockResolvedValueOnce(
        response({
          locale: "en",
          authorization: { allowed: true },
          resource: {
            kind: "manager_settings",
            state: "ready",
            settings_version: 3,
            finalized_at: "2026-09-03T12:00:00Z",
            registration_enabled: false,
            ignore_late_registrations: true,
            available_actions: ["update_metadata", "update_policy"],
            type_options: ["classic", "ladder"],
            ruleset_options: ["si"],
            policies: { observing: "forbidden" },
            default_parameters: { theme_count: 5 },
            player_mutable_parameters: ["theme_count"],
            author_names: ["Author One"],
            authors: [{ id: "00000000-0000-0000-0000-000000000004", display_name: "Author One" }],
            setting_descriptors: [
              { name: "theme_count", value_type: "integer", description_key: "ruleset.si.theme_count.description", value: 5, options: [] },
              { name: "question_values", value_type: "array", description_key: "ruleset.si.question_values.description", value: [10, 20], options: [] },
            ],
            policy_descriptors: [
              { name: "observing", value_type: "enum", description_key: "policy.observing.description", value: "forbidden", options: ["unlimited", "burnt-only", "forbidden"] },
              { name: "packets_per_lobby", value_type: "enum", description_key: "policy.packets_per_lobby.description", value: "one", options: ["one", "any"] },
              { name: "packets_discoverable_by_default", value_type: "boolean", description_key: "policy.packets_discoverable_by_default.description", value: true, options: [] },
              { name: "packets_playable_by_default", value_type: "boolean", description_key: "policy.packets_playable_by_default.description", value: false, options: [] },
              { name: "packets_readable_by_default", value_type: "boolean", description_key: "policy.packets_readable_by_default.description", value: false, options: [] },
              { name: "member_uploads", value_type: "boolean", description_key: "policy.member_uploads.description", value: false, options: [] },
            ],
            registration_requirements: [],
            packet_assignment_count: 2,
            membership_count: 10,
            manager_count: 2,
            classic: { players: [], schemes: [{ id: "groups-9-4", kind: "groups", size: 9, round_count: 4 }],
              stages: [{ kind: "first", stage_type: "groups", scheme_key: "groups-9-4", started_at: "2026-09-01", completed_at: null,
                seeds: [], place_points: ["4", "3", "2", "1"], score_multiplier: "0.02", rounds: [], standings: [] }] },
            tournament: {
              id: "00000000-0000-0000-0000-000000000003",
              name: "Managed Cup",
              slug: "managed-cup",
              status: "active",
              phase: "ongoing",
              visibility: "private",
              language: "en",
              payment_type: "one-time",
              pricing_plans: [{
                name: "Standard",
                prices: [
                  { amount: 100, currency: "RUB" },
                  { amount: 2, currency: "USD" },
                ],
              }],
              registration_open: true,
              authors: ["Author One"],
              type_key: "classic",
              type_version: 1,
              ruleset_key: "si",
              ruleset_version: 1,
              managed: true,
              policy_version: 2,
              settings_version: 3,
              available_actions: ["info", "select_manager"],
            },
          },
        }),
      );
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();

    await vi.waitFor(() => expect(root.querySelector("form.settings-form")).not.toBeNull());
    expect(root.querySelector<HTMLSelectElement>("[name=type_key]")?.disabled).toBe(true);
    expect(root.querySelector<HTMLFieldSetElement>(".classic-settings fieldset")?.disabled).toBe(true);
    expect(root.querySelectorAll(".classic-settings fieldset")).toHaveLength(2);
    expect(root.textContent).toContain("Tournament type and ruleset were locked");
    const registration = root.querySelector<HTMLInputElement>("[name=registration_open]")!;
    expect(root.querySelector("[name=registration_available]")).toBeNull();
    expect(registration.checked).toBe(false);
    registration.checked = true;
    root.querySelector<HTMLInputElement>("[name=registration_starts_at]")!.value = "2026-09-12T12:00";
    root.querySelector<HTMLInputElement>("[name=registration_ends_at]")!.value = "2026-09-12T13:00";
    const playoffSettings = root.querySelectorAll(".classic-settings fieldset")[1]!;
    expect(playoffSettings.textContent).not.toContain("Place points");
    expect(playoffSettings.querySelectorAll("input")).toHaveLength(0);
    expect(playoffSettings.querySelector("button")!.classList.contains("primary-button")).toBe(true);
    expect(root.querySelector<HTMLInputElement>("[name=ignore_late_registrations]")?.checked).toBe(true);
    expect(root.querySelectorAll("textarea")).toHaveLength(2);
    expect(root.querySelector<HTMLTextAreaElement>("[name=description]")?.value).toBe("");
    expect(root.querySelector<HTMLTextAreaElement>("[name=organizer_contacts]")?.value).toBe("");
    expect(root.querySelector<HTMLInputElement>("[name=channel]")?.value).toBe("");
    expect(root.querySelector("[name='setting:theme_count']")).not.toBeNull();
    expect(root.querySelector("[name='setting:question_values']")?.getAttribute("type")).toBe("text");
    expect(root.querySelector("[name=author_ids]")?.getAttribute("value")).toBe("00000000-0000-0000-0000-000000000004");
    expect(root.textContent).toContain("Add pricing plan");
    expect(root.querySelectorAll("[data-pricing-plan]")).toHaveLength(1);
    expect(root.querySelectorAll(".pricing-price-row")).toHaveLength(2);
    const addPrice = Array.from(root.querySelectorAll<HTMLButtonElement>("button"))
      .find((button) => button.textContent === "Add price");
    addPrice?.click();
    expect(root.querySelectorAll(".pricing-price-row")).toHaveLength(3);
    const settingPanels = root.querySelectorAll<HTMLElement>(".descriptor-category-group:first-of-type .descriptor-panel");
    expect(Array.from(settingPanels).filter((panel) => !panel.hidden)).toHaveLength(1);
    expect(root.querySelector(".setting-demo")).toBeNull();
    expect(root.textContent).not.toContain("Management overview");
    expect(root.querySelector(".danger-button")).toBeNull();
    expect(fetcher.mock.calls[1]?.[0]).toContain("opaque-reference");
    for (const [name, defaultValue] of [
      ["packets_discoverable_by_default", true],
      ["packets_playable_by_default", false],
      ["packets_readable_by_default", false],
      ["member_uploads", false],
    ] as const) {
      const control = root.querySelector<HTMLInputElement>(`[name='policy:${name}']`);
      expect(control?.type).toBe("checkbox");
      expect(control?.checked).toBe(defaultValue);
      control!.checked = !defaultValue;
    }
    expect(root.textContent).toContain("Packets discoverable by default");
    expect(root.textContent).toContain("Packets playable by default");
    expect(root.textContent).toContain("Packets readable by default");
    expect(root.textContent).toContain("Community packet uploads");
    const packetsPerLobby = root.querySelector<HTMLSelectElement>("[name='policy:packets_per_lobby']")!;
    expect(packetsPerLobby.value).toBe("one");
    expect(Array.from(packetsPerLobby.options).map((option) => option.textContent)).toEqual([
      "Only one", "Any amount",
    ]);
    packetsPerLobby.value = "any";
    packetsPerLobby.dispatchEvent(new Event("change", { bubbles: true }));
    const addRequirement = Array.from(root.querySelectorAll<HTMLButtonElement>("button"))
      .find((button) => button.textContent === "Add requirement")!;
    addRequirement.click();
    addRequirement.click();
    root.querySelectorAll<HTMLElement>("[data-requirement]")[1]!.querySelector("button")!.click();
    root.querySelector<HTMLSelectElement>('[name="requirement_kind"]')!.value = "has-not-played-tournament";
    root.querySelector<HTMLInputElement>('[name="requirement_target"]')!.value = "00000000-0000-0000-0000-000000000008";
    root.querySelector<HTMLInputElement>('[name="requirement_message"]')!.value = "New players only";
    fetcher.mockRejectedValueOnce(new Error("Offline"));
    root.querySelector<HTMLFormElement>("form.settings-form")!.dispatchEvent(new Event("submit", { cancelable: true }));
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(3));
    const saved = JSON.parse(String(fetcher.mock.calls[2]?.[1]?.body));
    expect(saved.registration_open).toBe(true);
    expect(saved.registration_requirements).toEqual([{
      kind: "has-not-played-tournament",
      target_id: "00000000-0000-0000-0000-000000000008",
      failure_message: "New players only",
    }]);
    expect(saved.registration_open_override).toBeUndefined();
    expect(saved.registration_starts_at).toBe(new Date("2026-09-12T12:00").toISOString());
    expect(saved.registration_ends_at).toBe(new Date("2026-09-12T13:00").toISOString());
    expect(saved.policies).toMatchObject({
      packets_discoverable_by_default: false,
      packets_playable_by_default: true,
      packets_readable_by_default: true,
      member_uploads: true,
      packets_per_lobby: "any",
    });
    const managementButton = Array.from(root.querySelectorAll<HTMLButtonElement>("button"))
      .find((button) => button.textContent === "Tournament management")!;
    expect(managementButton.type).toBe("button");
    managementButton.click();
    expect(window.location.pathname).toBe("/manager/tournaments/opaque-reference/management");
  });

  it.each(["classic", "ladder"])("renders %s tournament management sections and packet access", async (typeKey) => {
    window.history.replaceState({}, "", "/manager/tournaments/opaque-reference/management");
    const payload = {
          locale: "en",
          authorization: { allowed: true },
          resource: {
            kind: "manager_management",
            state: "ready",
            sections: ["general", "registrations", "packet_accessibility", "packet_management"],
            settings_version: 4,
            finalized_at: null,
            registration_scheduled_open: false,
            registration_open: false,
            registration_open_override: null,
            registration_count: 1,
            approved_count: 0,
            participant_count: 1,
            packet_count: 1,
            available_actions: ["finalize", "registration_decide", "packet_access", "packet_management"],
            registrations: [{
              player_id: "player-1",
              display_name: "Ada",
              real_name: "Ada Lovelace",
              status: "registered",
              registered_at: "2026-09-04T12:00:00Z",
              available_actions: ["approve", "reject"],
            }],
            packets: [{
              assignment_id: "assignment-1",
              packet_id: "packet-1",
              name: "Final packet",
              version: 2,
              player_access: [{
                player_id: "player-2",
                display_name: "Grace",
                playable: true,
                discoverable: false,
                readable: false,
              }],
            }, {
              assignment_id: "assignment-2", packet_id: "packet-2", name: "Second packet", version: 1,
              player_access: [{ player_id: "player-3", display_name: "Second player",
                playable: false, discoverable: false, readable: false }],
            }],
            tournament: {
              id: "tournament-1",
              name: "Managed Cup",
              slug: "managed-cup",
              status: "active",
              phase: "ongoing",
              visibility: "private",
              language: "en",
              payment_type: "free",
              pricing_plans: [],
              registration_open: false,
              authors: [],
              type_key: typeKey,
              type_version: 1,
              ruleset_key: "si",
              ruleset_version: 1,
              managed: true,
              policy_version: 1,
              available_actions: [],
            },
          },
        };
    const fetcher = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" }))
      .mockResolvedValueOnce(response(payload));
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();

    await vi.waitFor(() => expect(root.querySelector("[data-section=general]")).not.toBeNull());
    expect(root.querySelectorAll(".management-section-nav button")).toHaveLength(4);
    expect(root.querySelectorAll(".management-section")).toHaveLength(1);
    expect(root.querySelector("[data-section=general]")).not.toBeNull();
    expect(root.textContent).not.toContain("Ada Lovelace");
    const settingsButton = Array.from(root.querySelectorAll<HTMLButtonElement>("[data-section=general] button"))
      .find((button) => button.textContent === "Tournament settings")!;
    expect(settingsButton.type).toBe("button");
    const navigate = vi.spyOn(Router.prototype, "navigate").mockImplementation(() => {});
    settingsButton.click();
    expect(navigate).toHaveBeenCalledWith("/manager/tournaments/opaque-reference/settings");
    navigate.mockRestore();

    const registrationsButton = Array.from(root.querySelectorAll<HTMLButtonElement>(".management-section-nav button"))
      .find((button) => button.textContent === "Registrations");
    registrationsButton?.click();
    expect(root.querySelectorAll(".management-section")).toHaveLength(1);
    expect(root.querySelector("[data-section=registrations]")).not.toBeNull();
    expect(root.textContent).toContain("Ada Lovelace");

    const accessibilityButton = Array.from(root.querySelectorAll<HTMLButtonElement>(".management-section-nav button"))
      .find((button) => button.textContent === "Packet accessibility");
    accessibilityButton?.click();
    expect(root.querySelectorAll(".management-section")).toHaveLength(1);
    expect(root.querySelector("[data-section=packet_accessibility]")).not.toBeNull();
    expect(root.textContent).toContain("Final packet · v2");
    expect(root.textContent).toContain("Set for all");
    expect(root.querySelectorAll(".packet-access-table input[type=checkbox]")).toHaveLength(typeKey === "classic" ? 2 : 6);

    const picker = root.querySelector<HTMLSelectElement>(".packet-accessibility select")!;
    picker.value = "assignment-2";
    picker.dispatchEvent(new Event("change"));
    for (const right of typeKey === "classic" ? ["readable"] : ["playable", "readable"]) {
      const previousPicker = root.querySelector(".packet-accessibility select");
      const player = payload.resource.packets[1]!.player_access[0]!;
      Object.assign(player, { [right]: true });
      fetcher.mockResolvedValueOnce(response(payload.resource));
      root.querySelector<HTMLInputElement>(`.packet-access-table tbody tr:last-child input[aria-label="${right === "playable" ? "Playable" : "Readable"}"]`)!.click();
      await vi.waitFor(() => expect(root.querySelector(".packet-accessibility select")).not.toBe(previousPicker));
      await vi.waitFor(() => expect(JSON.parse(String(fetcher.mock.calls.at(-1)?.[1]?.body))).toMatchObject({
        assignment_id: "assignment-2", right, enabled: true,
      }));
      expect(root.querySelector<HTMLSelectElement>(".packet-accessibility select")!.value).toBe("assignment-2");
      expect(root.querySelector(".packet-access-table")?.textContent).toContain("Second player");
    }

    const managementButton = Array.from(root.querySelectorAll<HTMLButtonElement>(".management-section-nav button"))
      .find((button) => button.textContent === "Packet management");
    managementButton?.click();
    expect(root.querySelector(".lobby-packet-card h3")?.textContent).toBe("Final packet");
    expect(Array.from(root.querySelectorAll(".lobby-packet-card:first-child button")).map((button) => button.textContent))
      .toEqual(["Modify", "Reupload", "Release", "Delete"]);
    expect(root.querySelector(".lobby-packet-card")?.textContent).toContain("packet-1");
    const addExisting = Array.from(root.querySelectorAll<HTMLButtonElement>("button"))
      .find((button) => button.textContent === "Add existing packet")!;
    addExisting.click();
    const dialog = document.querySelector<HTMLDialogElement>("dialog")!;
    const packetInput = dialog.querySelector("input")!;
    packetInput.value = "existing-packet";
    fetcher.mockResolvedValueOnce(response({ packet_id: "existing-packet", packet_version_id: "version-1",
      name: "Shared packet", year: 2026, lead_author: "Author", authors: ["Author"], theme_count: 8, question_count: 40 }));
    dialog.querySelector<HTMLButtonElement>("button[type=submit]")!.click();
    await vi.waitFor(() => expect(dialog.textContent).toContain("Shared packet"));
    expect(fetcher.mock.calls.at(-1)?.[0]).toContain("/existing-packets/preview");
    expect(dialog.textContent).toContain("Confirm adding packet");
    expect(packetInput.disabled).toBe(true);
    const callsBeforeCancel = fetcher.mock.calls.length;
    dialog.querySelector<HTMLButtonElement>("button[type=button]")!.click();
    expect(document.querySelector("dialog")).toBeNull();
    expect(fetcher.mock.calls.length).toBe(callsBeforeCancel);

    addExisting.click();
    const confirmDialog = document.querySelector<HTMLDialogElement>("dialog")!;
    confirmDialog.querySelector("input")!.value = "existing-packet";
    fetcher.mockResolvedValueOnce(response({ packet_id: "existing-packet", packet_version_id: "version-1",
      name: "Shared packet", year: null, lead_author: "", authors: [], theme_count: 8, question_count: 40 }));
    confirmDialog.querySelector<HTMLButtonElement>("button[type=submit]")!.click();
    await vi.waitFor(() => expect(confirmDialog.textContent).toContain("Shared packet"));
    fetcher.mockResolvedValueOnce(response({ error: { code: "stale_write" } }, 409));
    confirmDialog.querySelector<HTMLButtonElement>("button[type=submit]")!.click();
    await vi.waitFor(() => expect(confirmDialog.querySelector("input")!.disabled).toBe(false));
    expect(fetcher.mock.calls.at(-1)?.[0]).toContain("/existing-packets/add");
    expect(JSON.parse(String(fetcher.mock.calls.at(-1)?.[1]?.body))).toEqual({
      packet_id: "existing-packet", expected_version_id: "version-1", include_player_access: false,
    });
    confirmDialog.querySelector<HTMLButtonElement>("button[type=button]")!.click();
    const question = { value: 10, text: "Question", answer: "Answer", accepted_answers: [],
      commentary: "", source: "", form: "", author: "", authors: [] };
    fetcher.mockResolvedValueOnce(response({
      assignment_id: "assignment-1", version: 2, errors: [], warnings: [],
      field_author_ids: { lead_author: "ada", "themes.0.authors": ["ada"], "themes.0.questions.0.authors": [],
        "themes.1.authors": ["ada"], "themes.1.questions.0.authors": [] },
      associated_authors: [{ author_id: "ada", display_name: "Ada" }],
      packet: { name: "Final packet", language: "en", year: 2026, lead_author: "Ada",
        themes: [{ name: "First", author: "Ada", authors: ["Ada"], questions: [question] },
          { name: "Second", author: "Ada", authors: ["Ada"], questions: [question] }] },
      editor: { packet_fields: ["name", "year", "language", "lead_author"],
        theme_fields: ["name", "authors"], question_fields: ["value", "text", "answer", "accepted_answers", "authors"] },
    }));
    Array.from(root.querySelectorAll<HTMLButtonElement>(".lobby-packet-card button"))
      .find((button) => button.textContent === "Modify")!.click();
    await vi.waitFor(() => expect(root.querySelector("form.packet-editor")).not.toBeNull());
    expect(root.querySelector<HTMLInputElement>("[data-field=name]")!.disabled).toBe(true);
    const answer = root.querySelector<HTMLTextAreaElement>("[data-question-field=answer]")!;
    expect(answer.disabled).toBe(true);
    expect(root.querySelector<HTMLSelectElement>(".packet-field-author select")!.closest("fieldset")!.disabled).toBe(true);
    expect(root.querySelector("[data-field=name]")!.parentElement!.querySelectorAll(".packet-change-button")).toHaveLength(1);
    answer.parentElement!.querySelector<HTMLButtonElement>(".is-substitution")!.click();
    expect(answer.disabled).toBe(false);
    expect(answer.parentElement!.querySelector(".is-substitution")!.getAttribute("aria-pressed")).toBe("true");
    answer.value = "Replacement answer";
    const themeAuthors = root.querySelector<HTMLTextAreaElement>("[data-theme-field=authors]")!;
    expect(themeAuthors.disabled).toBe(true);
    themeAuthors.parentElement!.querySelector<HTMLButtonElement>(".is-correction")!.click();
    themeAuthors.value = "Ada\nGrace";
    themeAuthors.dispatchEvent(new Event("input", { bubbles: true }));
    themeAuthors.dispatchEvent(new Event("change", { bubbles: true }));
    expect(themeAuthors.parentElement!.querySelectorAll(".packet-author-picker")).toHaveLength(2);
    const questionAuthors = root.querySelector<HTMLTextAreaElement>("[data-question-field=authors]")!;
    expect(questionAuthors.value).toBe("");
    questionAuthors.parentElement!.querySelector<HTMLButtonElement>(".is-correction")!.click();
    questionAuthors.value = "Independent Writer";
    questionAuthors.dispatchEvent(new Event("input", { bubbles: true }));
    questionAuthors.dispatchEvent(new Event("change", { bubbles: true }));
    Array.from(root.querySelectorAll<HTMLButtonElement>(".packet-page-nav button"))
      .find((button) => button.textContent === "Next")!.click();
    Array.from(root.querySelectorAll<HTMLButtonElement>(".packet-page-nav button"))
      .find((button) => button.textContent === "Previous")!.click();
    expect(root.querySelector<HTMLTextAreaElement>("[data-question-field=answer]")!.value).toBe("Replacement answer");
    expect(root.querySelector<HTMLTextAreaElement>("[data-question-field=answer]")!.disabled).toBe(false);
    expect(root.querySelector<HTMLTextAreaElement>("[data-question-field=text]")!.disabled).toBe(true);
    const callsBeforeSave = fetcher.mock.calls.length;
    fetcher.mockResolvedValueOnce(response({ error: { code: "validation_failed" } }, 422));
    root.querySelector<HTMLFormElement>("form.packet-editor")!.requestSubmit();
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(callsBeforeSave + 1));
    expect(fetcher.mock.calls.at(-1)?.[0]).toBe("/api/miniapp/manager/tournaments/opaque-reference/packets/assignment-1/save");
    const saved = JSON.parse(String(fetcher.mock.calls.at(-1)?.[1]?.body));
    expect(saved.changes).toEqual({ "themes.0.questions.0.answer": "substitution",
      "themes.0.authors": "correction", "themes.0.questions.0.authors": "correction" });
    expect(saved.content.themes[0].questions[0].answer).toBe("Replacement answer");
    expect(saved.content.themes[0].authors).toEqual(["Ada", "Grace"]);
    expect(saved.content.themes[0].questions[0].authors).toEqual(["Independent Writer"]);
    expect(saved.content.themes[1].questions[0].authors).toEqual([]);
    expect(saved.field_author_ids["themes.0.authors"]).toEqual(["ada", null]);
    expect(saved.field_author_ids["themes.0.questions.0.authors"]).toEqual([null]);
  });

  it("filters and sorts manager packet management cards and persists filters", async () => {
    window.history.replaceState({}, "", "/manager/tournaments/opaque-reference/management");
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" }),
      )
      .mockResolvedValueOnce(
        response({
          locale: "en",
          authorization: { allowed: true },
          resource: {
            kind: "manager_management",
            state: "ready",
            sections: ["general", "packet_management"],
            settings_version: 1,
            finalized_at: null,
            registration_scheduled_open: false,
            registration_open: false,
            registration_open_override: null,
            registration_count: 0,
            approved_count: 0,
            participant_count: 0,
            packet_count: 3,
            available_actions: ["packet_management"],
            registrations: [],
            packets: [
              { assignment_id: "a-1", packet_id: "p-1", name: "Zulu packet", version: 1, year: 2019,
                published_at: "2023-05-01T00:00:00Z", lead_author: "Anna", authors: ["Anna"], player_access: [] },
              { assignment_id: "a-2", packet_id: "p-2", name: "Alpha packet", version: 1, year: 2021,
                published_at: "2024-05-01T00:00:00Z", lead_author: "Boris", authors: ["Boris"], player_access: [] },
              { assignment_id: "a-3", packet_id: "p-3", name: "Mike packet", version: 1, year: 2020,
                published_at: "2025-05-01T00:00:00Z", lead_author: "Carol", authors: ["Carol"], player_access: [] },
              { assignment_id: "a-4", packet_id: "p-4", name: "No year packet", version: 1, year: null,
                published_at: "2023-05-01T00:00:00Z", lead_author: "Dana", authors: ["Dana"], player_access: [] },
            ],
            tournament: {
              id: "tournament-1",
              name: "Managed Cup",
              slug: "managed-cup",
              status: "active",
              phase: "ongoing",
              visibility: "private",
              language: "en",
              payment_type: "free",
              pricing_plans: [],
              registration_open: false,
              authors: [],
              type_key: "ladder",
              type_version: 1,
              ruleset_key: "si",
              ruleset_version: 1,
              managed: true,
              policy_version: 1,
              available_actions: [],
            },
          },
        }),
      );
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();

    await vi.waitFor(() => expect(root.querySelector("[data-section=general]")).not.toBeNull());
    const managementButton = Array.from(root.querySelectorAll<HTMLButtonElement>(".management-section-nav button"))
      .find((button) => button.textContent === "Packet management")!;
    managementButton.click();
    const section = root.querySelector<HTMLElement>("[data-section=packet_management]")!;
    const names = (): string[] => Array.from(
      section.querySelectorAll(".lobby-packet-card h3"), (title) => title.textContent ?? "");
    expect(names()).toEqual(["Zulu packet", "Alpha packet", "Mike packet", "No year packet"]);
    const type = (name: string, value: string): void => {
      const field = section.querySelector<HTMLInputElement>(`input[name="${name}"]`)!;
      field.value = value;
      field.dispatchEvent(new Event("input", { bubbles: true }));
    };

    type("name", "alpha");
    expect(names()).toEqual(["Alpha packet"]);
    expect(JSON.parse(sessionStorage.getItem("sitg:miniapp:filters:manager_management_packets") ?? "{}").name).toBe("alpha");
    type("name", "");

    type("author", "carol");
    expect(names()).toEqual(["Mike packet"]);
    type("author", "");

    type("year_from", "2021");
    expect(names()).toEqual(["Alpha packet"]);
    type("year_from", "");

    type("publication_from", "2025");
    expect(names()).toEqual(["Mike packet"]);
    type("publication_from", "");

    const sort = section.querySelector<HTMLSelectElement>("select[aria-label='Sort packets']")!;
    sort.value = "name";
    sort.dispatchEvent(new Event("change", { bubbles: true }));
    expect(names()).toEqual(["Alpha packet", "Mike packet", "No year packet", "Zulu packet"]);
    sort.value = "name_desc";
    sort.dispatchEvent(new Event("change", { bubbles: true }));
    expect(names()).toEqual(["Zulu packet", "No year packet", "Mike packet", "Alpha packet"]);
    sort.value = "year_asc";
    sort.dispatchEvent(new Event("change", { bubbles: true }));
    expect(names()).toEqual(["Zulu packet", "Mike packet", "Alpha packet", "No year packet"]);
    sort.value = "year_desc";
    sort.dispatchEvent(new Event("change", { bubbles: true }));
    expect(names()).toEqual(["Alpha packet", "Mike packet", "Zulu packet", "No year packet"]);

    type("name", "nothing");
    expect(names()).toEqual([]);
    expect(section.textContent).toContain("No packets match these filters.");

    Array.from(section.querySelectorAll<HTMLButtonElement>("button"))
      .find((button) => button.textContent === "Reset filters")!.click();
    expect(names()).toEqual(["Alpha packet", "Mike packet", "Zulu packet", "No year packet"]);
    expect(section.querySelector<HTMLInputElement>('input[name="name"]')!.value).toBe("");
  });

  it("saves manager-selected Swiss round count, game size, and scoring", async () => {
    window.history.replaceState({}, "", "/manager/tournaments/ref/settings");
    const resource = {
      kind: "manager_settings", state: "ready", settings_version: 4, finalized_at: "2026-09-01",
      available_actions: ["update_metadata"], policies: {}, default_parameters: {},
      player_mutable_parameters: [], author_names: [], authors: [], registration_requirements: [],
      type_options: ["classic"], ruleset_options: ["si"], registration_enabled: false,
      ignore_late_registrations: true, packet_assignment_count: 0, membership_count: 64,
      manager_count: 1, classic: { stages: [], schemes: [], players: [] },
      tournament: { id: "cup", name: "Cup", slug: "cup", description: "", status: "active",
        type_key: "classic", ruleset_key: "si", visibility: "public", language: "en",
        payment_type: "free", pricing_plans: [], authors: [] },
    };
    const mutations: Array<Record<string, any>> = [];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url, options) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01", locale: "en" });
      if (String(url).endsWith("/classic")) {
        mutations.push(JSON.parse(String(options?.body)));
        return response(resource);
      }
      return response({ locale: "en", authorization: { allowed: true }, resource });
    });
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);
    shell.start();
    await vi.waitFor(() => expect(root.querySelector(".classic-settings")).not.toBeNull());
    const first = root.querySelector<HTMLFieldSetElement>(".classic-settings fieldset")!;
    const type = first.querySelector<HTMLSelectElement>("select")!;
    type.value = "swiss";
    type.dispatchEvent(new Event("change"));
    const input = (label: string) => Array.from(first.querySelectorAll("label"))
      .find((item) => item.textContent === label)!.querySelector<HTMLInputElement>("input")!;
    expect(input("Rounds").closest("div")!.hidden).toBe(false);
    input("Rounds").value = "8";
    input("Players per game").value = "3";
    first.querySelector<HTMLButtonElement>("button")!.click();
    await vi.waitFor(() => expect(mutations).toHaveLength(1));
    expect(mutations[0]).toMatchObject({ expected_version: 4, command: "configure", kind: "first",
      values: { stage_type: "swiss", round_count: 8, players_per_game: 3,
        place_points: ["4", "3", "2", "1"], score_multiplier: "0.02" } });
  });

  it("filters ruleset choices by type and resets parameters when the ruleset changes", async () => {
    window.history.replaceState({}, "", "/manager/tournaments/ref/settings");
    const resource = {
      kind: "manager_settings", state: "ready", settings_version: 4, finalized_at: null,
      available_actions: ["update_competition", "update_metadata", "update_policy"],
      policies: {}, default_parameters: { theme_count: 5 }, player_mutable_parameters: ["theme_count"],
      author_names: [], authors: [], registration_requirements: [],
      type_options: ["classic", "ladder"], ruleset_options: ["7o3x", "si"],
      type_ruleset_options: [
        { key: "classic", name: "Classic", rulesets: ["si"] },
        { key: "ladder", name: "Ladder", rulesets: ["7o3x", "si"] },
      ],
      registration_enabled: false, ignore_late_registrations: true,
      packet_assignment_count: 0, membership_count: 4, manager_count: 1,
      setting_descriptors: [
        { name: "theme_count", value_type: "integer", description_key: "ruleset.si.theme_count.description", value: 5, options: [] },
      ],
      policy_descriptors: [],
      tournament: { id: "cup", name: "Cup", slug: "cup", description: "", status: "active",
        type_key: "ladder", ruleset_key: "si", visibility: "public", language: "en",
        payment_type: "free", pricing_plans: [], authors: [] },
    };
    const mutations: Array<Record<string, any>> = [];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url, options) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01", locale: "en" });
      if (options?.method === "POST") {
        mutations.push(JSON.parse(String(options.body)));
        return response(resource);
      }
      return response({ locale: "en", authorization: { allowed: true }, resource });
    });
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);
    shell.start();
    await vi.waitFor(() => expect(root.querySelector("form.settings-form")).not.toBeNull());

    const typeSelect = root.querySelector<HTMLSelectElement>("[name=type_key]")!;
    const rulesetSelect = root.querySelector<HTMLSelectElement>("[name=game_ruleset_key]")!;
    const optionValues = (select: HTMLSelectElement): string[] =>
      Array.from(select.options, (option) => option.value);

    // Ladder offers both server-provided rulesets; Classic keeps 7o3x unavailable.
    expect(typeSelect.disabled).toBe(false);
    expect(optionValues(rulesetSelect)).toEqual(["7o3x", "si"]);
    typeSelect.value = "classic";
    typeSelect.dispatchEvent(new Event("change"));
    expect(optionValues(rulesetSelect)).toEqual(["si"]);
    typeSelect.value = "ladder";
    typeSelect.dispatchEvent(new Event("change"));
    expect(optionValues(rulesetSelect)).toEqual(["7o3x", "si"]);

    // Switching to 7o3x surfaces the reset note and submits no stale SI parameters.
    rulesetSelect.value = "7o3x";
    rulesetSelect.dispatchEvent(new Event("change"));
    expect(root.textContent).toContain("Changing the ruleset resets the gameplay settings");
    root.querySelector<HTMLFormElement>("form.settings-form")!.requestSubmit();
    await vi.waitFor(() => expect(mutations).toHaveLength(1));
    expect(mutations[0]).toMatchObject({
      game_ruleset_key: "7o3x", type_key: "ladder",
      default_parameters: {}, player_mutable_parameters: [],
    });
  });

  it("saves Classic round access, manual seeding, and stage starts with current versions", async () => {
    window.history.replaceState({}, "", "/manager/tournaments/ref/management");
    const stage = { kind: "first", stage_type: "groups", scheme_key: "groups-9-4", started_at: null as string | null,
      completed_at: null, seeds: [] as Array<Array<string | null>>, place_points: ["4", "3", "2", "1"], score_multiplier: "0.02", standings: [],
      rounds: [{ id: "round-1", number: 1, assignment_id: null, discoverable: true, playable: true, start_deadline: null, packet_locked: false, matches: [] }] };
    const resource = { kind: "manager_management", state: "ready", settings_version: 4, finalized_at: "2026-09-01",
      registration_scheduled_open: false, registration_open: false, registration_open_override: false,
      registration_count: 1, approved_count: 1, participant_count: 1, packet_count: 1, registrations: [],
      sections: ["general", "packet_accessibility", "packet_management", "first_stage", "playoff_stage", "first_round_seeding"],
      available_actions: ["packet_access", "registration_override", "mark_finished"],
      tournament: { id: "cup", name: "Cup", status: "active", type_key: "classic", ruleset_key: "si" },
      packets: [{ assignment_id: "packet-1", packet_id: "logical-1", name: "Round packet", version: 1, player_access: [] }],
      classic: { stages: [stage], players: [{ id: "player-1", name: "Ada" }], schemes: [{ id: "groups-9-4", kind: "groups", size: 9, round_count: 4 }] } };
    const mutations: Array<Record<string, any>> = [];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url, options) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01", locale: "en" });
      if (String(url).endsWith("/classic")) {
        const body = JSON.parse(String(options?.body));
        mutations.push(body);
        resource.settings_version++;
        if (body.command === "seed") stage.seeds = body.values.mode === "automatic" ? [["player-1", ...Array(8).fill(null)]] : body.values.seeds;
        if (body.command === "start") stage.started_at = "2026-09-11";
        return response(resource);
      }
      return response({ locale: "en", authorization: { allowed: true }, resource });
    });
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);
    const button = (label: string) => Array.from(root.querySelectorAll<HTMLButtonElement>("button")).find((b) => b.textContent === label)!;
    shell.start();
    await vi.waitFor(() => expect(button("Start first stage")).toBeDefined());
    expect(button("Start first stage").disabled).toBe(false);
    button("First stage management").click();
    root.querySelector<HTMLSelectElement>(".classic-rounds select")!.value = "packet-1";
    const switches = root.querySelectorAll<HTMLInputElement>(".classic-rounds input[type=checkbox]");
    switches.forEach((s) => { expect(s.disabled).toBe(true); expect(s.checked).toBe(true); });
    expect(root.querySelector(".classic-rounds [role=status]")?.textContent).toBe(
      "Start this stage before making its packets discoverable or playable.",
    );
    expect(button("Save round").classList.contains("primary-button")).toBe(true);
    root.querySelector<HTMLInputElement>(".classic-rounds input[type=datetime-local]")!.value = "2026-10-01T12:00";
    button("Save round").click();
    await vi.waitFor(() => expect(mutations).toHaveLength(1));
    expect(mutations[0]).toMatchObject({ expected_version: 4, command: "round", kind: "first",
      values: { round_id: "round-1", assignment_id: "packet-1",
        start_deadline: new Date("2026-10-01T12:00").toISOString() } });
    await vi.waitFor(() => expect(button("First round seeding")?.disabled).toBe(false));
    button("First round seeding").click();
    expect(button("Automatic seeding").classList.contains("secondary-button")).toBe(true);
    button("Automatic seeding").click();
    await vi.waitFor(() => expect(root.querySelector("[data-seat='0:0']")?.textContent).toContain("Ada"));
    root.querySelector<HTMLButtonElement>("[data-seat='0:1']")!.click();
    document.querySelector<HTMLButtonElement>(".seeding-picker [data-player-id='player-1']")!.click();
    button("Save manual seeding").click();
    await vi.waitFor(() => expect(mutations).toHaveLength(3));
    expect(mutations[2]).toMatchObject({ expected_version: 6, command: "seed", values: { mode: "manual", seeds: [[null, "player-1", ...Array(7).fill(null)]] } });
    await vi.waitFor(() => expect(button("General")?.disabled).toBe(false));
    button("General").click();
    button("Start first stage").click();
    await vi.waitFor(() => expect(mutations).toHaveLength(4));
    expect(mutations[3]).toMatchObject({ command: "start", kind: "first", expected_version: 7 });
    await vi.waitFor(() => expect(button("Start first stage")?.disabled).toBe(true));
    button("First stage management").click();
    expect(root.querySelector(".classic-rounds [role=status]")).toBeNull();
    root.querySelectorAll<HTMLInputElement>(".classic-rounds input[type=checkbox]").forEach((s) => {
      expect(s.disabled).toBe(false);
      s.checked = true;
      s.dispatchEvent(new Event("change"));
    });
    button("Save round").click();
    await vi.waitFor(() => expect(mutations).toHaveLength(5));
    expect(mutations[4]).toMatchObject({ expected_version: 8, command: "round", kind: "first",
      values: { discoverable: true, playable: true } });
    await vi.waitFor(() => expect(button("Game statuses")?.disabled).toBe(false));
    expect(button("Use packet defaults")).toBeUndefined();
    button("Game statuses").click();
    expect(document.querySelector("dialog")?.textContent).toContain("Game statuses");
  });

  it.each(["classic", "ladder"])("shows current registration and packet defaults for %s", async (typeKey) => {
    window.history.replaceState({}, "", "/manager/tournaments/ref/management");
    const resource = {
      kind: "manager_management", state: "ready", settings_version: 1, finalized_at: "2026-09-01",
      registration_open: true, registration_scheduled_open: true, registration_open_override: null,
      registration_count: 0, approved_count: 0, participant_count: 0, packet_count: 1,
      registrations: [], sections: ["general", "packet_accessibility", "packet_management"],
      available_actions: ["registration_override", "packet_access", ...(typeKey === "ladder" ? ["start_tournament"] : [])],
      tournament: { id: "cup", name: "Cup", type_key: typeKey, status: "active", actual_starts_at: null as string | null },
      packets: [{ assignment_id: "packet-1", packet_id: "logical-1", name: "Packet", player_access: [],
        library_viewing_rule: "after-play",
        default_access: { playable: true, discoverable: true, readable: true } }],
    };
    const mutations: Array<{ url: string; body: any }> = [];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url, options) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01", locale: "en" });
      if (options?.method === "POST") {
        const body = JSON.parse(String(options.body));
        mutations.push({ url: String(url), body });
        resource.settings_version++;
        if (String(url).endsWith("/start")) {
          resource.tournament.actual_starts_at = "2026-09-12";
          resource.available_actions = resource.available_actions.filter((a) => a !== "start_tournament");
        } else if (body.scope === "default") {
          resource.packets[0]!.default_access[body.right as "playable" | "discoverable" | "readable"] = body.enabled;
        } else if (body.right === "library_viewing_rule") resource.packets[0]!.library_viewing_rule = body.library_viewing_rule;
        else resource.registration_open = body.registration_open;
        return response(resource);
      }
      return response({ locale: "en", authorization: { allowed: true }, resource });
    });
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed", fetcher), new Router(), new FakePlatform(), false);
    shell.start();
    const button = (label: string) => Array.from(root.querySelectorAll<HTMLButtonElement>("button")).find((b) => b.textContent === label);
    await vi.waitFor(() => expect(root.querySelector("[role=switch]")).not.toBeNull());
    expect(root.querySelector<HTMLInputElement>("[role=switch]")!.checked).toBe(true);
    if (typeKey === "ladder") {
      button("Start tournament")!.click();
      await vi.waitFor(() => expect(button("Tournament started")?.disabled).toBe(true));
      expect(mutations[0]).toMatchObject({ url: "/api/miniapp/manager/tournaments/ref/start", body: { expected_version: 1 } });
    } else expect(button("Start tournament")).toBeUndefined();
    const toggle = root.querySelector<HTMLInputElement>("[role=switch]")!;
    toggle.checked = false;
    toggle.dispatchEvent(new Event("change"));
    await vi.waitFor(() => expect(resource.registration_open).toBe(false));
    await vi.waitFor(() => expect(button("Packet accessibility")?.disabled).toBe(false));
    expect(mutations.at(-1)?.body.registration_open).toBe(false);
    button("Packet accessibility")!.click();
    const defaults = root.querySelectorAll<HTMLInputElement>(".set-all-row input");
    expect(defaults).toHaveLength(typeKey === "classic" ? 1 : 3);
    defaults.forEach((input) => expect(input.checked).toBe(true));
    expect(root.querySelector(".packet-access-table-classic") !== null).toBe(typeKey === "classic");
    button("Packet management")!.click();
    expect(root.querySelector("[data-packet-id] select")?.parentElement?.textContent)
      .toContain("Library viewing rule");
    const defaultBoxes = root.querySelectorAll<HTMLInputElement>(".packet-default-access input");
    expect(defaultBoxes).toHaveLength(typeKey === "classic" ? 1 : 3);
    defaultBoxes.forEach((input) => expect(input.checked).toBe(true));
    expect(root.querySelector(".packet-default-access")?.previousElementSibling?.textContent)
      .toContain("Default member access");
    const readableDefault = root.querySelector<HTMLInputElement>(
      ".packet-default-access input[aria-label='Readable by default']")!;
    readableDefault.checked = false;
    readableDefault.dispatchEvent(new Event("change"));
    await vi.waitFor(() => expect(resource.packets[0]!.default_access.readable).toBe(false));
    expect(mutations.at(-1)?.body).toMatchObject({
      assignment_id: "packet-1", right: "readable", enabled: false, scope: "default",
    });
    await vi.waitFor(() => expect(
      root.querySelector<HTMLInputElement>(".packet-default-access input[aria-label='Readable by default']")!.checked,
    ).toBe(false));
    const rule = root.querySelector<HTMLSelectElement>("[data-packet-id] select")!;
    expect(rule.value).toBe("after-play");
    expect(Array.from(rule.options, (option) => option.value)).toEqual(["never", "after-play", "anytime"]);
    rule.value = "anytime";
    rule.dispatchEvent(new Event("change"));
    await vi.waitFor(() => expect(resource.packets[0]!.library_viewing_rule).toBe("anytime"));
    expect(mutations.at(-1)?.body).toMatchObject({
      assignment_id: "packet-1", right: "library_viewing_rule", library_viewing_rule: "anytime",
      expected_version: resource.settings_version - 1,
    });
  });

  it("associates packet authors, creates a lead author, and preserves theme edits", async () => {
    window.history.replaceState({}, "", "/manager/packets/opaque-reference/edit");
    const question = (text: string) => ({
      value: 10,
      form: "",
      text,
      answer: "Old answer",
      accepted_answers: [],
      rejected_answers: [],
      commentary: "",
      source: "",
      author: "Ada",
      authors: ["Ada"],
    });
    const resource = {
      kind: "packet_draft",
      state: "ready",
      draft_id: "00000000-0000-0000-0000-000000000010",
      version: 2,
      status: "awaiting_confirmation",
      source_filename: "packet.json",
      ruleset_key: "si",
      ruleset_version: 1,
      errors: [],
      warnings: ["Missing source"],
      can_publish: true,
      can_reject: true,
      packet: {
        name: "Final",
        language: "en",
        lead_author: "Ada",
        year: 2026,
        themes: [
          { name: "Theme one", author: "Ada, Grace", authors: ["Ada", "Grace"], questions: [question("First")] },
          { name: "Theme two", author: "Grace", authors: ["Grace"], questions: [question("Second")] },
        ],
      },
      editor: {
        schema: "si.packet.v1",
        page_collection: "themes",
        packet_fields: ["name", "language", "lead_author", "year"],
        theme_fields: ["name", "authors"],
        question_fields: ["value", "text", "answer", "accepted_answers", "rejected_answers", "commentary", "source", "authors"],
        question_values: [10],
      },
    } as const;
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" }),
      )
      .mockResolvedValueOnce(
        response({ locale: "en", authorization: { allowed: true }, resource }),
      )
      .mockResolvedValueOnce(response({ items: [{ author_id: "registered-ada", display_name: "Ada Lovelace" }] }))
      .mockResolvedValueOnce(response({ author_id: "new-lead", display_name: "New Editor" }))
      .mockResolvedValueOnce(response({ ...resource, version: 3 }));
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();
    await vi.waitFor(() => expect(root.textContent).toContain("Theme one"));
    const answer = root.querySelector<HTMLTextAreaElement>("[data-question-field=answer]");
    expect(answer).not.toBeNull();
    if (answer) answer.value = "New answer";
    const rejected = root.querySelector<HTMLTextAreaElement>("[data-question-field=rejected_answers]");
    expect(rejected).not.toBeNull();
    if (rejected) rejected.value = "Near miss";
    expect(Array.from(root.querySelectorAll("[data-packet-author] h3")).map((item) => item.textContent))
      .toEqual(["Ada", "Grace"]);
    const authorSelect = root.querySelector<HTMLSelectElement>('[data-packet-author="Ada"] select')!;
    authorSelect.dispatchEvent(new Event("focus"));
    await vi.waitFor(() => expect(authorSelect.textContent).toContain("Ada Lovelace"));
    authorSelect.value = "registered-ada";
    authorSelect.dispatchEvent(new Event("change", { bubbles: true }));
    expect(Array.from(root.querySelectorAll<HTMLButtonElement>("button"))
      .find((button) => button.textContent === "Publish packet")?.disabled).toBe(true);

    const createLead = root.querySelector<HTMLButtonElement>("fieldset > .packet-author-picker button")!;
    createLead.click();
    const dialog = document.querySelector<HTMLDialogElement>("dialog")!;
    Object.defineProperty(dialog, "close", { value: () => dialog.remove() });
    dialog.querySelector<HTMLInputElement>('[name="first_name"]')!.value = "New";
    dialog.querySelector<HTMLInputElement>('[name="surname"]')!.value = "Editor";
    dialog.querySelector<HTMLFormElement>("form")!.requestSubmit();
    await vi.waitFor(() => expect(root.querySelector<HTMLInputElement>("[data-field=lead_author]")!.value).toBe("New Editor"));
    expect(fetcher.mock.calls[3]?.[0]).toBe("/api/miniapp/manager/packets/opaque-reference/authors");
    expect(JSON.parse(String(fetcher.mock.calls[3]?.[1]?.body))).toMatchObject({ first_name: "New", surname: "Editor" });
    const next = Array.from(root.querySelectorAll<HTMLButtonElement>(".packet-page-nav button"))
      .find((button) => button.textContent === "Next");
    next?.click();
    expect(root.textContent).toContain("Theme two");
    (root.querySelector("form.packet-editor") as HTMLFormElement).requestSubmit();

    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(5));
    const submitted = JSON.parse(String(fetcher.mock.calls[4]?.[1]?.body));
    expect(submitted.expected_version).toBe(2);
    expect(submitted.content.themes[0].questions[0].answer).toBe("New answer");
    expect(submitted.content.themes[0].questions[0].rejected_answers).toEqual(["Near miss"]);
    expect(submitted.content.themes[0].authors).toEqual(["Ada", "Grace"]);
    expect(submitted.content.themes[0].questions[0].authors).toEqual(["Ada"]);
    expect(submitted.content.themes[1].name).toBe("Theme two");
    expect(submitted.author_bindings).toEqual({ Ada: "registered-ada" });
    expect(submitted.lead_author_id).toBe("new-lead");
    expect(submitted.content.lead_author).toBe("New Editor");
  });

  it("submits a tester link request from the searchable private window", async () => {
    window.history.replaceState({}, "", "/testers/link");
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url, options) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" });
      if (String(url).endsWith("/api/miniapp/tester-links") && options?.method === "POST") {
        return response({ request_id: "request-2", status: "pending" });
      }
      if (String(url).endsWith("/api/miniapp/tester-links")) {
        return response({ items: [], next_cursor: "request-page-2" });
      }
      if (String(url).includes("/api/miniapp/tester-links?cursor=")) {
        return response({ items: [{
          request_id: "request-1", player_id: "player-1", player_nickname: "Alice",
          tester: { tester_id: "tester-1", display_name: "Ivan Tester <b>" },
          status: "pending", request_note: "I tested it", decision_note: null, decided_by_id: null,
          created_at: "2026-09-04T12:00:00Z", decided_at: null, cancelled_at: null,
        }], next_cursor: null });
      }
      if (String(url).endsWith("/testers/mine")) {
        return response({ items: [{ tester_id: "tester-2", display_name: "Old Tester", packets: [{ packet_id: "p-9", name: "Played packet" }] }] });
      }
      if (String(url).includes("/api/miniapp/testers?") && !String(url).includes("cursor=")) {
        return response({ items: [], next_cursor: "search-page-2" });
      }
      if (String(url).includes("/api/miniapp/testers?")) {
        return response({ items: [{
          tester_id: "tester-1", display_name: "Ivan Tester <b>",
          packets: [{ packet_id: "p-1", name: "Autumn Cup packet" }],
        }], next_cursor: null });
      }
      return response({ locale: "en", authorization: { allowed: true }, resource: { state: "empty" } });
    });
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();
    await vi.waitFor(() => expect(root.querySelector("form.settings-form")).not.toBeNull());
    expect(root.textContent).toContain("Ivan Tester <b>");
    expect(root.textContent).toContain("Your linked testers");
    await vi.waitFor(() => expect(root.textContent).toContain("Old Tester"));
    expect(root.textContent).toContain("Played packet");
    const search = root.querySelector<HTMLInputElement>("form input[type=search]")!;
    search.value = "Ivan";
    search.dispatchEvent(new Event("input"));
    await vi.waitFor(() => expect(root.querySelector<HTMLSelectElement>("form select")!.textContent).toContain("Ivan Tester <b>"));
    const select = root.querySelector<HTMLSelectElement>("form select")!;
    select.value = "tester-1";
    select.dispatchEvent(new Event("change", { bubbles: true }));
    expect(root.textContent).toContain("Autumn Cup packet");
    (root.querySelector("form button[type=submit]") as HTMLButtonElement).click();
    await vi.waitFor(() => {
      const call = fetcher.mock.calls.find(([url, options]) =>
        String(url).endsWith("/api/miniapp/tester-links") && options?.method === "POST");
      expect(call).toBeDefined();
      expect(JSON.parse(String(call?.[1]?.body))).toEqual({ tester_id: "tester-1", note: null });
    });
    expect(fetcher.mock.calls.some(([url]) => String(url).includes("/routes/resolve"))).toBe(false);
  });

  it("associates packet testers, registers a namesake, and submits tester bindings", async () => {
    window.history.replaceState({}, "", "/manager/packets/opaque-reference/edit");
    const question = {
      value: 10, form: "", text: "Question", answer: "Answer", accepted_answers: [],
      rejected_answers: [], commentary: "", source: "", author: "Ada", authors: ["Ada"],
    };
    const resource = {
      kind: "packet_draft", state: "ready",
      draft_id: "00000000-0000-0000-0000-000000000011",
      version: 4, status: "awaiting_confirmation", source_filename: "packet.json",
      ruleset_key: "si", ruleset_version: 1, errors: [], warnings: [], can_publish: true, can_reject: true,
      packet: {
        name: "Final", language: "en", lead_author: "Ada", year: 2026,
        themes: [{ name: "Theme one", author: "Ada", authors: ["Ada"], questions: [question] }],
        testers: ["Ivan Tester", "Grace Hopper"],
      },
      editor: {
        schema: "si.packet.v1", page_collection: "themes",
        packet_fields: ["name", "language", "lead_author", "year"],
        theme_fields: ["name", "authors"],
        question_fields: ["value", "text", "answer"], question_values: [10],
      },
      author_bindings: {}, lead_author_id: null, associated_authors: [],
      detected_testers: ["Ivan Tester", "Grace Hopper"],
      tester_bindings: { "0": "tester-existing" },
      associated_testers: [{ tester_id: "tester-existing", display_name: "Ivan Tester" }],
    } as const;
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" }))
      .mockResolvedValueOnce(response({ locale: "en", authorization: { allowed: true }, resource }))
      .mockResolvedValueOnce(response({ tester_id: "tester-new", display_name: "New Tester" }))
      .mockResolvedValueOnce(response({ ...resource, version: 5 }));
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();
    await vi.waitFor(() => expect(root.querySelector("form.packet-editor")).not.toBeNull());
    const testersInput = root.querySelector<HTMLTextAreaElement>("[data-field=testers]")!;
    expect(testersInput.value).toBe("Ivan Tester\nGrace Hopper");
    expect(Array.from(root.querySelectorAll("[data-packet-tester] h3")).map((item) => item.textContent))
      .toEqual(["Ivan Tester", "Grace Hopper"]);
    // Keep a genuine namesake separate by registering a new tester profile for it.
    const create = root.querySelector<HTMLButtonElement>('[data-packet-tester="Grace Hopper"] .packet-author-picker button')!;
    create.click();
    const dialog = document.querySelector<HTMLDialogElement>("dialog")!;
    Object.defineProperty(dialog, "close", { value: () => dialog.remove() });
    dialog.querySelector<HTMLInputElement>('[name="first_name"]')!.value = "New";
    dialog.querySelector<HTMLInputElement>('[name="surname"]')!.value = "Tester";
    dialog.querySelector<HTMLFormElement>("form")!.requestSubmit();
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(3));
    expect(fetcher.mock.calls[2]?.[0]).toBe("/api/miniapp/manager/packets/opaque-reference/testers");
    expect(JSON.parse(String(fetcher.mock.calls[2]?.[1]?.body))).toMatchObject({ first_name: "New", surname: "Tester" });
    (root.querySelector("form.packet-editor") as HTMLFormElement).requestSubmit();
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(4));
    const submitted = JSON.parse(String(fetcher.mock.calls[3]?.[1]?.body));
    expect(submitted.expected_version).toBe(4);
    expect(submitted.content.testers).toEqual(["Ivan Tester", "Grace Hopper"]);
    expect(submitted.tester_bindings).toEqual({
      "0": "tester-existing", "1": "tester-new",
    });
  });

  it("starts a packet reupload with the adopted version and opens the Telegram intake", async () => {
    window.history.replaceState({}, "", "/manager/tournaments/opaque-reference/management");
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" }))
      .mockResolvedValueOnce(response({
        locale: "en", authorization: { allowed: true }, resource: {
          kind: "manager_management", state: "ready",
          sections: ["general", "packet_management"], settings_version: 1, finalized_at: null,
          registration_scheduled_open: false, registration_open: false,
          registration_open_override: null, registration_count: 0, approved_count: 0,
          participant_count: 0, packet_count: 1, available_actions: ["packet_management"],
          registrations: [],
          packets: [{ assignment_id: "a-1", packet_id: "p-1", packet_version_id: "version-1",
            name: "Final packet", version: 2, player_access: [] }],
          tournament: {
            id: "tournament-1", name: "Managed Cup", slug: "managed-cup", status: "active",
            phase: "ongoing", visibility: "private", language: "en", payment_type: "free",
            pricing_plans: [], registration_open: false, authors: [], type_key: "ladder",
            type_version: 1, ruleset_key: "si", ruleset_version: 1, managed: true,
            policy_version: 1, available_actions: [],
          },
        },
      }))
      .mockResolvedValueOnce(response({
        draft_id: "00000000-0000-0000-0000-000000000012", version: 1, status: "uploaded",
        reupload_target: {
          tournament_id: "tournament-1", assignment_id: "a-1", packet_id: "p-1",
          packet_version_id: "version-1", expected_version: 2,
        },
        intake_url: "https://t.me/bot?start=reupload_abcdef",
      }));
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();
    await vi.waitFor(() => expect(root.querySelector(".management-section-nav button")).not.toBeNull());
    Array.from(root.querySelectorAll<HTMLButtonElement>(".management-section-nav button"))
      .find((button) => button.textContent === "Packet management")!.click();
    await vi.waitFor(() => expect(root.querySelector(".lobby-packet-card")).not.toBeNull());
    Array.from(root.querySelectorAll<HTMLButtonElement>(".lobby-packet-card button"))
      .find((button) => button.textContent === "Reupload")!.click();
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(3));
    expect(fetcher.mock.calls[2]?.[0]).toBe("/api/miniapp/manager/tournaments/opaque-reference/packets/a-1/reupload");
    expect(JSON.parse(String(fetcher.mock.calls[2]?.[1]?.body))).toEqual({ expected_version: 2 });
    await vi.waitFor(() => expect(root.querySelector("a.primary-button")));
    const intake = root.querySelector<HTMLAnchorElement>("a.primary-button")!;
    expect(intake.getAttribute("href")).toBe("https://t.me/bot?start=reupload_abcdef");
    expect(intake.getAttribute("target")).toBe("_blank");
    expect(root.textContent).toContain("version-1");
  });

  it("publishes a reupload draft with the displayed draft revision", async () => {
    window.history.replaceState({}, "", "/manager/packets/opaque-reference/edit");
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const question = {
      value: 10, form: "", text: "Question", answer: "Answer", accepted_answers: [],
      rejected_answers: [], commentary: "", source: "", author: "Ada", authors: ["Ada"],
    };
    const resource = {
      kind: "packet_draft", state: "ready",
      draft_id: "00000000-0000-0000-0000-000000000013",
      version: 7, status: "awaiting_confirmation", source_filename: "reupload.docx",
      ruleset_key: "si", ruleset_version: 1, errors: [], warnings: [], can_publish: true, can_reject: true,
      packet: {
        name: "Final", language: "en", lead_author: "", year: null,
        themes: [{ name: "Theme one", author: "", authors: [""], questions: [question] }],
        testers: [],
      },
      editor: {
        schema: "si.packet.v1", page_collection: "themes",
        packet_fields: ["name", "language", "lead_author", "year"],
        theme_fields: ["name", "authors"],
        question_fields: ["value", "text", "answer"], question_values: [10],
      },
      author_bindings: {}, lead_author_id: null, associated_authors: [],
      reupload_target: {
        tournament_id: "tournament-1", assignment_id: "a-1", packet_id: "p-1",
        packet_version_id: "version-1", expected_version: 2,
      },
    } as const;
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" }))
      .mockResolvedValueOnce(response({ locale: "en", authorization: { allowed: true }, resource }))
      .mockResolvedValueOnce(response({ status: "published" }));
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();
    await vi.waitFor(() => expect(root.querySelector("form.packet-editor")).not.toBeNull());
    Array.from(root.querySelectorAll<HTMLButtonElement>("form button"))
      .find((button) => button.textContent === "Publish packet")!.click();
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(3));
    expect(fetcher.mock.calls[2]?.[0]).toBe("/api/miniapp/manager/packets/opaque-reference/publish");
    expect(JSON.parse(String(fetcher.mock.calls[2]?.[1]?.body))).toEqual({ expected_version: 7 });
    expect(root.textContent).toContain("The packet was published");
  });

  const flatQuestion = (text: string, authors: string[]) => ({
    form: "", text, answer: "Answer", accepted_answers: [], rejected_answers: [],
    commentary: "", source: "", author: authors.join(", "), authors,
  });
  const flatEditorDescriptor = {
    schema: "7o3x.packet.v1", page_collection: "questions",
    packet_fields: ["name", "language", "lead_author", "year", "testers"],
    question_fields: ["form", "text", "answer", "accepted_answers", "rejected_answers",
      "commentary", "source", "authors"],
    import_formats: ["json"],
  };
  const flatManagementResource = {
    kind: "manager_management", state: "ready",
    sections: ["general", "packet_management"], settings_version: 1, finalized_at: null,
    registration_scheduled_open: false, registration_open: false,
    registration_open_override: null, registration_count: 0, approved_count: 0,
    participant_count: 0, packet_count: 1, available_actions: ["packet_management"],
    registrations: [],
    packets: [{ assignment_id: "a-1", packet_id: "p-1", packet_version_id: "version-1",
      name: "Flat packet", version: 2, player_access: [], content_schema: "7o3x.packet.v1" }],
    tournament: {
      id: "tournament-1", name: "Managed Cup", slug: "managed-cup", status: "active",
      phase: "ongoing", visibility: "private", language: "en", payment_type: "free",
      pricing_plans: [], registration_open: false, authors: [], type_key: "ladder",
      type_version: 1, ruleset_key: "7o3x", ruleset_version: 1, managed: true,
      policy_version: 1, available_actions: [],
    },
  };

  it("renders and saves a flat 7o3x draft editor with ordered unvalued questions", async () => {
    window.history.replaceState({}, "", "/manager/packets/opaque-reference/edit");
    const resource = {
      kind: "packet_draft", state: "ready",
      draft_id: "00000000-0000-0000-0000-000000000021",
      version: 1, status: "awaiting_confirmation", source_filename: "flat.json",
      ruleset_key: "7o3x", ruleset_version: 1, errors: [], warnings: [],
      can_publish: true, can_reject: true,
      packet: {
        name: "Flat packet", language: "und", lead_author: "", year: null,
        schema: "7o3x.packet.v1",
        questions: [flatQuestion("First flat", ["Ada"]), flatQuestion("Second flat", ["Grace"])],
        testers: ["Ivan Tester"],
      },
      editor: flatEditorDescriptor,
      author_bindings: {}, lead_author_id: null, associated_authors: [],
      detected_testers: ["Ivan Tester"], tester_bindings: {}, associated_testers: [],
    };
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" }))
      .mockResolvedValueOnce(response({ locale: "en", authorization: { allowed: true }, resource }))
      .mockResolvedValueOnce(response({ ...resource, version: 2 }));
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();
    await vi.waitFor(() => expect(root.querySelector("form.packet-editor")).not.toBeNull());
    // Ordered flat questions replace theme pages; no value control is fabricated.
    expect(root.querySelector(".packet-page-nav strong")!.textContent).toBe("Questions (2)");
    expect(root.querySelector("[data-theme-field]")).toBeNull();
    expect(root.querySelector("[data-question-field=value]")).toBeNull();
    expect(Array.from(root.querySelectorAll(".packet-questions fieldset legend")).map((legend) => legend.textContent))
      .toEqual(["Question 1 / 2", "Question 2 / 2"]);
    // The shared testers section owns tester editing even though packet_fields lists it.
    expect(root.querySelectorAll("[data-field=testers]")).toHaveLength(1);
    expect(root.querySelector<HTMLTextAreaElement>("[data-field=testers]")!.value).toBe("Ivan Tester");
    expect(Array.from(root.querySelectorAll("[data-packet-author] h3")).map((item) => item.textContent))
      .toEqual(["Ada", "Grace"]);
    const text = root.querySelector<HTMLTextAreaElement>("[data-question-field=text]")!;
    text.value = "First corrected flat";
    text.dispatchEvent(new Event("change", { bubbles: true }));
    (root.querySelector("form.packet-editor") as HTMLFormElement).requestSubmit();
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(3));
    expect(fetcher.mock.calls[2]?.[0]).toBe("/api/miniapp/manager/packets/opaque-reference");
    const submitted = JSON.parse(String(fetcher.mock.calls[2]?.[1]?.body));
    expect(submitted.expected_version).toBe(1);
    expect(submitted.content.schema).toBe("7o3x.packet.v1");
    expect(submitted.content).not.toHaveProperty("themes");
    expect(submitted.content.questions[0].text).toBe("First corrected flat");
    expect(submitted.content.questions[1].text).toBe("Second flat");
    expect(submitted.content.questions[0]).not.toHaveProperty("value");
    expect(submitted.tester_bindings).toEqual({});
  });

  it("classifies flat published corrections and substitutions with positional paths", async () => {
    window.history.replaceState({}, "", "/manager/tournaments/opaque-reference/management");
    const editor = {
      assignment_id: "a-1", version: 2, errors: [], warnings: [],
      content_schema: "7o3x.packet.v1",
      field_author_ids: { lead_author: null, "questions.0.authors": [] },
      associated_authors: [], associated_testers: [], tester_bindings: {},
      packet: {
        name: "Flat packet", language: "und", year: null, lead_author: "",
        schema: "7o3x.packet.v1", questions: [flatQuestion("Old text", ["Ada"])], testers: [],
      },
      editor: flatEditorDescriptor,
    };
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" }))
      .mockResolvedValueOnce(response({ locale: "en", authorization: { allowed: true }, resource: flatManagementResource }))
      .mockResolvedValueOnce(response(editor))
      .mockResolvedValueOnce(response({
        kind: "manager_management", state: "ready", sections: ["packet_management"],
        settings_version: 1, registration_scheduled_open: false, registration_open: false,
        registration_count: 0, approved_count: 0, participant_count: 0, packet_count: 1,
        available_actions: ["packet_management"], registrations: [],
        packets: [{ assignment_id: "a-1", packet_id: "p-1", name: "Flat packet", version: 3, player_access: [] }],
        tournament: {},
      }));
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();
    await vi.waitFor(() => expect(root.querySelector(".management-section-nav button")).not.toBeNull());
    Array.from(root.querySelectorAll<HTMLButtonElement>(".management-section-nav button"))
      .find((button) => button.textContent === "Packet management")!.click();
    await vi.waitFor(() => expect(root.querySelector(".lobby-packet-card")).not.toBeNull());
    Array.from(root.querySelectorAll<HTMLButtonElement>(".lobby-packet-card button"))
      .find((button) => button.textContent === "Modify")!.click();
    await vi.waitFor(() => expect(root.querySelector("form.packet-editor")).not.toBeNull());
    const text = root.querySelector<HTMLTextAreaElement>("[data-question-field=text]")!;
    expect(text.disabled).toBe(true);
    // Text supports substitution; commentary stays correction-only, like SI questions.
    expect(text.parentElement!.querySelectorAll(".packet-change-button")).toHaveLength(2);
    const commentary = root.querySelector<HTMLTextAreaElement>("[data-question-field=commentary]")!;
    expect(commentary.parentElement!.querySelectorAll(".packet-change-button")).toHaveLength(1);
    expect(commentary.parentElement!.querySelector(".is-substitution")).toBeNull();
    text.parentElement!.querySelector<HTMLButtonElement>(".is-substitution")!.click();
    expect(text.disabled).toBe(false);
    text.value = "Replaced text";
    commentary.parentElement!.querySelector<HTMLButtonElement>(".is-correction")!.click();
    commentary.value = "New note";
    (root.querySelector("form.packet-editor") as HTMLFormElement).requestSubmit();
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(4));
    expect(fetcher.mock.calls[3]?.[0]).toBe("/api/miniapp/manager/tournaments/opaque-reference/packets/a-1/save");
    const submitted = JSON.parse(String(fetcher.mock.calls[3]?.[1]?.body));
    expect(submitted.expected_version).toBe(2);
    expect(submitted.changes).toEqual({ "questions.0.text": "substitution", "questions.0.commentary": "correction" });
    expect(submitted.content.questions[0].text).toBe("Replaced text");
    expect(submitted.content.questions[0].commentary).toBe("New note");
  });

  it("shows the JSON-only reupload confirmation and intake note for flat packets", async () => {
    window.history.replaceState({}, "", "/manager/tournaments/opaque-reference/management");
    const confirmMessages: string[] = [];
    vi.spyOn(window, "confirm").mockImplementation((message?: string | undefined) => {
      confirmMessages.push(String(message));
      return true;
    });
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" }))
      .mockResolvedValueOnce(response({ locale: "en", authorization: { allowed: true }, resource: flatManagementResource }))
      .mockResolvedValueOnce(response({
        draft_id: "00000000-0000-0000-0000-000000000022", version: 1, status: "uploaded",
        ruleset_key: "7o3x", ruleset_version: 1,
        reupload_target: {
          tournament_id: "tournament-1", assignment_id: "a-1", packet_id: "p-1",
          packet_version_id: "version-1", expected_version: 2,
        },
        intake_url: "https://t.me/bot?start=reupload_flat",
      }));
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();
    await vi.waitFor(() => expect(root.querySelector(".management-section-nav button")).not.toBeNull());
    Array.from(root.querySelectorAll<HTMLButtonElement>(".management-section-nav button"))
      .find((button) => button.textContent === "Packet management")!.click();
    await vi.waitFor(() => expect(root.querySelector(".lobby-packet-card")).not.toBeNull());
    Array.from(root.querySelectorAll<HTMLButtonElement>(".lobby-packet-card button"))
      .find((button) => button.textContent === "Reupload")!.click();
    await vi.waitFor(() => expect(root.querySelector("a.primary-button")).not.toBeNull());
    // The flat confirmation never asks for per-theme counts; the intake card is JSON-only.
    expect(confirmMessages[0]).toContain("same number of questions in the same order");
    expect(confirmMessages[0]).not.toContain("themes");
    expect(root.textContent).toContain("7o3x.packet.v1");
    expect(root.textContent).not.toContain("DOCX and PDF are supported");
    expect(root.querySelector<HTMLAnchorElement>("a.primary-button")!.getAttribute("href"))
      .toBe("https://t.me/bot?start=reupload_flat");
  });

  it("saves published tester corrections with classification and bindings", async () => {
    window.history.replaceState({}, "", "/manager/tournaments/opaque-reference/management");
    const question = {
      value: 10, form: "", text: "Question", answer: "Answer", accepted_answers: [],
      rejected_answers: [], commentary: "", source: "", author: "Ada", authors: ["Ada"],
    };
    const editor = {
      assignment_id: "a-1", version: 2, errors: [], warnings: [],
      field_author_ids: { lead_author: null, "themes.0.authors": [] },
      associated_authors: [],
      tester_bindings: { "0": "tester-existing", "1": "tester-second" },
      associated_testers: [
        { tester_id: "tester-existing", display_name: "Ivan Tester" },
        { tester_id: "tester-second", display_name: "Ivan Tester" },
      ],
      packet: {
        name: "Final packet", language: "en", year: 2026, lead_author: "Ada",
        themes: [{ name: "First", author: "Ada", authors: ["Ada"], questions: [question] }],
        testers: ["Ivan Tester", "Ivan Tester"],
      },
      editor: { packet_fields: ["name", "year", "language", "lead_author"],
        theme_fields: ["name", "authors"], question_fields: ["value", "text", "answer"] },
    };
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" }))
      .mockResolvedValueOnce(response({ locale: "en", authorization: { allowed: true }, resource: {
        kind: "manager_management", state: "ready",
        sections: ["general", "packet_management"], settings_version: 1, finalized_at: null,
        registration_scheduled_open: false, registration_open: false,
        registration_open_override: null, registration_count: 0, approved_count: 0,
        participant_count: 0, packet_count: 1, available_actions: ["packet_management"],
        registrations: [],
        packets: [{ assignment_id: "a-1", packet_id: "p-1", name: "Final packet", version: 2, player_access: [] }],
        tournament: {
          id: "tournament-1", name: "Managed Cup", slug: "managed-cup", status: "active",
          phase: "ongoing", visibility: "private", language: "en", payment_type: "free",
          pricing_plans: [], registration_open: false, authors: [], type_key: "ladder",
          type_version: 1, ruleset_key: "si", ruleset_version: 1, managed: true,
          policy_version: 1, available_actions: [],
        },
      } }))
      .mockResolvedValueOnce(response(editor))
      .mockResolvedValueOnce(response({ items: [], next_cursor: "search-page-2" }))
      .mockResolvedValueOnce(response({ items: [{ tester_id: "tester-registered", display_name: "Ivan Tester", packets: [] }] }))
      .mockResolvedValueOnce(response({
        kind: "manager_management", state: "ready", sections: ["packet_management"],
        settings_version: 1, registration_scheduled_open: false, registration_open: false,
        registration_count: 0, approved_count: 0, participant_count: 0, packet_count: 1,
        available_actions: ["packet_management"], registrations: [],
        packets: [{ assignment_id: "a-1", packet_id: "p-1", name: "Final packet", version: 3, player_access: [] }],
        tournament: {},
      }));
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();
    await vi.waitFor(() => expect(root.querySelector(".management-section-nav button")).not.toBeNull());
    Array.from(root.querySelectorAll<HTMLButtonElement>(".management-section-nav button"))
      .find((button) => button.textContent === "Packet management")!.click();
    await vi.waitFor(() => expect(root.querySelector(".lobby-packet-card")).not.toBeNull());
    Array.from(root.querySelectorAll<HTMLButtonElement>(".lobby-packet-card button"))
      .find((button) => button.textContent === "Modify")!.click();
    await vi.waitFor(() => expect(root.querySelector("form.packet-editor")).not.toBeNull());
    const testersInput = root.querySelector<HTMLTextAreaElement>("[data-field=testers]")!;
    expect(testersInput.disabled).toBe(true);
    expect(root.querySelector<HTMLFieldSetElement>('[data-packet-tester="Ivan Tester"] fieldset')!.disabled).toBe(true);
    const changeButton = testersInput.parentElement!.querySelector<HTMLButtonElement>(".packet-change-button")!;
    changeButton.click();
    expect(testersInput.disabled).toBe(false);
    expect(root.querySelector<HTMLFieldSetElement>('[data-packet-tester="Ivan Tester"] fieldset')!.disabled).toBe(false);
    expect(Array.from(root.querySelectorAll<HTMLSelectElement>('[data-packet-tester="Ivan Tester"] select')).map((select) => select.value))
      .toEqual(["tester-existing", "tester-second"]);
    testersInput.value = "Renamed Tester\nIvan Tester";
    testersInput.dispatchEvent(new Event("change"));
    expect(root.querySelector<HTMLFieldSetElement>('[data-packet-tester="Renamed Tester"] fieldset')!.disabled).toBe(false);
    const testerSearch = root.querySelector<HTMLInputElement>('[data-packet-tester="Renamed Tester"] input[type=search]')!;
    testerSearch.value = "Ivan";
    testerSearch.dispatchEvent(new Event("input"));
    const testerSelect = root.querySelector<HTMLSelectElement>('[data-packet-tester="Renamed Tester"] select')!;
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(5));
    expect(fetcher.mock.calls[3]?.[0]).toBe("/api/miniapp/testers?query=Ivan");
    expect(fetcher.mock.calls[4]?.[0]).toBe("/api/miniapp/testers?query=Ivan&cursor=search-page-2");
    await vi.waitFor(() => expect(testerSelect.querySelector('option[value="tester-registered"]')).not.toBeNull());
    testerSelect.value = "tester-registered";
    testerSelect.dispatchEvent(new Event("change", { bubbles: true }));
    (root.querySelector("form.packet-editor") as HTMLFormElement).requestSubmit();
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(6));
    const submitted = JSON.parse(String(fetcher.mock.calls[5]?.[1]?.body));
    expect(submitted.changes).toEqual({ testers: "correction" });
    expect(submitted.tester_bindings).toEqual({ "0": "tester-registered", "1": "tester-second" });
    expect(submitted.content.testers).toEqual(["Renamed Tester", "Ivan Tester"]);
  });

  it("reviews pending tester link requests from the admin management tab", async () => {
    window.history.replaceState({}, "", "/admin/management?section=tester_link_requests");
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const pending = {
      request_id: "request-1", player_id: "player-1", player_nickname: "Alice",
      tester: { tester_id: "tester-1", display_name: "Ivan Tester" },
      status: "pending", request_note: "I tested it", decision_note: null, decided_by_id: null,
      created_at: "2026-09-04T12:00:00Z", decided_at: null, cancelled_at: null,
    };
    let decided = false;
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" });
      if (String(url).endsWith("/decide")) {
        decided = true;
        return response({ request_id: "request-1", status: "approved" });
      }
      if (!String(url).includes("cursor=")) return response({ items: [], next_cursor: "admin-page-2" });
      return response({ items: [decided ? { ...pending, status: "approved" } : pending], next_cursor: null });
    });
    const root = document.createElement("div");
    document.body.append(root);
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), new FakePlatform(), false);

    shell.start();
    await vi.waitFor(() => expect(root.querySelector(".admin-card")).not.toBeNull());
    expect(root.textContent).toContain("Ivan Tester");
    expect(root.textContent).toContain("Alice");
    expect(root.querySelector<HTMLAnchorElement>(".admin-card a")!.getAttribute("href")).toBe("/players/player-1");
    const approve = Array.from(root.querySelectorAll<HTMLButtonElement>(".admin-card button"))
      .find((button) => button.textContent === "Approve")!;
    approve.click();
    await vi.waitFor(() => expect(decided).toBe(true));
    const decision = fetcher.mock.calls.find(([url, options]) =>
      String(url).endsWith("/decide") && options?.method === "POST");
    expect(decision?.[0]).toBe("/api/miniapp/admin/tester-links/request-1/decide");
    expect(JSON.parse(String(decision?.[1]?.body))).toEqual({ approve: true });
    expect(fetcher.mock.calls.some(([url]) => String(url).includes("/routes/resolve"))).toBe(false);
    // The decided request is no longer pending, so the ruling buttons are gone.
    expect(Array.from(root.querySelectorAll<HTMLButtonElement>(".admin-card button"))
      .some((button) => button.textContent === "Approve")).toBe(false);
  });

  function ongoingShell(confirm: boolean, managed = false) {
    window.history.replaceState({}, "", "/ongoing");
    vi.spyOn(window, "confirm").mockReturnValue(confirm);
    const resource = {
      kind: "ongoing",
      state: "ready",
      lobbies: [{
        id: "lobby-1", version: 3, tournament_id: "cup-id", tournament_name: "Autumn Cup",
        invitation_code: "invite-code", max_players: 4, searching: false,
        expires_at: "2099-01-01T00:00:00Z",
        members: [{ display_name: "Alice", role: "player", ready: true }],
        selected_packets: [{
          packet_id: "packet", name: "Selected packet", lead_author: null, year: 2020,
          fresh_play_unit_count: 2, total_play_unit_count: 5, playable_for_all: true,
        }],
        is_member: false, viewer_role: null, viewer_manages: managed,
      }],
      games: [{
        id: "game-1", tournament_id: "cup-id", tournament_name: "Autumn Cup",
        status: "active", phase: "reading", participant_count: 2,
        participants: ["Alice", "Bob"], observing: false, observing_policy: "forbidden",
        managed, fresh_content_count: 2, confirmation_required: true, can_observe: true,
      }],
    };
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url, options) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" });
      if (String(url).endsWith("/ongoing/lobbies/join")) return response({ joined: true });
      if (String(url).endsWith("/observe")) {
        const body = JSON.parse(String(options?.body));
        if (!body.confirm_fresh) {
          return response({ game_id: "game-1", joined: false, confirmation_required: true, fresh_content_count: 2 });
        }
        return response({ game_id: "game-1", joined: true, confirmation_required: false, fresh_content_count: 2 });
      }
      return response({ locale: "en", authorization: { allowed: true }, resource });
    });
    const root = document.createElement("div");
    document.body.append(root);
    const platform = new FakePlatform();
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), new Router(), platform, false);
    shell.start();
    return { root, fetcher, platform };
  }

  function ongoingButton(root: HTMLElement, label: string): HTMLButtonElement {
    const button = Array.from(root.querySelectorAll<HTMLButtonElement>("button"))
      .find((item) => item.textContent === label);
    expect(button).toBeDefined();
    return button!;
  }

  it("renders ongoing lobby and game cards with join and observe actions", async () => {
    const { root } = ongoingShell(true);
    await vi.waitFor(() => expect(root.textContent).toContain("Autumn Cup"));
    expect(root.textContent).toContain("Join as player");
    expect(root.textContent).toContain("Join as observer");
    expect(root.textContent).toContain("Watch as observer");
    expect(root.textContent).toContain("Selected packet");
    expect(root.textContent).toContain("Alice");
    expect(root.querySelectorAll("article.resource-card")).toHaveLength(2);
  });

  it("joins an ongoing lobby and returns to the bot", async () => {
    const { root, fetcher, platform } = ongoingShell(true);
    await vi.waitFor(() => expect(root.textContent).toContain("Join as observer"));
    ongoingButton(root, "Join as observer").click();
    await vi.waitFor(() => {
      const calls = fetcher.mock.calls.filter(([url]) => String(url).endsWith("/ongoing/lobbies/join"));
      expect(calls.map(([, options]) => JSON.parse(String(options?.body)))).toEqual([
        { invitation_code: "invite-code", role: "observer" },
      ]);
    });
    expect(platform.returnToBot).toHaveBeenCalled();
  });

  it("requires confirmation before burning fresh content to observe a game", async () => {
    const { root, fetcher, platform } = ongoingShell(true);
    await vi.waitFor(() => expect(root.textContent).toContain("Watch as observer"));
    ongoingButton(root, "Watch as observer").click();
    await vi.waitFor(() => expect(window.confirm).toHaveBeenCalledWith(expect.stringContaining("burn that content")));
    const calls = fetcher.mock.calls.filter(([url]) => String(url).endsWith("/observe"));
    expect(calls.map(([, options]) => JSON.parse(String(options?.body)))).toEqual([
      { confirm_fresh: false },
      { confirm_fresh: true },
    ]);
    expect(platform.returnToBot).toHaveBeenCalled();
  });

  it("does not observe a game when the fresh-content warning is declined", async () => {
    const { root, fetcher, platform } = ongoingShell(false);
    await vi.waitFor(() => expect(root.textContent).toContain("Watch as observer"));
    ongoingButton(root, "Watch as observer").click();
    await vi.waitFor(() => expect(window.confirm).toHaveBeenCalled());
    expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/observe"))).toHaveLength(1);
    expect(platform.returnToBot).not.toHaveBeenCalled();
  });

  it("shows a managing note instead of lobby join buttons for managers", async () => {
    const { root } = ongoingShell(true, true);
    await vi.waitFor(() => expect(root.textContent).toContain("You manage this tournament"));
    expect(root.textContent).not.toContain("Join as player");
    expect(root.textContent).not.toContain("Join as observer");
    expect(root.textContent).toContain("Watch as observer");
  });
  function authorsShell(startPath: string) {
    const authorId = "11111111-1111-1111-1111-111111111111";
    const rulesets = [{ key: "si", name: "SI" }, { key: "7o3x", name: "7 из 30" }];
    const statistics = { presentations: 5, solved: 3, exposures: 8, buzzes: 4, attempts: 4,
      correct: 3, timeouts: 1, buzz_rate: 50, accuracy: 75, solved_rate: 60 };
    const resolved: string[] = [];
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url) => {
      if (String(url).endsWith("/session")) return response({ csrf_token: "csrf-test-token", expires_at: "2099-01-01T00:00:00Z", locale: "en" });
      if (String(url).includes("/routes/resolve")) {
        const path = new URL(String(url), window.location.origin).searchParams.get("path")!;
        resolved.push(path);
        const selected = new URLSearchParams(path.split("?")[1] ?? "").get("ruleset") ?? "si";
        const resource = path.startsWith(`/authors/${authorId}`)
          ? { kind: "author_profile", state: "ready",
            author: { id: authorId, display_name: "Ada", tournament_count: 1, question_count: 5 },
            ruleset_key: selected, rulesets, statistics, by_value: [] }
          : { kind: "authors", state: "ready", ruleset_key: selected, rulesets,
            items: [{ id: authorId, display_name: "Ada", tournament_count: 1, question_count: 5 }] };
        return response({ locale: "en", authorization: { allowed: true }, resource });
      }
      return response({});
    });
    window.history.replaceState({}, "", startPath);
    const root = document.createElement("div");
    document.body.append(root);
    const router = new Router();
    shell = new MiniAppShell(root, new ApiClient("signed-init-data", fetcher), router, new FakePlatform(), false);
    shell.start();
    return { root, fetcher, router, resolved, authorId };
  }

  it("forwards the author ruleset selection through navigation and back", async () => {
    const { root, resolved, authorId, router } = authorsShell("/authors");
    await vi.waitFor(() => expect(root.textContent).toContain("Ada"));
    expect(resolved).toEqual(["/authors"]);
    const selector = root.querySelector<HTMLSelectElement>("#authors-ruleset")!;
    expect(selector.value).toBe("si");
    selector.value = "7o3x";
    selector.dispatchEvent(new Event("change"));
    await vi.waitFor(() => expect(resolved).toContain("/authors?ruleset=7o3x"));
    expect(root.querySelector<HTMLSelectElement>("#authors-ruleset")!.value).toBe("7o3x");
    expect(sessionStorage.getItem("sitg:miniapp:filters:authors")).toContain('"ruleset":"7o3x"');
    // Catalogue links carry the selected ruleset into the profile request.
    root.querySelector<HTMLAnchorElement>(`[data-author-id="${authorId}"] a`)!.click();
    await vi.waitFor(() => expect(resolved).toContain(`/authors/${authorId}?ruleset=7o3x`));
    expect(root.querySelectorAll(".author-statistics-table")).toHaveLength(0);
    // Profile selector switch and back navigation preserve the selection.
    const profileSelector = root.querySelector<HTMLSelectElement>("#authors-ruleset")!;
    profileSelector.value = "si";
    profileSelector.dispatchEvent(new Event("change"));
    await vi.waitFor(() => expect(resolved).toContain(`/authors/${authorId}?ruleset=si`));
    expect(sessionStorage.getItem("sitg:miniapp:filters:author_profile")).toContain('"ruleset":"si"');
    root.querySelector<HTMLButtonElement>(".secondary-button")!.click();
    await vi.waitFor(() => expect(resolved.at(-1)).toBe("/authors?ruleset=si"));
    // Plain re-entry restores the catalogue's persisted selection, never a merged mix.
    router.navigate("/authors");
    await vi.waitFor(() => expect(resolved.at(-1)).toBe("/authors?ruleset=7o3x"));
  });

  it("restores a persisted author ruleset when re-entering without a query", async () => {
    sessionStorage.setItem("sitg:miniapp:filters:authors", JSON.stringify({ ruleset: "7o3x" }));
    const { root, resolved } = authorsShell("/authors");
    await vi.waitFor(() => expect(root.textContent).toContain("Ada"));
    expect(resolved).toEqual(["/authors?ruleset=7o3x"]);
    expect(root.querySelector<HTMLSelectElement>("#authors-ruleset")!.value).toBe("7o3x");
  });
});
