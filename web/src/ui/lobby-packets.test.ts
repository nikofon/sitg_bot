import { afterEach, describe, expect, it, vi } from "vitest";
import type { LobbyResource } from "../api/types";
import { I18n } from "../i18n";
import { renderLobbyPackets } from "./lobby-packets";

const lobby = {
  selected_packets: [],
  packet_suggestions: [
    {
      packet_id: "alpha", name: "Alpha", year: 2020, published_at: "2024-12-31T23:00:00Z",
      lead_author: "Anna", authors: ["Anna"], fresh_play_unit_count: 2,
      total_play_unit_count: 5, playable_for_all: true,
    },
    {
      packet_id: "delta", name: "Delta", year: 2019, published_at: "2023-01-01T00:00:00Z",
      lead_author: "Diana", authors: ["Diana"], fresh_play_unit_count: 0,
      total_play_unit_count: 4, playable_for_all: true,
    },
    {
      packet_id: "bravo", name: "Bravo", year: 2021, published_at: "2025-01-01T00:00:00Z",
      lead_author: "Boris", authors: ["Boris"], fresh_play_unit_count: 4,
      total_play_unit_count: 6, playable_for_all: true,
    },
    {
      packet_id: "charlie", name: "Charlie", year: 2022, published_at: "2025-02-01T00:00:00Z",
      lead_author: "Carol", authors: ["Carol"], fresh_play_unit_count: 7,
      total_play_unit_count: 7, playable_for_all: true,
    },
  ],
  available_actions: ["packet_select"],
} as unknown as LobbyResource;

describe("renderLobbyPackets sorting", () => {
  afterEach(() => {
    document.body.replaceChildren();
    vi.restoreAllMocks();
  });

  it("sorts by fresh themes with zero-fresh packets last by default", () => {
    const root = renderLobbyPackets(lobby, new I18n("en"), {}, true, vi.fn()).element;
    const ids = (): string[] => Array.from(
      root.querySelectorAll("[data-packet-id]"),
      (node) => (node as HTMLElement).dataset.packetId ?? "",
    );
    expect(ids()).toEqual(["alpha", "bravo", "charlie", "delta"]);

    const sort = root.querySelector<HTMLSelectElement>("select[aria-label='Sort packets']");
    expect(sort).not.toBeNull();
    expect(sort!.value).toBe("fresh_zeroes_last");

    sort!.value = "fresh";
    sort!.dispatchEvent(new Event("change", { bubbles: true }));
    expect(ids()).toEqual(["charlie", "bravo", "alpha", "delta"]);

    sort!.value = "fresh_asc";
    sort!.dispatchEvent(new Event("change", { bubbles: true }));
    expect(ids()).toEqual(["delta", "alpha", "bravo", "charlie"]);

    sort!.value = "default";
    sort!.dispatchEvent(new Event("change", { bubbles: true }));
    expect(ids()).toEqual(["alpha", "delta", "bravo", "charlie"]);
  });

  it("sorts alphabetically and by year with unknown years last", () => {
    const mixed = {
      selected_packets: [],
      packet_suggestions: [
        { packet_id: "delta", name: "Delta", year: 2019, published_at: "2023-01-01T00:00:00Z",
          lead_author: "Diana", authors: ["Diana"], fresh_play_unit_count: 0,
          total_play_unit_count: 4, playable_for_all: true },
        { packet_id: "bravo", name: "Bravo", year: 2021, published_at: "2025-01-01T00:00:00Z",
          lead_author: "Boris", authors: ["Boris"], fresh_play_unit_count: 4,
          total_play_unit_count: 6, playable_for_all: true },
        { packet_id: "unknown", name: "Unknown", year: null, published_at: "2026-01-01T00:00:00Z",
          lead_author: "Uma", authors: ["Uma"], fresh_play_unit_count: 1,
          total_play_unit_count: 3, playable_for_all: true },
        { packet_id: "alpha", name: "Alpha", year: 2020, published_at: "2024-12-31T23:00:00Z",
          lead_author: "Anna", authors: ["Anna"], fresh_play_unit_count: 2,
          total_play_unit_count: 5, playable_for_all: true },
      ],
      available_actions: ["packet_select"],
    } as unknown as LobbyResource;
    const root = renderLobbyPackets(mixed, new I18n("en"), {}, true, vi.fn()).element;
    const ids = (): string[] => Array.from(
      root.querySelectorAll("[data-packet-id]"),
      (node) => (node as HTMLElement).dataset.packetId ?? "",
    );
    const sort = root.querySelector<HTMLSelectElement>("select[aria-label='Sort packets']")!;
    expect(sort).not.toBeNull();

    sort.value = "name_asc";
    sort.dispatchEvent(new Event("change", { bubbles: true }));
    expect(ids()).toEqual(["alpha", "bravo", "delta", "unknown"]);

    sort.value = "name_desc";
    sort.dispatchEvent(new Event("change", { bubbles: true }));
    expect(ids()).toEqual(["unknown", "delta", "bravo", "alpha"]);

    sort.value = "year_asc";
    sort.dispatchEvent(new Event("change", { bubbles: true }));
    expect(ids()).toEqual(["delta", "alpha", "bravo", "unknown"]);

    sort.value = "year_desc";
    sort.dispatchEvent(new Event("change", { bubbles: true }));
    expect(ids()).toEqual(["bravo", "alpha", "delta", "unknown"]);
  });

  it("updates and reorders existing cards while retaining focus and the visible packet's position", () => {
    const mutate = vi.fn();
    const view = renderLobbyPackets(lobby, new I18n("en"), {}, true, mutate);
    document.body.append(view.element);
    const alpha = view.element.querySelector<HTMLElement>('[data-packet-id="alpha"]')!;
    const button = alpha.querySelector<HTMLButtonElement>("button")!;
    button.focus();
    let scrollY = 0;
    vi.spyOn(window, "scrollY", "get").mockImplementation(() => scrollY);
    const scroll = vi.spyOn(window, "scrollTo").mockImplementation((options) => {
      scrollY = (options as ScrollToOptions).top ?? scrollY;
    });
    for (const card of view.element.querySelectorAll<HTMLElement>("article")) {
      vi.spyOn(card, "getBoundingClientRect").mockImplementation(() => {
        const top = Array.from(card.parentElement!.children).indexOf(card) * 200 - scrollY;
        return { top, bottom: top + 200 } as DOMRect;
      });
    }
    const next = structuredClone(lobby);
    const selected = next.packet_suggestions[0]!;
    selected.fresh_play_unit_count = 10;
    next.selected_packets = [selected];
    next.available_actions.push("packet_remove");
    view.update(next);
    expect(view.element.querySelector('[data-packet-id="alpha"]')).toBe(alpha);
    expect(alpha.querySelector("button")).toBe(button);
    expect(button.textContent).toBe("Remove");
    expect(alpha.textContent).toContain("10 / 5");
    expect(document.activeElement).toBe(button);
    expect(scroll).toHaveBeenCalledWith({ top: 400, behavior: "instant" });
    expect(alpha.getBoundingClientRect().top).toBe(0);
    button.click();
    expect(mutate).toHaveBeenCalledWith("packet-remove", { packet_id: "alpha" });
  });

  it("adds and removes packets without resetting the active filter or sort", () => {
    const view = renderLobbyPackets(lobby, new I18n("en"), {}, true, vi.fn());
    const input = view.element.querySelector<HTMLInputElement>('input[name="name"]')!;
    input.value = "a";
    input.dispatchEvent(new Event("input"));
    const sort = view.element.querySelector<HTMLSelectElement>("select")!;
    sort.value = "fresh";
    sort.dispatchEvent(new Event("change"));
    const bravo = view.element.querySelector('[data-packet-id="bravo"]');
    const next = structuredClone(lobby);
    next.packet_suggestions.shift();
    next.packet_suggestions.push({ ...next.packet_suggestions[0]!, packet_id: "echo", name: "Echo" });
    view.update(next);
    expect(view.element.querySelector('[data-packet-id="alpha"]')).toBeNull();
    expect(view.element.querySelector('[data-packet-id="echo"]')).toBeNull();
    expect(view.element.querySelector('[data-packet-id="bravo"]')).toBe(bravo);
    expect(Array.from(view.element.querySelectorAll("article"), (card) => card.dataset.packetId)).toEqual(["charlie", "bravo", "delta"]);
    expect(view.element.querySelector("select")).toBe(sort);
    expect(sort.value).toBe("fresh");
    input.value = "";
    input.dispatchEvent(new Event("input"));
    expect(view.element.querySelector('[data-packet-id="echo"]')).not.toBeNull();
  });

  it("settles locale sorting, name ties, unknown years and zero freshness across batches", () => {
    const entries = [
      ["a", "Бета", 5, 2021], ["b", "Альфа", 0, null], ["c", "Ёлка", 2, 2020],
      ["d", "Альфа", 2, null], ["e", "Альфа", 2, 2019],
    ] as const;
    const packets = entries.map(([id, name, fresh, year]) => ({
      ...lobby.packet_suggestions[0]!, packet_id: id, name, fresh_play_unit_count: fresh, year,
    }));
    const changeFilters = vi.fn();
    const view = renderLobbyPackets({ ...lobby, packet_suggestions: [] }, new I18n("ru"),
      {}, true, vi.fn(), undefined, changeFilters);
    view.update({ ...lobby, packet_suggestions: packets.slice(0, 2) });
    view.update({ ...lobby, packet_suggestions: packets });
    const ids = (): string[] => Array.from(view.element.querySelectorAll("article"),
      (node) => node.dataset.packetId!);
    expect(ids()).toEqual(["d", "e", "c", "a", "b"]);
    const sort = view.element.querySelector<HTMLSelectElement>("select")!;
    for (const [mode, expected] of [
      ["name_asc", ["b", "d", "e", "a", "c"]],
      ["year_asc", ["e", "c", "a", "b", "d"]],
      ["year_desc", ["a", "c", "e", "b", "d"]],
    ] as const) {
      sort.value = mode;
      sort.dispatchEvent(new Event("change"));
      expect(ids()).toEqual(expected);
    }
    expect(changeFilters).not.toHaveBeenCalled();
  });
});

describe("renderLobbyPackets flat 7o3x packets", () => {
  afterEach(() => {
    document.body.replaceChildren();
    vi.restoreAllMocks();
  });

  const flatLobby = {
    settings: { correct_target: 7, incorrect_target: 3 },
    selected_packets: [],
    packet_suggestions: [
      { packet_id: "f1", name: "Flat One", year: 2021, published_at: "2025-01-01T00:00:00Z",
        lead_author: "A", authors: ["A"], fresh_play_unit_count: 1, total_play_unit_count: 1,
        playable_for_all: true, content_schema: "7o3x.packet.v1", question_count: 12 },
      { packet_id: "f2", name: "Flat Two", year: 2020, published_at: "2024-01-01T00:00:00Z",
        lead_author: "B", authors: ["B"], fresh_play_unit_count: 0, total_play_unit_count: 1,
        playable_for_all: true, content_schema: "7o3x.packet.v1", question_count: 10 },
      { packet_id: "f3", name: "Flat Three", year: 2019, published_at: "2023-01-01T00:00:00Z",
        lead_author: "C", authors: ["C"], fresh_play_unit_count: 0, total_play_unit_count: 1,
        playable_for_all: true, content_schema: "7o3x.packet.v1", question_count: 14 },
      { packet_id: "f4", name: "Flat Four", year: 2018, published_at: "2022-01-01T00:00:00Z",
        lead_author: "D", authors: ["D"], fresh_play_unit_count: 1, total_play_unit_count: 1,
        playable_for_all: true, content_schema: "7o3x.packet.v1", question_count: 13 },
    ],
    available_actions: ["packet_select"],
  } as unknown as LobbyResource;

  it("shows question counts and whole-packet freshness instead of theme counters", () => {
    const root = renderLobbyPackets(flatLobby, new I18n("en"), {}, true, vi.fn()).element;
    const one = root.querySelector<HTMLElement>('[data-packet-id="f1"]')!;
    expect(one.textContent).toContain("Questions");
    expect(one.textContent).toContain("12");
    expect(one.textContent).toContain("Fresh for every player");
    expect(one.textContent).not.toContain("1 / 1");
    const two = root.querySelector<HTMLElement>('[data-packet-id="f2"]')!;
    expect(two.textContent).toContain("10");
    expect(two.textContent).toContain("Already played");
  });

  it("offers exactly four question-count sort choices without theme-worded options", () => {
    const root = renderLobbyPackets(flatLobby, new I18n("en"), {}, true, vi.fn()).element;
    const sort = root.querySelector<HTMLSelectElement>("select[aria-label='Sort packets']")!;
    expect(Array.from(sort.options, (option) => option.value)).toEqual([
      "default",
      "questions_desc_fresh_last", "questions_desc",
      "questions_asc_fresh_last", "questions_asc",
      "name_asc", "name_desc", "year_asc", "year_desc",
    ]);
    const labels = Array.from(sort.options, (option) => option.textContent ?? "");
    expect(labels.some((label) => label.toLowerCase().includes("theme"))).toBe(false);
    expect(labels.some((label) => label.includes("Whole-fresh"))).toBe(false);
    expect(sort.value).toBe("questions_desc_fresh_last");
  });

  it("sorts by whole-packet question count with played packets last by default", () => {
    const root = renderLobbyPackets(flatLobby, new I18n("en"), {}, true, vi.fn()).element;
    const ids = (): string[] => Array.from(root.querySelectorAll("[data-packet-id]"),
      (node) => (node as HTMLElement).dataset.packetId ?? "");
    // Fresh first descending (f4=13, f1=12), then played descending (f3=14, f2=10).
    expect(ids()).toEqual(["f4", "f1", "f3", "f2"]);

    const sort = root.querySelector<HTMLSelectElement>("select[aria-label='Sort packets']")!;
    sort.value = "questions_desc";
    sort.dispatchEvent(new Event("change", { bubbles: true }));
    // Freshness ignored: global descending count.
    expect(ids()).toEqual(["f3", "f4", "f1", "f2"]);

    sort.value = "questions_asc_fresh_last";
    sort.dispatchEvent(new Event("change", { bubbles: true }));
    // Fresh first ascending (f1=12, f4=13), then played ascending (f2=10, f3=14).
    expect(ids()).toEqual(["f1", "f4", "f2", "f3"]);

    sort.value = "questions_asc";
    sort.dispatchEvent(new Event("change", { bubbles: true }));
    // Freshness ignored: global ascending count.
    expect(ids()).toEqual(["f2", "f1", "f4", "f3"]);
  });

  it("keeps SI fresh-theme sort choices and semantics unchanged", () => {
    const root = renderLobbyPackets(lobby, new I18n("en"), {}, true, vi.fn()).element;
    const sort = root.querySelector<HTMLSelectElement>("select[aria-label='Sort packets']")!;
    expect(Array.from(sort.options, (option) => option.value)).toEqual([
      "default", "fresh_zeroes_last", "fresh", "fresh_asc",
      "name_asc", "name_desc", "year_asc", "year_desc",
    ]);
    expect(sort.value).toBe("fresh_zeroes_last");
  });
});
