import type { I18n } from "../i18n";
import { element } from "./dom";

/**
 * Flat 7o3x participant facts. SI participants never carry them, so presence of
 * the counter pair is the discrimination between flat and legacy scalar scores.
 */
export interface FlatParticipantFacts {
  correct_count?: number | null;
  incorrect_count?: number | null;
  outcome?: string | null;
  winning_order?: number | null;
}

export function hasFlatFacts(participant: FlatParticipantFacts): boolean {
  return participant.correct_count !== undefined || participant.incorrect_count !== undefined;
}

/** Real correct/incorrect score pair; the retained scalar score is not a flat fact. */
export function flatScorePair(participant: FlatParticipantFacts, i18n: I18n): HTMLElement {
  return element("span", { className: "game-participant-score flat-score-pair" },
    element("span", { className: "answer-correct-text", title: i18n.t("profile.correct") },
      String(participant.correct_count ?? 0)),
    " / ",
    element("span", { className: "answer-incorrect-text", title: i18n.t("profile.incorrect") },
      String(participant.incorrect_count ?? 0)));
}

/** Won/lost badge; winners keep their chronological winning order.
 *
 * A null outcome carries no authoritative spectator fact: observers live in a
 * separate backend record and never appear as participant rows, and an
 * unanswered participant may simply have finished without answers. Only the
 * backend-set won/lost outcomes are labeled; every other row keeps its counter
 * pair and place without a fabricated status.
 */
export function flatOutcomeBadge(participant: FlatParticipantFacts, i18n: I18n): HTMLElement | null {
  if (!hasFlatFacts(participant)) return null;
  const won = participant.outcome === "won";
  const lost = participant.outcome === "lost";
  if (!won && !lost) return null;
  const label = won ? i18n.t("profile.outcome_won") : i18n.t("profile.outcome_lost");
  const order = won && participant.winning_order != null ? participant.winning_order : null;
  return element("span", {
    className: `game-participant-outcome outcome-${won ? "won" : "lost"}`,
    title: order !== null ? `${i18n.t("profile.winning_order")}: ${order}` : undefined,
    "aria-label": order !== null ? `${label} (${i18n.t("profile.winning_order")}: ${order})` : label,
  }, order !== null ? `${label} · ${order}` : label);
}
