"""Player-facing author catalogue and aggregate, spoiler-free per-ruleset performance.

Author identities are shared between rulesets; competitive statistics are not.
SI profiles keep their per-value groups; flat 7o3x profiles aggregate counter
facts without values, themes, or SI suspicion reinterpretation.
"""

from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sitg_bot.domain.packet import FLAT_PACKET_SCHEMA
from sitg_bot.storage.authorship import authorship_rows
from sitg_bot.storage.database import Database
from sitg_bot.storage.models import (
    AnswerAttemptRecord,
    AppealRecord,
    AuthorRecord,
    GameRecord,
    GameRulesetVersionRecord,
    GameThemeRecord,
    LogicalQuestionRecord,
    PacketQuestionRecord,
    PacketVersionRecord,
    PlayerQuestionStateRecord,
    QuestionRevisionRecord,
    QuestionRoundRecord,
    TournamentAuthorRecord,
    TournamentRecord,
)

SI_RULESET_KEY = "si"
FLAT_RULESET_KEY = "7o3x"
SI_CONTENT_SCHEMA = "si.packet.v1"


def _author_cards(ruleset_key: str = SI_RULESET_KEY):
    flat = ruleset_key == FLAT_RULESET_KEY
    content_schema = FLAT_PACKET_SCHEMA if flat else SI_CONTENT_SCHEMA
    attribution = authorship_rows(LogicalQuestionRecord)
    questions = select(
        attribution.c.author_id,
        func.count().label("count"),
    ).join(
        LogicalQuestionRecord, LogicalQuestionRecord.id == attribution.c.content_id,
    ).where(select(PacketVersionRecord.id).where(
        PacketVersionRecord.packet_id == LogicalQuestionRecord.packet_id,
        PacketVersionRecord.content_schema == content_schema,
    ).exists()).group_by(attribution.c.author_id).subquery()
    tournaments = select(
        TournamentAuthorRecord.author_id, func.count().label("count"),
    ).join(TournamentRecord, TournamentRecord.id == TournamentAuthorRecord.tournament_id).join(
        GameRulesetVersionRecord,
        GameRulesetVersionRecord.id == TournamentRecord.game_ruleset_version_id,
    ).where(GameRulesetVersionRecord.key == ruleset_key).group_by(
        TournamentAuthorRecord.author_id,
    ).subquery()
    return select(
        AuthorRecord.id, AuthorRecord.display_name,
        func.coalesce(tournaments.c.count, 0).label("tournament_count"),
        func.coalesce(questions.c.count, 0).label("question_count"),
    ).outerjoin(tournaments, tournaments.c.author_id == AuthorRecord.id).outerjoin(
        questions, questions.c.author_id == AuthorRecord.id,
    )


def _rates(counts: dict) -> dict:
    def percentage(numerator: str, denominator: str) -> float | None:
        return (
            round(counts[numerator] * 100 / counts[denominator], 1)
            if counts[denominator] else None
        )

    return {
        **counts,
        "buzz_rate": percentage("buzzes", "exposures"),
        "accuracy": percentage("correct", "attempts"),
        "solved_rate": percentage("solved", "presentations"),
    }


class AuthorProfileService:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    async def _known_rulesets(session: AsyncSession) -> dict[str, str]:
        versions = (
            await session.execute(
                select(GameRulesetVersionRecord).order_by(
                    GameRulesetVersionRecord.key, GameRulesetVersionRecord.version.desc()
                )
            )
        ).scalars()
        names: dict[str, str] = {}
        for version in versions:
            names.setdefault(version.key, version.name)
        return names

    @classmethod
    async def _selected_ruleset(
        cls, session: AsyncSession, ruleset_key: str | None
    ) -> tuple[str, list[dict[str, str]]]:
        names = await cls._known_rulesets(session)
        selected = ruleset_key or SI_RULESET_KEY
        if selected not in names:
            raise ValueError("Unknown ruleset")
        return selected, [{"key": key, "name": name} for key, name in names.items()]

    async def catalogue(self, ruleset_key: str | None = None) -> dict:
        async with self.database.sessions() as session:
            selected, rulesets = await self._selected_ruleset(session, ruleset_key)
            rows = await session.execute(_author_cards(selected).order_by(
                func.lower(AuthorRecord.display_name), AuthorRecord.id,
            ))
            return {
                "kind": "authors", "state": "ready",
                "ruleset_key": selected, "rulesets": rulesets,
                "items": [dict(row) for row in rows.mappings()],
            }

    async def profile(self, author_id: UUID, ruleset_key: str | None = None) -> dict:
        async with self.database.sessions() as session:
            selected, rulesets = await self._selected_ruleset(session, ruleset_key)
            author = (await session.execute(
                _author_cards(selected).where(AuthorRecord.id == author_id)
            )).mappings().one_or_none()
            if author is None:
                raise LookupError("Author not found")
            statistics = (
                await self._flat_profile(session, author_id, selected)
                if selected == FLAT_RULESET_KEY
                else await self._si_profile(session, author_id)
            )
            return {
                "kind": "author_profile", "state": "ready", "author": dict(author),
                "ruleset_key": selected, "rulesets": rulesets, **statistics,
            }

    async def _si_profile(self, session: AsyncSession, author_id: UUID) -> dict:
        # Pin the value to the played packet/theme revision. The same question
        # revision may occur in several corrected packet versions.
        rounds = select(
            QuestionRoundRecord.id, PacketQuestionRecord.value,
        ).join(GameRecord, GameRecord.id == QuestionRoundRecord.game_id).join(
            GameRulesetVersionRecord,
            GameRulesetVersionRecord.id == GameRecord.game_ruleset_version_id,
        ).join(
            QuestionRevisionRecord,
            QuestionRevisionRecord.id == QuestionRoundRecord.question_revision_id,
        ).join(
            LogicalQuestionRecord,
            LogicalQuestionRecord.id == QuestionRevisionRecord.question_id,
        ).join(
            PacketQuestionRecord,
            PacketQuestionRecord.question_revision_id == QuestionRevisionRecord.id,
        ).join(GameThemeRecord, and_(
            GameThemeRecord.game_id == GameRecord.id,
            GameThemeRecord.theme_revision_id == PacketQuestionRecord.theme_revision_id,
            GameThemeRecord.source_packet_version_id == PacketQuestionRecord.packet_version_id,
        )).where(
            LogicalQuestionRecord.has_author(author_id),
            GameRulesetVersionRecord.key == "si",
            GameRecord.status == "finalized",
            QuestionRoundRecord.status == "completed",
            QuestionRoundRecord.started_at.is_not(None),
            ~select(AppealRecord.id).where(
                AppealRecord.game_id == GameRecord.id,
                AppealRecord.status.not_in(("accepted", "rejected")),
            ).exists(),
        ).subquery()

        # State rows are created only for players eligible at presentation (or
        # reconnection). `eligible` later becomes false after answering/leaving.
        exposures = select(
            PlayerQuestionStateRecord.round_id,
            func.count().label("exposures"),
            func.count().filter(
                PlayerQuestionStateRecord.accepted_buzz_order.is_not(None)
            ).label("buzzes"),
        ).join(rounds, rounds.c.id == PlayerQuestionStateRecord.round_id).group_by(
            PlayerQuestionStateRecord.round_id,
        ).subquery()
        attempts = select(
            AnswerAttemptRecord.round_id,
            func.count().label("attempts"),
            func.count().filter(AnswerAttemptRecord.final_correct).label("correct"),
            func.count().filter(AnswerAttemptRecord.timed_out).label("timeouts"),
        ).join(rounds, rounds.c.id == AnswerAttemptRecord.round_id).where(
            # Neutralized attempts count neither correct nor incorrect.
            AnswerAttemptRecord.neutralized.is_(False),
        ).group_by(
            AnswerAttemptRecord.round_id,
        ).subquery()
        columns = {
            "exposures": exposures.c.exposures, "buzzes": exposures.c.buzzes,
            "attempts": attempts.c.attempts, "correct": attempts.c.correct,
            "timeouts": attempts.c.timeouts,
        }
        rows = (await session.execute(select(
            rounds.c.value,
            func.count().label("presentations"),
            func.count().filter(attempts.c.correct > 0).label("solved"),
            *(func.coalesce(func.sum(column), 0).label(name)
              for name, column in columns.items()),
        ).outerjoin(exposures, exposures.c.round_id == rounds.c.id).outerjoin(
            attempts, attempts.c.round_id == rounds.c.id,
        ).group_by(rounds.c.value).order_by(rounds.c.value))).mappings().all()
        totals = dict.fromkeys(("presentations", "solved", *columns), 0)
        values = []
        for row in rows:
            counts = {key: int(row[key]) for key in totals}
            for key, value in counts.items():
                totals[key] += value
            values.append({"value": row["value"], **_rates(counts)})
        return {"statistics": _rates(totals), "by_value": values}

    async def _flat_profile(self, session: AsyncSession, author_id: UUID, ruleset_key: str) -> dict:
        """Flat aggregates: no values, themes, or SI suspicion reinterpretation.

        Rounds are pinned by the game's ruleset version and the question's
        logical identity; state rows preserve historical participation
        opportunities even after current eligibility ends.
        """
        rounds = select(QuestionRoundRecord.id).join(
            GameRecord, GameRecord.id == QuestionRoundRecord.game_id
        ).join(
            GameRulesetVersionRecord,
            GameRulesetVersionRecord.id == GameRecord.game_ruleset_version_id,
        ).join(
            QuestionRevisionRecord,
            QuestionRevisionRecord.id == QuestionRoundRecord.question_revision_id,
        ).join(
            LogicalQuestionRecord,
            LogicalQuestionRecord.id == QuestionRevisionRecord.question_id,
        ).where(
            LogicalQuestionRecord.has_author(author_id),
            GameRulesetVersionRecord.key == ruleset_key,
            GameRecord.status == "finalized",
            QuestionRoundRecord.status == "completed",
            QuestionRoundRecord.started_at.is_not(None),
            ~select(AppealRecord.id).where(
                AppealRecord.game_id == GameRecord.id,
                AppealRecord.status.not_in(("accepted", "rejected")),
            ).exists(),
        ).subquery()
        exposures = select(
            func.count().label("exposures"),
            func.count().filter(
                PlayerQuestionStateRecord.accepted_buzz_order.is_not(None)
            ).label("buzzes"),
        ).select_from(PlayerQuestionStateRecord).join(
            rounds, rounds.c.id == PlayerQuestionStateRecord.round_id
        ).subquery()
        attempts = select(
            func.count().label("attempts"),
            func.count().filter(AnswerAttemptRecord.final_correct).label("correct"),
            func.count().filter(AnswerAttemptRecord.timed_out).label("timeouts"),
        ).select_from(AnswerAttemptRecord).join(
            rounds, rounds.c.id == AnswerAttemptRecord.round_id
        ).where(
            # Neutralized attempts count neither correct nor incorrect.
            AnswerAttemptRecord.neutralized.is_(False),
        ).subquery()
        presentations = await session.scalar(
            select(func.count()).select_from(rounds)
        )
        solved = await session.scalar(
            select(func.count()).select_from(
                select(rounds.c.id).join(
                    AnswerAttemptRecord, AnswerAttemptRecord.round_id == rounds.c.id
                ).where(
                    AnswerAttemptRecord.neutralized.is_(False),
                    AnswerAttemptRecord.final_correct.is_(True),
                ).distinct().subquery()
            )
        )
        exposure_row = (await session.execute(select(
            exposures.c.exposures, exposures.c.buzzes
        ))).one()
        attempt_row = (await session.execute(select(
            attempts.c.attempts, attempts.c.correct, attempts.c.timeouts
        ))).one()
        counts = {
            "presentations": int(presentations or 0),
            "solved": int(solved or 0),
            "exposures": int(exposure_row[0] or 0),
            "buzzes": int(exposure_row[1] or 0),
            "attempts": int(attempt_row[0] or 0),
            "correct": int(attempt_row[1] or 0),
            "timeouts": int(attempt_row[2] or 0),
        }
        # Flat packets carry no question values, so no per-value groups exist.
        return {"statistics": _rates(counts), "by_value": []}
