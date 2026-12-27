import { describe, expect, it, vi } from "vitest";
import type { LibraryPacket, LibraryPage, LibraryQuestionStatistics } from "../api/types";
import { I18n } from "../i18n";
import { renderLibrary, renderLibraryReader } from "./library";

const packet: LibraryPacket = {
  packet_id: "packet", version_id: "version", name: "Example <packet>", year: 2020,
  published_at: "2024-01-01", lead_author: "Anna", authors: ["Anna", "Boris"],
  fresh_play_unit_count: 3, total_play_unit_count: 5,
  tournaments: [{ id: "cup", name: "Autumn Cup", slug: "autumn-2026", role: "player" }],
};

describe("library", () => {
  it("links every theme and question coauthor separately, including namesakes", () => {
    const question = { value: 10, text: "Question", answer: "Answer", accepted_answers: [],
      commentary: "", source: "", form: "", author: "Same Name, Same Name",
      authors: ["Same Name", "Same Name"], author_ids: ["first", "second"] };
    const root = renderLibraryReader("Packet", [{ title: "Theme", author: "Alice, Bob",
      authors: ["Alice", "Bob"], author_ids: ["alice", "bob"], questions: [question] }], new I18n("en"));
    expect(Array.from(root.querySelectorAll(".library-page a"), (link) => [
      link.textContent, link.getAttribute("href"),
    ])).toEqual([
      ["Alice", "/authors/alice"], ["Bob", "/authors/bob"],
      ["Same Name", "/authors/first"], ["Same Name", "/authors/second"],
    ]);
  });

  it("sorts by fresh themes ascending by default and shows fresh counts on cards", () => {
    const read: LibraryPacket = { ...packet, version_id: "read", name: "Read packet", year: 2018, fresh_play_unit_count: 0 };
    const fresh: LibraryPacket = { ...packet, version_id: "fresh", name: "Fresh packet", year: 2022, fresh_play_unit_count: 8 };
    const unknown: LibraryPacket = { ...packet, version_id: "unknown", name: "Unknown packet", year: null, fresh_play_unit_count: 1 };
    const root = renderLibrary([fresh, packet, read, unknown], new I18n("en"), {}, vi.fn(), vi.fn(), vi.fn());
    const ids = (): string[] => Array.from(root.querySelectorAll("article"), (card) => card.getAttribute("data-packet-id") ?? "");
    expect(ids()).toEqual(["read", "unknown", "version", "fresh"]);
    expect(root.querySelector("article")!.textContent).toContain("0 / 5");

    const sort = root.querySelector<HTMLSelectElement>("select[aria-label='Sort packets']");
    expect(sort).not.toBeNull();
    expect(sort!.value).toBe("fresh");

    sort!.value = "fresh_desc";
    sort!.dispatchEvent(new Event("change", { bubbles: true }));
    expect(ids()).toEqual(["fresh", "version", "unknown", "read"]);

    sort!.value = "name_asc";
    sort!.dispatchEvent(new Event("change", { bubbles: true }));
    expect(ids()).toEqual(["version", "fresh", "read", "unknown"]);

    sort!.value = "name_desc";
    sort!.dispatchEvent(new Event("change", { bubbles: true }));
    expect(ids()).toEqual(["unknown", "read", "fresh", "version"]);

    sort!.value = "year_asc";
    sort!.dispatchEvent(new Event("change", { bubbles: true }));
    expect(ids()).toEqual(["read", "version", "fresh", "unknown"]);

    sort!.value = "year_desc";
    sort!.dispatchEvent(new Event("change", { bubbles: true }));
    expect(ids()).toEqual(["fresh", "version", "read", "unknown"]);

    sort!.value = "default";
    sort!.dispatchEvent(new Event("change", { bubbles: true }));
    expect(ids()).toEqual(["fresh", "version", "read", "unknown"]);
  });

  it("filters by tournament name/slug, authors and inclusive years, and resets", () => {
    const save = vi.fn();
    const root = renderLibrary([packet], new I18n("en"), {}, save, vi.fn(), vi.fn());
    const input = (name: string, value: string): void => {
      const field = root.querySelector<HTMLInputElement>(`input[name="${name}"]`)!;
      field.value = value;
      field.dispatchEvent(new Event("input"));
    };
    for (const term of ["AUTUMN CUP", "autumn-2026", "example"]) {
      input("search", term);
      expect(root.querySelectorAll("article")).toHaveLength(1);
    }
    input("author", "boris");
    input("year_from", "2020");
    input("year_to", "2020");
    input("publication_from", "2024");
    input("publication_to", "2024");
    expect(root.querySelectorAll("article")).toHaveLength(1);
    input("publication_to", "2023");
    expect(root.querySelectorAll("article")).toHaveLength(0);
    root.querySelector<HTMLButtonElement>('[role="search"] button')!.click();
    expect(root.querySelectorAll("article")).toHaveLength(1);
    expect(save).toHaveBeenLastCalledWith({});
    expect(root.querySelector("packet")).toBeNull();
  });

  it("provides view/download actions and a tournament profile link", () => {
    const access = vi.fn();
    const profile = vi.fn();
    const root = renderLibrary([packet], new I18n("en"), {}, vi.fn(), access, profile);
    const buttons = root.querySelectorAll<HTMLButtonElement>("article button");
    buttons[0]!.click();
    buttons[1]!.click();
    expect(access.mock.calls.map((call) => call[1])).toEqual(["view", "download"]);
    const link = root.querySelector<HTMLAnchorElement>("article a")!;
    expect(link.getAttribute("href")).toBe("/tournaments?role=player&info=cup");
    link.click();
    expect(profile).toHaveBeenCalledWith(packet.tournaments[0]);
  });

  it("renders one theme at a time with dropdown and page-number navigation", () => {
    const question = { value: 10, text: "Question <script>", answer: "Answer", accepted_answers: ["Alternative"], commentary: "Explanation", author: "Writer", source: "Book", form: "Name" };
    const pages: LibraryPage[] = [
      { title: "First", author: "Theme Writer", questions: [question] },
      { title: "Second", author: "", questions: [{ ...question, text: "Second question" }] },
    ];
    const root = renderLibraryReader("Packet", pages, new I18n("en"));
    expect(root.querySelector(".library-page")!.textContent).toContain("Theme: First");
    for (const value of ["Theme Writer", "10) [Form: Name]\nQuestion <script>", "Answer", "Alternative", "Explanation", "Writer", "Book", "Name"]) {
      expect(root.querySelector(".library-page")!.textContent).toContain(value);
    }
    expect(root.querySelector("script")).toBeNull();
    expect(root.querySelector(".library-page")!.textContent).not.toContain("Second question");
    const select = root.querySelector("select")!;
    expect(select.className).toBe("library-theme-select");
    select.value = "1";
    select.dispatchEvent(new Event("change"));
    expect(root.querySelector(".library-page")!.textContent).toContain("Theme: Second");
    expect(root.querySelector('[aria-current="page"]')!.textContent).toBe("2");
    root.querySelector<HTMLButtonElement>("nav button")!.click();
    expect(select.value).toBe("0");
  });

  it("links authors to profiles, shows theme commentary and question statistics", () => {
    const authorId = "11111111-1111-1111-1111-111111111111";
    const playedId = "22222222-2222-2222-2222-222222222222";
    const unplayedId = "33333333-3333-3333-3333-333333333333";
    const question = { value: 10, text: "Question", answer: "Answer", accepted_answers: [], commentary: "", author: "Writer", source: "", form: "" };
    const pages: LibraryPage[] = [
      { title: "First", author: "Theme Writer", commentary: "Theme commentary", author_id: authorId, questions: [{ ...question, id: playedId, author_id: authorId }] },
      { title: "Second", author: "", questions: [{ ...question, text: "Second question", id: unplayedId, author_id: null }] },
    ];
    const statistics: Record<string, LibraryQuestionStatistics> = {
      [playedId]: { views: 8, buzzes: 2, attempts: 2, correct: 1, incorrect: 1, correct_rate: 50, incorrect_rate: 50 },
    };
    const navigate = vi.fn();
    const root = renderLibraryReader("Packet", pages, new I18n("en"), statistics, navigate);
    expect(root.querySelector(".library-page")!.textContent).toContain("Theme commentary");
    const links = root.querySelectorAll<HTMLAnchorElement>(".library-page a");
    expect(links).toHaveLength(2);
    for (const link of links) expect(link.getAttribute("href")).toBe(`/authors/${authorId}`);
    links[0]!.click();
    expect(navigate).toHaveBeenCalledWith(`/authors/${authorId}`);
    const stats = root.querySelector(".library-question-statistics")!;
    expect(stats.textContent).toContain("Views 8");
    expect(stats.textContent).toContain("Buzzes 2");
    expect(stats.textContent).toContain("Correct 50%");
    expect(stats.textContent).toContain("Incorrect 50%");
    const select = root.querySelector("select")!;
    select.value = "1";
    select.dispatchEvent(new Event("change"));
    expect(root.querySelector(".library-page")!.textContent).toContain("has not been played");
    expect(root.querySelector(".library-page a")).toBeNull();
  });

  it("shows testers on page zero before the first theme without shifting theme numbering", () => {
    const question = { value: 10, text: "Question", answer: "Answer", accepted_answers: [],
      commentary: "", source: "", form: "", author: "" };
    const pages: LibraryPage[] = [
      { title: "First", author: "", questions: [question] },
      { title: "Second", author: "", questions: [{ ...question, text: "Second question" }] },
    ];
    const root = renderLibraryReader("Packet", pages, new I18n("en"), undefined, () => {},
      ["Ivan Tester", "Grace Hopper <b>"]);
    expect(root.querySelector(".library-page")!.textContent).toContain("Testers");
    expect(root.querySelector(".library-page")!.textContent).toContain("Ivan Tester");
    expect(root.querySelector(".library-page")!.textContent).toContain("Grace Hopper <b>");
    expect(root.querySelector(".library-page a")).toBeNull();
    const buttons = root.querySelectorAll<HTMLButtonElement>("nav button");
    expect(Array.from(buttons).map((button) => button.textContent)).toEqual(["0", "1", "2"]);
    expect(buttons[0]!.getAttribute("aria-current")).toBe("page");
    expect(root.querySelector<HTMLSelectElement>("select")!.value).toBe("-1");
    buttons[1]!.click();
    expect(root.querySelector(".library-page")!.textContent).toContain("Theme: First");
    expect(root.querySelectorAll<HTMLButtonElement>("nav button")[1]!.getAttribute("aria-current")).toBe("page");
    buttons[0]!.click();
    expect(root.querySelector(".library-page")!.textContent).toContain("Ivan Tester");
    expect(root.querySelector(".library-page")!.textContent).not.toContain("Theme: First");
  });

  it("keeps the reader unchanged when a packet has no testers", () => {
    const question = { value: 10, text: "Question", answer: "Answer", accepted_answers: [],
      commentary: "", source: "", form: "", author: "" };
    const root = renderLibraryReader("Packet", [{ title: "First", author: "", questions: [question] }],
      new I18n("en"), undefined, () => {}, []);
    const buttons = root.querySelectorAll<HTMLButtonElement>("nav button");
    expect(Array.from(buttons).map((button) => button.textContent)).toEqual(["1"]);
    expect(buttons[0]!.getAttribute("aria-current")).toBe("page");
    expect(root.querySelector(".library-page")!.textContent).toContain("Theme: First");
  });

  it("marks the current pagination button so it stands out from its siblings", () => {
    const question = { value: 10, text: "Question", answer: "Answer", accepted_answers: [], commentary: "", author: "", source: "", form: "" };
    const pages: LibraryPage[] = [
      { title: "First", author: "", questions: [question] },
      { title: "Second", author: "", questions: [question] },
    ];
    const root = renderLibraryReader("Packet", pages, new I18n("en"));
    const buttons = root.querySelectorAll<HTMLButtonElement>("nav button");
    expect(buttons).toHaveLength(2);
    expect(buttons[0]!.className).toBe("pagination-page");
    expect(buttons[0]!.getAttribute("aria-current")).toBe("page");
    expect(buttons[1]!.className).toBe("pagination-page");
    expect(buttons[1]!.getAttribute("aria-current")).toBeNull();
    buttons[1]!.click();
    const refreshed = root.querySelectorAll<HTMLButtonElement>("nav button");
    expect(refreshed[1]!.getAttribute("aria-current")).toBe("page");
    expect(refreshed[0]!.getAttribute("aria-current")).toBeNull();
  });

  const flatQuestion = (position: number, text: string, extra: Record<string, unknown> = {}) => ({
    form: "", text, answer: "Answer", accepted_answers: [], rejected_answers: [],
    commentary: "", source: "", author: "", position, id: `rev-${position}`, logical_id: `logical-${position}`, ...extra,
  });

  it("renders flat pages by real position without theme labels or synthetic values", () => {
    const pages: LibraryPage[] = [{
      kind: "questions", content_schema: "7o3x.packet.v1",
      questions: [
        flatQuestion(1, "First flat", { form: "Name", authors: ["Ada", "Bob"],
          author: "Ada, Bob", author_ids: ["ada-id", "bob-id"] }),
        flatQuestion(2, "Second flat", { source: "Book" }),
      ],
    }];
    const statistics: Record<string, LibraryQuestionStatistics> = {
      "rev-1": { views: 3, buzzes: 1, attempts: 1, correct: 1, incorrect: 0, correct_rate: 100, incorrect_rate: 0 },
    };
    const root = renderLibraryReader("Flat packet", pages, new I18n("en"), statistics, vi.fn(), ["Ivan Tester"]);
    // Tester page zero treatment is preserved for flat packets.
    expect(root.querySelector(".library-page")!.textContent).toContain("Ivan Tester");
    const buttons = root.querySelectorAll<HTMLButtonElement>("nav button");
    expect(Array.from(buttons).map((button) => button.textContent)).toEqual(["0", "1"]);
    expect(Array.from(root.querySelectorAll("select option")).map((option) => option.textContent))
      .toEqual(["Testers: 0", "Questions"]);
    buttons[1]!.click();
    const pageText = root.querySelector(".library-page")!.textContent!;
    expect(root.querySelector(".library-page h2")!.textContent).toBe("Questions");
    expect(pageText).not.toContain("Theme:");
    const headings = Array.from(root.querySelectorAll(".library-question h3"), (item) => item.textContent);
    expect(headings).toEqual(["1) [Form: Name]\nFirst flat", "2) Second flat"]);
    expect(pageText).not.toContain("undefined");
    expect(pageText).toContain("Book");
    expect(Array.from(root.querySelectorAll(".library-page a"), (link) => [
      link.textContent, link.getAttribute("href"),
    ])).toEqual([["Ada", "/authors/ada-id"], ["Bob", "/authors/bob-id"]]);
    const stats = root.querySelectorAll(".library-question-statistics");
    expect(stats[0]!.textContent).toContain("Views 3");
    expect(stats[1]!.textContent).toContain("has not been played");
  });

  it("reports unknown page kinds safely instead of guessing a shape", () => {
    const root = renderLibraryReader("Packet", [{ kind: "future.v9" }], new I18n("en"));
    expect(root.querySelector(".library-page")!.textContent).toContain("not supported");
    expect(root.querySelector(".library-question")).toBeNull();
    expect(root.querySelector(".library-page")!.textContent).not.toContain("Theme:");
  });

  it("shows flat cards with question counts and whole-packet freshness, keeping SI theme counters", () => {
    const flat: LibraryPacket = { ...packet, version_id: "flat", name: "Flat packet",
      content_schema: "7o3x.packet.v1", ruleset_key: "7o3x", ruleset_version: 1,
      question_count: 48, fresh_play_unit_count: 1, total_play_unit_count: 1 };
    const readFlat: LibraryPacket = { ...flat, version_id: "flat-read", fresh_play_unit_count: 0 };
    const root = renderLibrary([flat, readFlat, packet], new I18n("en"), {}, vi.fn(), vi.fn(), vi.fn());
    const card = (id: string): HTMLElement =>
      root.querySelector<HTMLElement>(`article[data-packet-id="${id}"]`)!;
    expect(card("flat").textContent).toContain("Questions");
    expect(card("flat").textContent).toContain("48");
    expect(card("flat").textContent).toContain("Whole-packet freshness");
    expect(card("flat").textContent).toContain("Fresh for you");
    expect(card("flat").textContent).not.toContain("1 / 1");
    expect(card("flat").textContent).not.toContain("Themes fresh");
    expect(card("flat-read").textContent).toContain("Already read");
    expect(card("version").textContent).toContain("Themes fresh for you / total");
    expect(card("version").textContent).toContain("3 / 5");
    expect(card("version").textContent).not.toContain("Whole-packet freshness");
  });
});
