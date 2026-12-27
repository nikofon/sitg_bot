"""7o3x v1 contracts; registered in sitg_bot.registries and pinned by descriptor migration."""

from __future__ import annotations

import random
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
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
from sitg_bot.domain.packet import FLAT_PACKET_SCHEMA, FlatPacket, Packet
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
class SevenOThreeXRuleset:
    """Parameter, content and assignment contract; composed into DEFAULT_RULESETS.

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
                         "maximum_players", "question_token_target_chars", "question_count"}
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
        settings = self._settings(parameters)
        violations: list[ValidationViolation] = []
        if (isinstance(player_count, bool) or not isinstance(player_count, int)
                or not 1 <= player_count <= MAX_PLAYERS):
            violations.append(ValidationViolation(
                "ruleset_player_limit_exceeded",
                {"minimum": 1, "maximum": MAX_PLAYERS, "actual": player_count},
            ))
        if packet_count < 1:
            violations.append(ValidationViolation("packet_not_playable", {"reason": "missing"}))
        if any(not self._valid_unit(unit) for unit in available_play_units):
            violations.append(ValidationViolation(
                "packet_content_incompatible", {},
            ))
        available = len({unit.logical_id for unit in available_play_units})
        required = settings.question_count or 1
        if available < required:
            violations.append(ValidationViolation(
                "insufficient_fresh_content",
                {"required": required, "available": available, "unit": "question"},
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
        selected = {version_id: order for order, version_id in enumerate(packet_version_ids)}
        if len(selected) != len(packet_version_ids) or any(
            unit.packet_version_id not in selected for unit in available_play_units
        ):
            raise ValueError("packet_content_incompatible")

        def placement(unit: PlayUnit) -> tuple[int, int]:
            return selected[unit.packet_version_id], unit.position

        unique: dict[UUID, PlayUnit] = {}
        for unit in sorted(available_play_units, key=placement):
            unique.setdefault(unit.logical_id, unit)
        chosen = list(unique.values())
        stored_seed = seed if seed is not None else secrets.token_hex(32)
        if settings.question_count is not None and settings.question_count < len(chosen):
            chosen = sorted(
                random.Random(stored_seed).sample(chosen, settings.question_count), key=placement,
            )
        frozen_units = tuple(replace(
            unit, question_revision_ids=(unit.revision_id,), claims=tuple(unit.claims),
            metadata=MappingProxyType({"content_schema": FLAT_PACKET_SCHEMA}),
        ) for unit in chosen)
        return AssignmentPlan(
            ruleset_key=self.key, ruleset_version=self.version,
            parameters=MappingProxyType(settings.to_dict()),
            packet_version_ids=tuple(packet_version_ids), play_units=frozen_units,
            seed=stored_seed,
            initial_state=MappingProxyType({
                "phase": "lobby", "next_question": 0,
                "exposure_boundary": "successful_start",
            }),
        )

    @staticmethod
    def _valid_unit(unit: PlayUnit) -> bool:
        return (
            unit.kind == "7o3x_question"
            and unit.position > 0
            and unit.metadata.get("content_schema") == FLAT_PACKET_SCHEMA
            and tuple(unit.question_revision_ids) == (unit.revision_id,)
            and tuple(unit.claims) == (ExposureClaim("question", unit.logical_id),)
        )

    @staticmethod
    def _settings(parameters: RulesetParameters) -> SevenOThreeXSettings:
        if not isinstance(parameters, SevenOThreeXSettings):
            raise TypeError("7o3x requires 7o3x game settings")
        return parameters
