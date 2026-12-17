import { describe, expect, it, vi } from "vitest";
import type { AuthorsResource, AuthorStatistics } from "../api/types";
import { I18n } from "../i18n";
import { matchRoute } from "../routing/routes";
import { renderAuthorProfile, renderAuthors } from "./authors";

const id = "11111111-1111-1111-1111-111111111111";
const rulesets = [
  { key: "si", name: "Своя игра" },
  { key: "7o3x", name: "7 из 30" },
];
const catalogue: AuthorsResource = {
  kind: "authors", state: "ready", ruleset_key: "si", rulesets, items: [
    { id, display_name: "Ada <b>Author</b>", tournament_count: 2, question_count: 20 },
    { id: "22222222-2222-2222-2222-222222222222", display_name: "Bob", tournament_count: 4, question_count: 10 },
  ],
};
const statistics: AuthorStatistics = {
  presentations: 4, solved: 1, exposures: 8, buzzes: 2, attempts: 2, correct: 1, timeouts: 1,
  buzz_rate: 25, accuracy: 50, solved_rate: 25,
};

describe("player author views", () => {
  it("supports name search, numeric sorting, saved filters and profile navigation", () => {
    const save = vi.fn(), navigate = vi.fn();
    const node = renderAuthors(catalogue, new I18n("en"), {}, save, navigate);
    expect(node.querySelector("b")).toBeNull();
    expect(node.querySelectorAll("article")).toHaveLength(2);
    const sort = node.querySelector("select")!;
    sort.value = "question_count:asc";
    sort.dispatchEvent(new Event("change"));
    expect(node.querySelector("article")?.textContent).toContain("Bob");
    const search = node.querySelector("input")!;
    search.value = "ADA";
    search.dispatchEvent(new Event("input"));
    expect(node.querySelectorAll("article")).toHaveLength(1);
    expect(save).toHaveBeenLastCalledWith({ search: "ADA", order: "question_count:asc", ruleset: "si" });
    node.querySelector("a")!.click();
    expect(navigate).toHaveBeenCalledWith(`/authors/${id}?ruleset=si`);
    search.value = "nobody";
    search.dispatchEvent(new Event("input"));
    expect(node.textContent).toContain("No authors found.");
  });

  it("renders aggregates, per-value accuracy and honest empty samples", () => {
    const navigate = vi.fn();
    const node = renderAuthorProfile({
      kind: "author_profile", state: "ready", author: catalogue.items[0]!,
      ruleset_key: "si", rulesets, statistics,
      by_value: [{ ...statistics, value: 10 }, { ...statistics, value: 20, attempts: 0, accuracy: null }],
    }, new I18n("en"), navigate);
    expect(node.textContent).toContain("50%");
    expect(node.textContent).toContain("25%");
    expect(node.querySelectorAll("tbody tr")).toHaveLength(2);
    expect(node.querySelectorAll("tbody tr")[1]?.textContent).toContain("—");
    expect(node.querySelector("b")).toBeNull();
    node.querySelector("button")!.click();
    expect(navigate).toHaveBeenCalledWith("/authors?ruleset=si");
    const empty = renderAuthorProfile({
      kind: "author_profile", state: "ready", author: catalogue.items[0]!,
      ruleset_key: "si", rulesets,
      statistics: { ...statistics, presentations: 0 }, by_value: [],
    }, new I18n("en"), navigate);
    expect(empty.textContent).toContain("No finalized question statistics yet.");
    expect(empty.querySelector("table")).toBeNull();
  });

  it("keeps one shared author identity with strictly separated per-ruleset metrics", () => {
    const navigate = vi.fn();
    const si = renderAuthorProfile({
      kind: "author_profile", state: "ready", author: catalogue.items[0]!,
      ruleset_key: "si", rulesets, statistics,
      by_value: [{ ...statistics, value: 10 }],
    }, new I18n("en"), navigate);
    const flat = renderAuthorProfile({
      kind: "author_profile", state: "ready",
      author: { ...catalogue.items[0]!, tournament_count: 1, question_count: 5 },
      ruleset_key: "7o3x", rulesets,
      statistics: { ...statistics, presentations: 5, correct: 3, accuracy: 60 },
      by_value: [],
    }, new I18n("en"), navigate);
    // Same author name/identity in both rulesets, but never merged counts.
    expect(si.querySelector("h2")!.textContent).toBe(flat.querySelector("h2")!.textContent);
    expect(si.textContent).toContain("20");
    expect(flat.textContent).toContain("5");
    expect(flat.textContent).not.toContain("20");
    // Flat by_value is empty: no empty SI point table or phantom value rows.
    expect(flat.querySelector("table")).toBeNull();
    expect(flat.textContent).not.toContain("Performance by question value");
    expect(flat.textContent).toContain("60%");
    expect(si.querySelectorAll("tbody tr")).toHaveLength(1);
  });

  it("selects a ruleset, forwards it in navigation and preserves it on back", () => {
    const save = vi.fn(), navigate = vi.fn();
    const catalogueNode = renderAuthors(
      { ...catalogue, ruleset_key: "7o3x" }, new I18n("en"), {}, save, navigate);
    const selector = catalogueNode.querySelector<HTMLSelectElement>("#authors-ruleset")!;
    expect(selector.value).toBe("7o3x");
    expect([...selector.options].map((option) => option.value)).toEqual(["si", "7o3x"]);
    selector.value = "si";
    selector.dispatchEvent(new Event("change"));
    expect(save).toHaveBeenLastCalledWith({ search: "", order: "display_name:asc", ruleset: "si" });
    expect(navigate).toHaveBeenCalledWith("/authors?ruleset=si");
    // Catalogue links keep the selected ruleset so the profile never mixes metrics.
    catalogueNode.querySelector("a")!.click();
    expect(navigate).toHaveBeenLastCalledWith(`/authors/${id}?ruleset=7o3x`);

    const profileSave = vi.fn();
    const profileNode = renderAuthorProfile({
      kind: "author_profile", state: "ready", author: catalogue.items[0]!,
      ruleset_key: "7o3x", rulesets, statistics: { ...statistics, presentations: 0 }, by_value: [],
    }, new I18n("en"), navigate, profileSave);
    const profileSelector = profileNode.querySelector<HTMLSelectElement>("#authors-ruleset")!;
    expect(profileSelector.value).toBe("7o3x");
    profileSelector.value = "si";
    profileSelector.dispatchEvent(new Event("change"));
    expect(profileSave).toHaveBeenLastCalledWith({ ruleset: "si" });
    expect(navigate).toHaveBeenLastCalledWith(`/authors/${id}?ruleset=si`);
    profileNode.querySelector("button")!.click();
    expect(navigate).toHaveBeenLastCalledWith("/authors?ruleset=7o3x");
  });

  it("disables the ruleset selector without registered rulesets", () => {
    const navigate = vi.fn();
    const node = renderAuthors(
      { ...catalogue, ruleset_key: null, rulesets: [] }, new I18n("en"), {}, vi.fn(), navigate);
    const selector = node.querySelector<HTMLSelectElement>("#authors-ruleset")!;
    expect(selector.disabled).toBe(true);
    node.querySelector("a")!.click();
    expect(navigate).toHaveBeenCalledWith(`/authors/${id}`);
  });

  it("resolves the catalogue, profile and existing link form independently", () => {
    expect(matchRoute({ pathname: "/authors", search: "" }).id).toBe("authors");
    expect(matchRoute({ pathname: `/authors/${id}`, search: "" }).params.author_id).toBe(id);
    expect(matchRoute({ pathname: "/authors/link", search: "" }).id).toBe("authors_link");
  });
});
