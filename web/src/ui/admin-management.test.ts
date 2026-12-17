import { describe, expect, it, vi } from "vitest";
import type { AdminManagementResource } from "../api/types";
import { I18n } from "../i18n";
import { renderAdminManagement } from "./admin-management";

describe("admin management", () => {
  const tournament = { id: "t1", name: "Alpha", status: "active", moderation_status: "normal",
    actual_starts_at: "2026-01-01", actual_ends_at: null, participants: 5,
    settings: { policies: { rating: true } }, packets: [{ name: "Secret packet" }] };

  it("shows lifecycle actions only for applicable tournament states and collapses settings", () => {
    const action = vi.fn();
    const resource: AdminManagementResource = { kind: "admin_management", state: "ready", section: "tournaments", items: [
      tournament,
      { ...tournament, id: "t2", name: "Beta", moderation_status: "halted" },
      { ...tournament, id: "t3", name: "Gamma", moderation_status: "abolished", status: "completed" },
      { ...tournament, id: "t4", name: "Setup", actual_starts_at: null },
    ] };
    const view = renderAdminManagement(resource, new I18n("en"), {}, vi.fn(), vi.fn(), action);
    const buttons = (id: string) => [...view.querySelectorAll(`[data-resource-id="${id}"] button`)].map(b => b.textContent);
    expect(buttons("t1")).toEqual(["V", "Halt", "Abolish"]);
    expect(buttons("t2")).toEqual(["Resume", "Abolish"]);
    expect(buttons("t3")).toEqual([]);
    expect(buttons("t4")).toEqual(["V", "Abolish"]);
    expect(view.querySelectorAll("details[open]")).toHaveLength(0);
    expect(view.querySelector("a")?.getAttribute("href")).toContain("role=admin");
  });

  it("offers a bounded rating weight slider with an explicit save on tournament cards", () => {
    const saveWeight = vi.fn();
    const resource: AdminManagementResource = { kind: "admin_management", state: "ready", section: "tournaments", items: [
      { ...tournament, settings: { policies: { ruleset_rating_weight: 0.5 } }, settings_version: 3 },
      { ...tournament, id: "t3", moderation_status: "abolished" },
    ] };
    const view = renderAdminManagement(resource, new I18n("en"), {}, vi.fn(), vi.fn(), vi.fn(), saveWeight);
    const cards = [...view.querySelectorAll("article")];
    const slider = cards[0]!.querySelector<HTMLInputElement>("input[type=range]")!;
    expect(cards[1]!.querySelector("input[type=range]")).toBeNull();
    expect(Number(slider.min)).toBe(0.1);
    expect(Number(slider.max)).toBe(1);
    expect(Number(slider.step)).toBe(0.05);
    expect(Number(slider.value)).toBe(0.5);
    const save = [...cards[0]!.querySelectorAll("button")].find(b => b.textContent === "V")!;
    expect(save.className).toContain("weight-save-button");
    expect((save as HTMLButtonElement).disabled).toBe(true);
    slider.value = "0.75";
    slider.dispatchEvent(new Event("input"));
    expect(save.textContent).toBe("V");
    expect((save as HTMLButtonElement).disabled).toBe(false);
    (save as HTMLButtonElement).click();
    expect(saveWeight).toHaveBeenCalledWith(resource.items[0], 0.75, save);
  });

  it("searches nested metadata, sorts numeric counts, and retains filters", () => {
    const save = vi.fn();
    const view = renderAdminManagement({ kind: "admin_management", state: "ready", section: "tournaments", items: [
      tournament, { ...tournament, id: "t2", name: "Beta", participants: 12, packets: [{ name: "Other" }] },
    ] }, new I18n("en"), {}, save, vi.fn(), vi.fn());
    const sort = view.querySelector("select")!;
    sort.value = "participants:desc"; sort.dispatchEvent(new Event("change"));
    expect(view.querySelector("article")?.getAttribute("data-resource-id")).toBe("t2");
    const search = view.querySelector("input")!;
    search.value = "secret packet"; search.dispatchEvent(new Event("input"));
    expect(view.querySelectorAll("article")).toHaveLength(1);
    expect(save).toHaveBeenLastCalledWith({ order: "participants:desc", search: "secret packet" });
  });

  it("includes banned players and offers inspection and clearance for every player", () => {
    const view = renderAdminManagement({ kind: "admin_management", state: "ready", section: "players", items: [
      { id: "p1", public_nickname: "Banned", ban: { reason: "Review" }, suspicion: 42 },
      { id: "p2", public_nickname: "Admin", administrator: true, suspicion: 0 },
    ] }, new I18n("en"), {}, vi.fn(), vi.fn(), vi.fn());
    expect(view.textContent).toContain("Unban");
    expect(view.querySelectorAll("article")).toHaveLength(2);
    expect(view.querySelector('[data-resource-id="p2"]')?.textContent).not.toContain("Unban");
    expect([...view.querySelectorAll("button")].filter(b => b.textContent === "Review suspicion")).toHaveLength(2);
    expect([...view.querySelectorAll("button")].filter(b => b.textContent === "Clear suspicion")).toHaveLength(2);
  });

  it("sorts packets by year with unknown years last in both directions", () => {
    const view = renderAdminManagement({ kind: "admin_management", state: "ready", section: "packets", items: [
      { id: "p1", name: "Beta packet", year: 2021 },
      { id: "p2", name: "Alpha packet", year: 2019 },
      { id: "p3", name: "Gamma packet", year: null },
    ] }, new I18n("en"), {}, vi.fn(), vi.fn(), vi.fn());
    const ids = (): string[] => Array.from(view.querySelectorAll("article"), (card) => card.getAttribute("data-resource-id") ?? "");
    const sort = view.querySelector("select")!;
    sort.value = "year:asc";
    sort.dispatchEvent(new Event("change"));
    expect(ids()).toEqual(["p2", "p1", "p3"]);
    sort.value = "year:desc";
    sort.dispatchEvent(new Event("change"));
    expect(ids()).toEqual(["p1", "p2", "p3"]);
  });

  it("lists link requests with decisions only while pending and links to the player", () => {
    const view = renderAdminManagement({ kind: "admin_management", state: "ready", section: "link_requests", items: [
      { id: "r1", name: "Ada Lovelace", status: "pending", request_note: "I am this author",
        created_at: "2026-09-01", decided_at: null,
        player: { id: "p1", public_nickname: "Alice" },
        author: { id: "a1", display_name: "Ada Lovelace", questions: 5, themes: 1 } },
      { id: "r2", name: "Grace Hopper", status: "approved", request_note: null,
        created_at: "2026-09-02", decided_at: "2026-09-03",
        player: { id: "p2", public_nickname: "Bob" },
        author: { id: "a2", display_name: "Grace Hopper", questions: 0, themes: 0 } },
    ] }, new I18n("en"), {}, vi.fn(), vi.fn(), vi.fn());
    const buttons = (id: string) => [...view.querySelectorAll(`[data-resource-id="${id}"] button`)].map(b => b.textContent);
    expect(buttons("r1")).toEqual(["Approve", "Reject"]);
    expect(buttons("r2")).toEqual([]);
    expect(view.querySelector('[data-resource-id="r1"] a')?.getAttribute("href")).toBe("/players/p1");
    expect(view.textContent).toContain("I am this author");
    expect(view.textContent).toContain("Link requests");
  });

  it("offers linking and joining for every author", () => {
    const view = renderAdminManagement({ kind: "admin_management", state: "ready", section: "authors", items: [
      { id: "a1", display_name: "Ada Lovelace", questions: 5, themes: 1, packet_count: 1 },
    ] }, new I18n("en"), {}, vi.fn(), vi.fn(), vi.fn());
    expect([...view.querySelectorAll("article button")].map(b => b.textContent))
      .toEqual(["Edit author", "Link", "Join"]);
    expect(view.querySelector("article button.danger-button")?.textContent).toBe("Join");
  });

  it("gives private testers author-style search, details, edit, link and join controls", () => {
    const action = vi.fn();
    const navigate = vi.fn();
    const first = { id: "t1", display_name: "Same name", version: "secret-version", packet_count: 1,
      packets: [{ id: "v1", name: "Tested packet one" }],
      players: [{ id: "p1", public_nickname: "Alice" }] };
    const view = renderAdminManagement({ kind: "admin_management", state: "ready", section: "testers", items: [
      first, { id: "t2", display_name: "Same name", packet_count: 0, packets: [], players: [] },
    ] }, new I18n("en"), {}, vi.fn(), navigate, action);
    const card = view.querySelector<HTMLElement>('[data-resource-id="t1"]')!;
    expect([...card.querySelectorAll("button")].map(button => button.textContent))
      .toEqual(["Edit tester", "Link", "Join", "Unlink: Alice"]);
    const unlink = card.querySelectorAll<HTMLButtonElement>("button")[3]!;
    unlink.click();
    expect(action).toHaveBeenCalledWith({ ...first, unlink_player_id: "p1" }, "unlink", unlink);
    const details = [...card.querySelectorAll<HTMLDetailsElement>("details")]
      .find(item => item.querySelector("summary")?.textContent?.startsWith("Packets"))!;
    details.open = true;
    details.dispatchEvent(new Event("toggle"));
    expect(card.textContent).toContain("Tested packet one");
    expect(card.textContent).not.toContain("secret-version");
    expect(view.querySelector('a[href^="/testers/"]')).toBeNull();
    const search = view.querySelector<HTMLInputElement>('input[type="search"]')!;
    search.value = "Tested packet one";
    search.dispatchEvent(new Event("input"));
    expect(view.querySelectorAll("article")).toHaveLength(1);
    const create = [...view.querySelectorAll<HTMLButtonElement>("button")]
      .find(button => button.textContent === "Create tester")!;
    create.click();
    expect(action).toHaveBeenCalledWith({ id: "" }, "create_tester", create);
    const requests = [...view.querySelectorAll<HTMLButtonElement>("nav button")]
      .find(button => button.textContent === "Tester link requests")!;
    requests.click();
    expect(navigate).toHaveBeenCalledWith("/admin/management?section=tester_link_requests");
  });

  it("offers splitting only for combined authors", () => {
    const action = vi.fn();
    const combined = { id: "joined", display_name: "Alice, Bob", split_names: ["Alice", "Bob"] };
    const view = renderAdminManagement({ kind: "admin_management", state: "ready", section: "authors", items: [
      combined, { id: "single", display_name: "Carol", split_names: [] },
    ] }, new I18n("en"), {}, vi.fn(), vi.fn(), action);
    const buttons = [...view.querySelectorAll<HTMLButtonElement>("article button")]
      .filter(button => button.textContent === "Split authors");
    expect(buttons).toHaveLength(1);
    buttons[0]!.click();
    expect(action).toHaveBeenCalledWith(combined, "split", buttons[0]);
  });

  it("lists ongoing games with a count, links, and no actions", () => {
    const view = renderAdminManagement({ kind: "admin_management", state: "ready", section: "ongoing_games", items: [
      { id: "g1", name: "Alpha", status: "active", phase: "question", paused: false,
        tournament: { id: "t1", name: "Alpha" }, host: { id: "p1", public_nickname: "Alice" },
        participant_count: 2, type: "ladder", ruleset: "si",
        created_at: "2026-09-01T10:00:00+00:00", last_activity_at: "2026-09-02T10:00:00+00:00",
        participants: [
          { id: "p1", public_nickname: "Alice", seat: 1, score: 10, ready: true, joined: true, active: true, is_chair: true },
          { id: "p2", public_nickname: "Bob", seat: 2, score: 5, ready: true, joined: true, active: true, is_chair: false },
        ],
        settings: { policies: { rating_enabled: true } } },
      { id: "g2", name: "Beta", status: "lobby", phase: "lobby", paused: false,
        tournament: { id: "t2", name: "Beta" }, host: { id: "p3", public_nickname: "Carol" },
        participant_count: 1, type: "ladder", ruleset: "si",
        created_at: "2026-09-03T10:00:00+00:00", last_activity_at: "2026-09-03T10:00:00+00:00",
        participants: [{ id: "p3", public_nickname: "Carol", seat: 1, score: 0, ready: false, joined: false, active: true, is_chair: false }] },
    ] }, new I18n("en"), {}, vi.fn(), vi.fn(), vi.fn());
    expect(view.textContent).toContain("Ongoing games: 2");
    expect([...view.querySelectorAll("nav button")].map(b => b.textContent)).toContain("Ongoing games");
    expect(view.querySelector("select")?.value).toBe("created_at:desc");
    const card = view.querySelector('[data-resource-id="g2"]')!;
    expect(card.querySelectorAll("button")).toHaveLength(0);
    expect(card.querySelector("a")?.getAttribute("href")).toContain("info=t2");
    const links = [...card.querySelectorAll("a")].map(a => a.getAttribute("href"));
    expect(links).toContain("/players/p3");
    expect(card.textContent).toContain("lobby");
    expect(card.textContent).toContain("ladder");
    const first = view.querySelector('[data-resource-id="g1"]')!;
    const playerLinks = [...first.querySelectorAll("a")]
      .map(a => a.getAttribute("href"))
      .filter((href): href is string => href?.startsWith("/players/") ?? false);
    expect(new Set(playerLinks)).toEqual(new Set(["/players/p1", "/players/p2"]));
    expect(first.textContent).toContain("Alice");
    expect(first.textContent).toContain("Bob");
  });

  it("lists active lobbies with a count, links, and no actions", () => {
    const view = renderAdminManagement({ kind: "admin_management", state: "ready", section: "active_lobbies", items: [
      { id: "g1", name: "Beta", status: "lobby", phase: "lobby", paused: false,
        tournament: { id: "t2", name: "Beta" }, host: { id: "p3", public_nickname: "Carol" },
        participant_count: 1, type: "ladder", ruleset: "si",
        created_at: "2026-09-03T10:00:00+00:00", last_activity_at: "2026-09-03T10:00:00+00:00",
        participants: [{ id: "p3", public_nickname: "Carol", seat: 1, score: 0, ready: false, joined: false, active: true, is_chair: false }] },
    ] }, new I18n("en"), {}, vi.fn(), vi.fn(), vi.fn());
    expect(view.textContent).toContain("Active lobbies: 1");
    expect([...view.querySelectorAll("nav button")].map(b => b.textContent)).toContain("Active lobbies");
    expect(view.querySelector("select")?.value).toBe("created_at:desc");
    const card = view.querySelector('[data-resource-id="g1"]')!;
    expect(card.querySelectorAll("button")).toHaveLength(0);
    expect(card.querySelector("a")?.getAttribute("href")).toContain("info=t2");
    expect(card.textContent).toContain("lobby");
  });

  it("lists past games with completion fields and a paginated-ready count", () => {
    const view = renderAdminManagement({ kind: "admin_management", state: "ready", section: "past_games", items: [
      { id: "g1", name: "Alpha", status: "completed", phase: "finished",
        tournament: { id: "t1", name: "Alpha" }, host: { id: "p1", public_nickname: "Alice" },
        participant_count: 2, type: "ladder", ruleset: "si",
        created_at: "2026-09-01T10:00:00+00:00", completed_at: "2026-09-02T10:00:00+00:00",
        last_activity_at: "2026-09-02T10:00:00+00:00", participants: [
          { id: "p1", public_nickname: "Alice", seat: 1, score: 10, ready: true, joined: true, active: true, is_chair: true },
          { id: "p2", public_nickname: "Bob", seat: 2, score: 5, ready: true, joined: true, active: true, is_chair: false },
        ] },
    ] }, new I18n("en"), {}, vi.fn(), vi.fn(), vi.fn());
    expect(view.textContent).toContain("Past games: 1");
    expect([...view.querySelectorAll("nav button")].map(b => b.textContent)).toContain("Past games");
    expect(view.querySelector("select")?.value).toBe("created_at:desc");
    const card = view.querySelector('[data-resource-id="g1"]')!;
    expect(card.querySelectorAll("button")).toHaveLength(0);
    expect(card.querySelector("a")?.getAttribute("href")).toContain("info=t1");
    expect(card.textContent).toContain("Completed");
    expect(card.textContent).toContain("completed");
    const sortOptions = [...view.querySelectorAll<HTMLSelectElement>("select option")]
      .map(option => option.value);
    expect(sortOptions).toContain("completed_at:desc");
  });

  it("shows flat counter facts on 7o3x game participants with localized labels", () => {
    const view = renderAdminManagement({ kind: "admin_management", state: "ready", section: "past_games", items: [
      { id: "g1", name: "Alpha", status: "completed", phase: "finished",
        tournament: { id: "t1", name: "Alpha" }, host: { id: "p1", public_nickname: "Alice" },
        participant_count: 2, type: "ladder", ruleset: "7o3x",
        created_at: "2026-09-01T10:00:00+00:00", completed_at: "2026-09-02T10:00:00+00:00",
        last_activity_at: "2026-09-02T10:00:00+00:00", participants: [
          { id: "p1", public_nickname: "Alice", seat: 1, score: 0, ready: true, joined: true, active: true,
            is_chair: true, correct_count: 7, incorrect_count: 1, outcome: "won", winning_order: 1 },
          { id: "p2", public_nickname: "Bob", seat: 2, score: 0, ready: true, joined: true, active: true,
            is_chair: false, correct_count: 6, incorrect_count: 3, outcome: "lost", winning_order: null },
        ] },
    ] }, new I18n("en"), {}, vi.fn(), vi.fn(), vi.fn());
    const card = view.querySelector('[data-resource-id="g1"]')!;
    expect(card.textContent).toContain("Correct answers");
    expect(card.textContent).toContain("Incorrect answers");
    expect(card.textContent).toContain("Winning order");
    expect(card.textContent).toContain("Outcome");
    expect(card.textContent).toContain("won");
    expect(card.textContent).toContain("lost");
    // Null winning_order renders as an honest dash, not a fabricated order.
    expect(card.textContent).not.toContain("winning_order");
    const ruView = renderAdminManagement({ kind: "admin_management", state: "ready", section: "past_games", items: [
      { id: "g1", name: "Alpha", status: "completed", phase: "finished", ruleset: "7o3x",
        tournament: { id: "t1", name: "Alpha" }, host: { id: "p1", public_nickname: "Alice" },
        participant_count: 1, participants: [
          { id: "p1", public_nickname: "Alice", seat: 1, score: 0, correct_count: 7,
            incorrect_count: 1, outcome: "won", winning_order: 1 },
        ] },
    ] }, new I18n("ru"), {}, vi.fn(), vi.fn(), vi.fn());
    expect(ruView.textContent).toContain("\u0412\u0435\u0440\u043d\u044b\u0445 \u043e\u0442\u0432\u0435\u0442\u043e\u0432");
    expect(ruView.textContent).toContain("\u041f\u043e\u0440\u044f\u0434\u043e\u043a \u043f\u043e\u0431\u0435\u0434\u044b");
  });
});
