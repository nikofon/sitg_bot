"""Dormant 7o3x v1 contracts; activation awaits combined creation/delivery integration."""

from __future__ import annotations

import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal
from uuid import UUID

from sitg_bot.domain.game_rulesets import (
    AssignmentPlan,
    ExposureClaim,
    ParameterDefinition,
    PlayUnit,
    RulesetParameters,
    ValidationViolation,
    judge_text_answer,
)
from sitg_bot.domain.game_settings import MAX_PLAYERS
from sitg_bot.domain.packet import FLAT_PACKET_SCHEMA, MAX_PACKET_QUESTIONS, FlatPacket, Packet
from sitg_bot.domain.seven_o_three_x_settings import SevenOThreeXSettings


@dataclass(frozen=True, slots=True)
class AnswerCounts:
    correct: int = 0
    incorrect: int = 0

    def __post_init__(self) -> None:
        for value in (self.correct, self.incorrect):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("Answer counts must be non-negative integers")

    def add_answer(self, correct: bool) -> AnswerCounts:
        if not isinstance(correct, bool):
            raise ValueError("Answer judgment must be boolean")
        return AnswerCounts(self.correct + int(correct), self.incorrect + int(not correct))

    def terminal_status(
        self, settings: SevenOThreeXSettings,
    ) -> Literal["won", "lost"] | None:
        won = self.correct >= settings.correct_target
        lost = self.incorrect >= settings.incorrect_target
        if won and lost:
            # Totals alone cannot determine chronology; execution uses recalculate_answers.
            raise ValueError("Both targets reached; chronological answer facts are required")
        return "won" if won else "lost" if lost else None

    def to_dict(self) -> dict[str, int]:
        return {"correct": self.correct, "incorrect": self.incorrect}


def ranking_key(counts: AnswerCounts, *, won_at: int | None = None) -> tuple[int, ...]:
    """Descending key. won_at is the persisted ordered winning-answer event, not wall time.

    The execution owner supplies the effective winning event after appeal adjudication.
    No seat, ID, elapsed wall time or other hidden tie breaker belongs in this key.
    """
    if won_at is not None:
        if isinstance(won_at, bool) or not isinstance(won_at, int) or won_at < 1:
            raise ValueError("Winning event order must be a positive integer")
        return (1, -won_at)
    return (0, counts.correct, -counts.incorrect)


@dataclass(frozen=True, slots=True)
class EffectiveAnswer:
    """An original answer event with its current judgment; None is neutralized."""

    order: int
    correct: bool | None


@dataclass(frozen=True, slots=True)
class CounterResult:
    counts: AnswerCounts
    outcome: Literal["won", "lost"] | None
    winning_order: int | None


def recalculate_answers(
    answers: Sequence[EffectiveAnswer], settings: SevenOThreeXSettings,
) -> CounterResult:
    """Reduce corrected chronological facts without replay or hypothetical answers.

    The first effective threshold crossing determines terminal status. All subsequent
    actual facts remain counted, even if a correction moved the crossing earlier.
    Thus a corrected history with both totals at target has an unambiguous outcome.
    """
    counts = AnswerCounts()
    outcome = None
    winning_order = None
    previous_order = 0
    for answer in answers:
        if (isinstance(answer.order, bool) or not isinstance(answer.order, int)
                or answer.order <= previous_order):
            raise ValueError("Answer events must have increasing positive orders")
        previous_order = answer.order
        if answer.correct is None:
            continue
        counts = counts.add_answer(answer.correct)
        if outcome is None:
            if counts.correct >= settings.correct_target:
                outcome, winning_order = "won", answer.order
            elif counts.incorrect >= settings.incorrect_target:
                outcome = "lost"
    return CounterResult(counts, outcome, winning_order)


@dataclass(frozen=True, slots=True)
class QuestionIdentity:
    """A stored question placement, supplied in packet order by the content adapter."""

    logical_id: UUID
    revision_id: UUID


def fresh_packet_unit(
    unit: PlayUnit, unavailable_claims: Sequence[ExposureClaim], *, blocked: bool = False,
) -> PlayUnit | None:
    """Adapter filtering: one conflicting question invalidates the entire packet.

    unavailable_claims is the union of live reservations and burns for all participants,
    read in the caller's transaction. Observers are handled by the shared consent policy.
    """
    if blocked or set(unit.claims).intersection(unavailable_claims):
        return None
    return unit


def packet_play_unit(
    *,
    packet_id: UUID,
    packet_version_id: UUID,
    questions: Sequence[QuestionIdentity],
    packet_order: int = 1,
) -> PlayUnit:
    """Same-version adapter seam: project the COMPLETE packet or return no unit.

    The adapter must reject a blocked packet or ANY reserved/burnt question claim for
    ANY participant. Never pass a fresh subset: the packet itself is the play unit,
    while exposure remains question-based and globally canonical.
    """
    if not 1 <= len(questions) <= MAX_PACKET_QUESTIONS:
        raise ValueError(f"A packet must contain 1–{MAX_PACKET_QUESTIONS} questions")
    if len({question.logical_id for question in questions}) != len(questions):
        raise ValueError("A packet must not repeat a logical question")
    if len({question.revision_id for question in questions}) != len(questions):
        raise ValueError("A packet must not repeat a question revision")
    return PlayUnit(
        kind="7o3x_packet",
        logical_id=packet_id,
        revision_id=packet_version_id,
        packet_version_id=packet_version_id,
        packet_order=packet_order,
        position=1,
        question_revision_ids=tuple(question.revision_id for question in questions),
        claims=tuple(ExposureClaim("question", question.logical_id) for question in questions),
        metadata=MappingProxyType({
            "content_schema": FLAT_PACKET_SCHEMA,
            "question_count": len(questions),
        }),
    )


@dataclass(frozen=True, slots=True)
class SevenOThreeXRuleset:
    """Parameter, content and assignment contract; deliberately absent from DEFAULT_RULESETS.

    The persistent host uses the counter reduction/ranking contract above instead of SI's
    scalar score/value methods. Only Ladder is supported by tournament compatibility checks.
    """

    key: str = "7o3x"
    version: int = 1

    @property
    def parameter_names(self) -> frozenset[str]:
        return frozenset(SevenOThreeXSettings.__dataclass_fields__)

    @property
    def parameter_definitions(self) -> tuple[ParameterDefinition, ...]:
        integer_names = {"correct_target", "incorrect_target", "minimum_players",
                         "maximum_players", "question_token_target_chars"}
        boolean_names = {"pausing_allowed", "question_fully_read_indication"}
        return tuple(ParameterDefinition(
            name,
            ("integer" if name in integer_names
             else "boolean" if name in boolean_names else "number"),
            f"ruleset.7o3x.{name}.description",
        ) for name in SevenOThreeXSettings.__dataclass_fields__)

    def parameters(self, values: Mapping[str, Any] | None = None) -> SevenOThreeXSettings:
        return SevenOThreeXSettings.from_mapping(values)

    def packet_editor(self, parameters: RulesetParameters) -> Mapping[str, Any]:
        self._settings(parameters)
        return {
            "schema": FLAT_PACKET_SCHEMA,
            "page_collection": "questions",
            "packet_fields": ("name", "language", "lead_author", "year", "testers"),
            "question_fields": (
                "form", "text", "answer", "accepted_answers", "rejected_answers",
                "commentary", "source", "authors",
            ),
            "import_formats": ("json",),
        }

    def validate_content(
        self, packet: Packet | FlatPacket, parameters: RulesetParameters,
    ) -> tuple[str, ...]:
        self._settings(parameters)
        return () if isinstance(packet, FlatPacket) else ("7o3x requires a flat packet",)

    def judge_answer(
        self, submitted: str, accepted_answers: Sequence[str], *,
        rejected_answers: Sequence[str] = (),
    ) -> bool:
        return judge_text_answer(submitted, accepted_answers, rejected_answers=rejected_answers)

    def validate_lobby(
        self, *, player_count: int, packet_count: int,
        available_play_units: Sequence[PlayUnit], parameters: RulesetParameters,
    ) -> tuple[ValidationViolation, ...]:
        self._settings(parameters)
        violations: list[ValidationViolation] = []
        if (isinstance(player_count, bool) or not isinstance(player_count, int)
                or not 1 <= player_count <= MAX_PLAYERS):
            violations.append(ValidationViolation(
                "ruleset_player_limit_exceeded",
                {"minimum": 1, "maximum": MAX_PLAYERS, "actual": player_count},
            ))
        if packet_count != 1:
            violations.append(ValidationViolation(
                "ruleset_packet_limit_exceeded", {"required": 1, "actual": packet_count},
            ))
        if not available_play_units:
            violations.append(ValidationViolation(
                "insufficient_fresh_content", {"required": 1, "available": 0},
            ))
        elif len(available_play_units) != 1 or not self._valid_unit(available_play_units[0]):
            violations.append(ValidationViolation(
                "packet_content_incompatible", {"reason": "one_complete_flat_packet_required"},
            ))
        return tuple(violations)

    def prepare_assignment(
        self, *, player_count: int, packet_version_ids: Sequence[UUID],
        available_play_units: Sequence[PlayUnit], parameters: RulesetParameters,
        seed: str | None = None,
    ) -> AssignmentPlan:
        settings = self._settings(parameters)
        violations = self.validate_lobby(
            player_count=player_count, packet_count=len(packet_version_ids),
            available_play_units=available_play_units, parameters=settings,
        )
        if violations:
            raise ValueError(violations[0].code)
        unit = available_play_units[0]
        if unit.packet_version_id != packet_version_ids[0]:
            raise ValueError("packet_content_incompatible")
        # Copy the adapter's inputs. A mutable adapter mapping cannot alter a stored plan.
        frozen_unit = PlayUnit(
            kind=unit.kind, logical_id=unit.logical_id, revision_id=unit.revision_id,
            packet_version_id=unit.packet_version_id, packet_order=unit.packet_order,
            position=unit.position, question_revision_ids=tuple(unit.question_revision_ids),
            claims=tuple(unit.claims), metadata=MappingProxyType({
                "content_schema": FLAT_PACKET_SCHEMA,
                "question_count": len(unit.question_revision_ids),
            }),
        )
        return AssignmentPlan(
            ruleset_key=self.key, ruleset_version=self.version,
            parameters=MappingProxyType(settings.to_dict()),
            packet_version_ids=tuple(packet_version_ids), play_units=(frozen_unit,),
            seed=seed if seed is not None else secrets.token_hex(32),
            initial_state=MappingProxyType({
                "phase": "lobby", "next_question": 0,
                "exposure_boundary": "successful_start",
            }),
        )

    @staticmethod
    def _valid_unit(unit: PlayUnit) -> bool:
        return (
            unit.kind == "7o3x_packet"
            and unit.revision_id == unit.packet_version_id
            and unit.position == 1
            and unit.metadata.get("content_schema") == FLAT_PACKET_SCHEMA
            and 1 <= len(unit.question_revision_ids) <= MAX_PACKET_QUESTIONS
            and unit.metadata.get("question_count") == len(unit.question_revision_ids)
            and len(set(unit.question_revision_ids)) == len(unit.question_revision_ids)
            and len(unit.claims) == len(unit.question_revision_ids)
            and all(claim.namespace == "question" for claim in unit.claims)
            and len(set(unit.claims)) == len(unit.claims)
        )

    @staticmethod
    def _settings(parameters: RulesetParameters) -> SevenOThreeXSettings:
        if not isinstance(parameters, SevenOThreeXSettings):
            raise TypeError("7o3x requires 7o3x game settings")
        return parameters
