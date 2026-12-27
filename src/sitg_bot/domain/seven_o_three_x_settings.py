from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from typing import Any

from sitg_bot.domain.game_settings import GameSettings


@dataclass(frozen=True, slots=True)
class SevenOThreeXSettings:
    """Ruleset parameters only; access, appeals and mutability remain tournament policy."""

    correct_target: int = 7
    incorrect_target: int = 3
    ready_delay: float = 3.0
    message_delay: float = 3.0
    question_token_delay: float = 0.6
    question_token_target_chars: int = 18
    question_fully_read_indication: bool = True
    buzz_timer_countdown_delay: float = 0.0
    buzz_timeout: float = 10.0
    answer_timeout: float = 15.0
    between_questions_delay: float = 3.0
    pausing_allowed: bool = True
    minimum_players: int = 4
    maximum_players: int = 4
    question_count: int | None = None

    def __post_init__(self) -> None:
        for name in ("correct_target", "incorrect_target"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.question_count is not None and (
            isinstance(self.question_count, bool)
            or not isinstance(self.question_count, int)
            or self.question_count < 1
        ):
            raise ValueError("question_count must be a positive integer or null")
        # Reuse the host's validation and technical limits without exposing SI settings.
        GameSettings(**self.shared_parameters())

    @property
    def ready_delta(self) -> timedelta:
        return timedelta(seconds=self.ready_delay)

    @property
    def message_delta(self) -> timedelta:
        return timedelta(seconds=self.message_delay)

    @property
    def token_delta(self) -> timedelta:
        return timedelta(seconds=self.question_token_delay)

    @property
    def buzz_timer_countdown_delta(self) -> timedelta:
        return timedelta(seconds=self.buzz_timer_countdown_delay)

    @property
    def buzz_delta(self) -> timedelta:
        return timedelta(seconds=self.buzz_timeout)

    @property
    def answer_delta(self) -> timedelta:
        return timedelta(seconds=self.answer_timeout)

    @property
    def between_questions_delta(self) -> timedelta:
        return timedelta(seconds=self.between_questions_delay)

    def shared_parameters(self) -> dict[str, Any]:
        return {key: value for key, value in self.to_dict().items()
                if key not in {"correct_target", "incorrect_target", "question_count"}}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any] | None = None) -> SevenOThreeXSettings:
        values = values or {}
        unknown = set(values) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"Unknown 7o3x setting: {sorted(unknown)[0]}")
        return cls(**values)

    def updated(self, changes: Mapping[str, Any]) -> SevenOThreeXSettings:
        unknown = set(changes) - set(self.__dataclass_fields__)
        if unknown:
            raise ValueError(f"Unknown 7o3x setting: {sorted(unknown)[0]}")
        return replace(self, **changes)
