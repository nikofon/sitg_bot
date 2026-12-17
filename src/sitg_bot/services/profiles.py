import logging
import re
from collections.abc import Iterable
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sitg_bot.storage.database import Database
from sitg_bot.storage.models import (
    AnswerAttemptRecord,
    GamePacketVersionRecord,
    GameParticipantRecord,
    GameRecord,
    GameResultRecord,
    GameRulesetVersionRecord,
    GameThemeRecord,
    PacketQuestionRecord,
    PacketVersionRecord,
    PlatformAdministratorRecord,
    PlayerQuestionStateRecord,
    PlayerRecord,
    QuestionRoundRecord,
    RatingLedgerRecord,
    RulesetRatingLedgerRecord,
    RulesetRatingRecord,
    TournamentManagerRecord,
    TournamentMembershipRecord,
    TournamentRecord,
)

LOGGER = logging.getLogger(__name__)

SI_RULESET_KEY = "si"
FLAT_RULESET_KEY = "7o3x"
DEFAULT_RULESET_RATING = 1000.0
PROFILE_GAME_LIMIT = 20
RATING_HISTORY_LIMIT = 20
PRIVATE_PLACES = 4
MEMBERSHIP_VISIBLE_STATUSES = frozenset({"invited", "registered", "approved", "active"})
TELEGRAM_USERNAME_PATTERN = re.compile(r"[A-Za-z0-9_]{1,64}")
SETTLEMENT_REASON = "pairwise_elo"
SUPPORTED_PLAYER_ORDERS = (
    "name_asc", "name_desc", "rating_asc", "rating_desc", "games_asc", "games_desc",
)

PLACEMENT_KINDS = (
    "place_1", "place_1_5", "place_2", "place_2_5",
    "place_3", "place_3_5", "place_4", "below_4",
)


def placement_summary(places: Iterable[Decimal]) -> list[dict[str, object]]:
    """Bucket final places from 1 to 4 in half-place steps, and worse."""
    counts: dict[str, int] = dict.fromkeys(PLACEMENT_KINDS, 0)
    for place in places:
        if place <= PRIVATE_PLACES:
            suffix = "_5" if place != place.to_integral_value() else ""
            counts[f"place_{int(place)}{suffix}"] += 1
        else:
            counts["below_4"] += 1
    total = sum(counts.values())
    return [
        {
            "kind": kind,
            "count": count,
            "percent": round(count * 100 / total, 1) if total else 0.0,
        }
        for kind, count in counts.items()
    ]


def canonical_question_values(values: Iterable[int]) -> dict[int, int]:
    """Map a tournament's question point scale onto canonical SI values 10, 20, ..."""
    ordered = sorted(set(values))
    return {value: (index + 1) * 10 for index, value in enumerate(ordered)}


def identity_projection(player: PlayerRecord, *, privileged: bool) -> dict[str, object]:
    """Project public identity; real name and private Telegram data need privilege."""
    identity: dict[str, object] = {
        "id": player.id,
        "nickname": player.public_nickname,
        "viewer_privileged": privileged,
    }
    if privileged:
        identity.update(
            {
                "real_name": player.real_name,
                "telegram_username": player.telegram_username,
                "telegram_public": player.telegram_public,
            }
        )
    elif player.telegram_public:
        identity["telegram_username"] = player.telegram_username
    return identity


class PlayerProfileService:
    """Read-only player profile projections computed from settled game results."""

    def __init__(self, database: Database) -> None:
        self.database = database

    async def list_players(
        self, *, ruleset_key: str | None = None, search: str = "",
        order: str = "name_asc", offset: int = 0, limit: int = 20
    ) -> dict[str, object]:
        if len(search) > 200 or order not in SUPPORTED_PLAYER_ORDERS:
            raise ValueError("Invalid player search")
        if not 0 <= offset <= 1_000_000 or not 1 <= limit <= 100:
            raise ValueError("Invalid player page")
        async with self.database.sessions() as session:
            versions = (await session.execute(select(GameRulesetVersionRecord).order_by(
                GameRulesetVersionRecord.key, GameRulesetVersionRecord.version.desc()
            ))).scalars()
            names: dict[str, str] = {}
            for version in versions:
                names.setdefault(version.key, version.name)
        rulesets = [{"key": key, "name": name} for key, name in names.items()]
        selected = ruleset_key or (
            SI_RULESET_KEY if SI_RULESET_KEY in names else next(iter(names), None)
        )
        if ruleset_key is not None and ruleset_key not in names:
            raise ValueError("Unknown ruleset")
        game_counts = (
            select(GameResultRecord.player_id, func.count().label("games"))
            .join(GameRecord, GameRecord.id == GameResultRecord.game_id)
            .join(GameRulesetVersionRecord,
                  GameRulesetVersionRecord.id == GameRecord.game_ruleset_version_id)
            .where(GameRulesetVersionRecord.key == selected)
            .group_by(GameResultRecord.player_id)
            .having(func.count() > 1)
            .subquery()
        )
        rating = func.coalesce(RulesetRatingRecord.rating, DEFAULT_RULESET_RATING)
        query = select(
            PlayerRecord.id, PlayerRecord.public_nickname, game_counts.c.games,
            rating.label("rating"),
        ).join(game_counts, game_counts.c.player_id == PlayerRecord.id).outerjoin(
            RulesetRatingRecord, and_(
                RulesetRatingRecord.player_id == PlayerRecord.id,
                RulesetRatingRecord.ruleset_key == selected,
            ),
        ).where(
            PlayerRecord.status == "active", PlayerRecord.public_nickname.is_not(None)
        )
        if search.strip():
            query = query.where(
                func.lower(PlayerRecord.public_nickname).contains(
                    search.strip().lower(), autoescape=True
                )
            )
        # The complete filtered result is ordered before pagination; rating and
        # games use the selected ruleset's displayed values, with stable
        # ascending name and ID tie-breakers.
        name = func.lower(PlayerRecord.public_nickname)
        if order == "name_asc":
            ordering = (name, PlayerRecord.id)
        elif order == "name_desc":
            ordering = (name.desc(), PlayerRecord.id.desc())
        else:
            primary = rating if order.startswith("rating_") else game_counts.c.games
            ordering = (
                primary.desc() if order.endswith("_desc") else primary, name, PlayerRecord.id
            )
        async with self.database.sessions() as session:
            total = await session.scalar(select(func.count()).select_from(query.subquery()))
            rows = (
                await session.execute(query.order_by(*ordering).offset(offset).limit(limit))
            ).all()
        return {
            "rulesets": rulesets,
            "ruleset_key": selected,
            "supported_orders": list(SUPPORTED_PLAYER_ORDERS),
            "items": [{
                "id": str(row.id), "label": row.public_nickname,
                "rating": float(row.rating), "games": row.games,
            } for row in rows],
            "total": total,
            "next_offset": offset + len(rows) if offset + len(rows) < (total or 0) else None,
        }

    async def profile(
        self,
        viewer_player_id: UUID | None,
        player_id: UUID,
        *,
        ruleset_key: str | None = None,
        game_limit: int = PROFILE_GAME_LIMIT,
    ) -> dict[str, object]:
        async with self.database.sessions() as session:
            player = await session.get(PlayerRecord, player_id)
            if player is None or (viewer_player_id is None and player.status != "active"):
                raise LookupError("Player not found")
            privileged = viewer_player_id == player_id or await self._is_administrator(
                session, viewer_player_id
            )
            rulesets = await self._played_rulesets(session, player_id)
            available = {item["key"] for item in rulesets}
            selected = ruleset_key if ruleset_key in available else None
            if selected is None and rulesets:
                selected = rulesets[0]["key"]
            payload: dict[str, object] = {
                "player": identity_projection(player, privileged=privileged),
                "rulesets": rulesets,
                "ruleset_key": selected,
                "rating": {"value": DEFAULT_RULESET_RATING, "history": []},
                "stats": {
                    "games": 0,
                    "wins": 0,
                    "win_rate": 0.0,
                    "placements": placement_summary(()),
                },
                "si_question_stats": None,
                "si_statistics": None,
                "flat_statistics": None,
                "games": [],
            }
            if selected is None:
                return payload
            results = await self._ruleset_results(session, player_id, selected)
            places = [result.place for result, _ in results]
            wins = sum(1 for place in places if place == Decimal(1))
            payload["rating"] = await self._rating_projection(session, selected, player_id)
            payload["stats"] = {
                "games": len(results),
                "wins": wins,
                "win_rate": round(wins * 100 / len(results), 1) if results else 0.0,
                "placements": placement_summary(places),
            }
            if selected == SI_RULESET_KEY:
                payload["si_question_stats"] = await self._si_question_stats(
                    session, player_id, selected
                )
                payload["si_statistics"] = await self._si_statistics(
                    session, player_id, selected, [game.id for _, game in results]
                )
            elif selected == FLAT_RULESET_KEY:
                # Flat metrics come from settled result counter facts only; SI
                # per-value/theme groups and suspicion signals never apply.
                payload["flat_statistics"] = self._flat_statistics(results)
            payload["games"] = await self._game_summaries(
                session, viewer_player_id, results[: max(1, game_limit)]
            )
            return payload

    async def game_results(
        self, viewer_player_id: UUID | None, player_id: UUID, game_id: UUID
    ) -> dict[str, object]:
        async with self.database.sessions() as session:
            game = await session.get(GameRecord, game_id)
            if game is None:
                raise LookupError("Game not found")
            if await session.get(GameResultRecord, (game_id, player_id)) is None:
                raise LookupError("Player has no result in this game")
            tournament = await session.get(TournamentRecord, game.tournament_id)
            assert tournament is not None
            ruleset_version = await session.get(
                GameRulesetVersionRecord, game.game_ruleset_version_id
            )
            ruleset_key = ruleset_version.key if ruleset_version else None
            visible = await self._tournament_visible(session, tournament, viewer_player_id)
            participants = (await self._participant_summaries(
                session, (game_id,),
                tournament_rating_game_ids={game_id} if visible else frozenset(),
            ))[game_id]
            return {
                "game_id": game.id,
                "player_id": player_id,
                "tournament_name": tournament.name if visible else None,
                "tournament_visible": visible,
                "stage": None,
                "played_at": game.completed_at,
                "participants": participants,
                "packets": (await self._packet_labels(
                    session, viewer_player_id, (game_id,)
                ))[game_id],
                "ruleset": (
                    {"key": ruleset_version.key, "version": ruleset_version.version}
                    if ruleset_version is not None
                    else None
                ),
                "themes": await self._theme_grids(session, game_id),
                "questions": (
                    await self._flat_question_grid(session, game_id)
                    if ruleset_key == FLAT_RULESET_KEY
                    else None
                ),
            }

    @staticmethod
    def _flat_statistics(
        results: list[tuple[GameResultRecord, GameRecord]],
    ) -> dict[str, object] | None:
        """Counter-pair aggregates over settled flat results; never mixes SI facts."""
        scored = [result for result, _ in results if result.correct_count is not None]
        if not scored:
            return None
        correct = sum(int(result.correct_count or 0) for result in scored)
        incorrect = sum(int(result.incorrect_count or 0) for result in scored)
        answers = correct + incorrect
        won = sum(1 for result in scored if result.outcome == "won")
        lost = sum(1 for result in scored if result.outcome == "lost")
        return {
            "games": len(scored),
            "won": won,
            "lost": lost,
            "correct": correct,
            "incorrect": incorrect,
            "accuracy": round(correct * 100 / answers, 1) if answers else None,
        }

    @staticmethod
    async def _flat_question_grid(
        session: AsyncSession, game_id: UUID
    ) -> list[dict[str, object]]:
        """Ordered per-question answer marks of one flat game.

        Mirrors the SI theme grid's privacy: participant answer marks and real
        packet positions only, never question text, answers or theme names.
        Explicitly neutralized attempts count neither correct nor incorrect.
        """
        round_rows = (
            await session.execute(
                select(
                    QuestionRoundRecord.id,
                    QuestionRoundRecord.sequence,
                    QuestionRoundRecord.source_position,
                ).where(
                    QuestionRoundRecord.game_id == game_id,
                    QuestionRoundRecord.status != "invalidated",
                ).order_by(QuestionRoundRecord.sequence)
            )
        ).all()
        if not round_rows:
            return []
        attempt_rows = (
            await session.execute(
                select(
                    AnswerAttemptRecord.round_id,
                    AnswerAttemptRecord.participant_id,
                    AnswerAttemptRecord.final_correct,
                    AnswerAttemptRecord.neutralized,
                )
                .join(
                    GameParticipantRecord,
                    GameParticipantRecord.id == AnswerAttemptRecord.participant_id,
                )
                .where(GameParticipantRecord.game_id == game_id)
            )
        ).all()
        answers: dict[UUID, dict[UUID, str]] = {}
        for round_id, participant_id, final_correct, neutralized in attempt_rows:
            mark = "neutralized" if neutralized else (
                "correct" if final_correct else "incorrect"
            )
            answers.setdefault(round_id, {})[participant_id] = mark
        return [
            {
                "index": sequence,
                "position": source_position if source_position is not None else sequence,
                "answers": answers.get(round_id, {}),
            }
            for round_id, sequence, source_position in round_rows
        ]

    async def resolve_reference(self, reference: str) -> dict[str, object]:
        """Resolve a profile reference: a player UUID or an @-prefixed Telegram username."""
        text = reference.strip()
        if not text:
            raise ValueError("A player reference is required")
        async with self.database.sessions() as session:
            player: PlayerRecord | None = None
            if text.startswith("@"):
                username = text[1:].strip()
                if TELEGRAM_USERNAME_PATTERN.fullmatch(username) is None:
                    raise ValueError("Telegram username is invalid")
                player = await session.scalar(
                    select(PlayerRecord).where(
                        func.lower(PlayerRecord.telegram_username) == username.lower()
                    )
                )
            else:
                try:
                    player_id = UUID(text)
                except ValueError as error:
                    raise ValueError(
                        "Reference must be a player ID or an @-prefixed username"
                    ) from error
                player = await session.get(PlayerRecord, player_id)
            if player is None:
                raise LookupError("Player not found")
            return {"player_id": player.id, "nickname": player.public_nickname}

    async def _played_rulesets(
        self, session: AsyncSession, player_id: UUID
    ) -> list[dict[str, str]]:
        rows = (
            await session.execute(
                select(
                    GameRulesetVersionRecord.key,
                    GameRulesetVersionRecord.name,
                    GameRulesetVersionRecord.version,
                )
                .join(
                    GameRecord, GameRecord.game_ruleset_version_id == GameRulesetVersionRecord.id
                )
                .join(GameResultRecord, GameResultRecord.game_id == GameRecord.id)
                .where(GameResultRecord.player_id == player_id)
                .distinct()
            )
        ).all()
        latest: dict[str, tuple[int, str]] = {}
        for key, name, version in rows:
            known = latest.get(key)
            if known is None or version > known[0]:
                latest[key] = (version, name)
        return [
            {"key": key, "name": name}
            for key, (_, name) in sorted(latest.items(), key=lambda item: item[1][1].casefold())
        ]

    async def _ruleset_results(
        self, session: AsyncSession, player_id: UUID, ruleset_key: str
    ) -> list[tuple[GameResultRecord, GameRecord]]:
        return list(
            (
                await session.execute(
                    select(GameResultRecord, GameRecord)
                    .join(GameRecord, GameRecord.id == GameResultRecord.game_id)
                    .join(
                        GameRulesetVersionRecord,
                        GameRulesetVersionRecord.id == GameRecord.game_ruleset_version_id,
                    )
                    .where(
                        GameResultRecord.player_id == player_id,
                        GameRulesetVersionRecord.key == ruleset_key,
                    )
                    .order_by(
                        GameRecord.completed_at.desc().nullslast(),
                        GameRecord.id.desc(),
                    )
                )
            ).all()
        )

    async def _rating_projection(
        self, session: AsyncSession, ruleset_key: str, player_id: UUID
    ) -> dict[str, object]:
        rating = await session.get(RulesetRatingRecord, (ruleset_key, player_id))
        value = float(rating.rating) if rating is not None else DEFAULT_RULESET_RATING
        ledger = (
            await session.execute(
                select(
                    RulesetRatingLedgerRecord.played_at,
                    RulesetRatingLedgerRecord.rating_after,
                )
                .where(
                    RulesetRatingLedgerRecord.ruleset_key == ruleset_key,
                    RulesetRatingLedgerRecord.player_id == player_id,
                )
                .order_by(
                    RulesetRatingLedgerRecord.played_at.desc(),
                    RulesetRatingLedgerRecord.id.desc(),
                )
                .limit(RATING_HISTORY_LIMIT)
            )
        ).all()
        history = [
            {"played_at": played_at, "rating": float(rating_after)}
            for played_at, rating_after in reversed(ledger)
        ]
        return {"value": value, "history": history}

    async def _si_question_stats(
        self, session: AsyncSession, player_id: UUID, ruleset_key: str
    ) -> list[dict[str, object]]:
        mappings = await self._si_game_scales(session, player_id, ruleset_key)
        rows = await self._si_attempt_rows(session, player_id, ruleset_key)
        counts: dict[int, dict[str, object]] = {}
        for game_id, value, correct in rows:
            canonical = mappings.get(game_id, {}).get(value)
            if canonical is None:
                LOGGER.warning(
                    "Question value %s is outside the game scale game=%s", value, game_id
                )
                continue
            bucket = counts.setdefault(
                canonical, {"value": canonical, "correct": 0, "incorrect": 0}
            )
            key = "correct" if correct else "incorrect"
            bucket[key] = int(bucket[key]) + 1
        return [counts[value] for value in sorted(counts)]

    async def _si_statistics(
        self, session: AsyncSession, player_id: UUID, ruleset_key: str,
        game_ids: list[UUID],
    ) -> dict[str, object] | None:
        """Aggregate normalized SI scoring and accepted buzz delays per canonical value.

        The aggregates cover exactly the settled games behind ``stats.games``. Each
        question contribution is scaled by its actual ruleset value onto the canonical
        10-50 scale, summed per game, and averaged over games; games without recorded
        attempts contribute zero instead of being dropped. Buzz delays measure the time
        from question opening to the accepted buzz; missing or invalid timings are
        excluded and the sample count reflects only usable observations.
        """
        if not game_ids:
            return None
        mappings = await self._si_game_scales(session, player_id, ruleset_key)
        game_sums = dict.fromkeys(game_ids, Decimal(0))
        for game_id, value, correct in await self._si_attempt_rows(
            session, player_id, ruleset_key
        ):
            canonical = mappings.get(game_id, {}).get(value)
            if canonical is None:
                LOGGER.warning(
                    "Question value %s is outside the game scale game=%s", value, game_id
                )
                continue
            game_sums[game_id] += Decimal(canonical if correct else -canonical)
        average = float(round(sum(game_sums.values()) / len(game_sums), 2))
        return {
            "average_normalized_score": average,
            "buzz_times": await self._si_buzz_times(
                session, player_id, ruleset_key, mappings
            ),
        }

    async def _si_buzz_times(
        self, session: AsyncSession, player_id: UUID, ruleset_key: str,
        mappings: dict[UUID, dict[int, int]],
    ) -> list[dict[str, object]]:
        buzz_rows = (
            await session.execute(
                select(
                    GameRecord.id,
                    PacketQuestionRecord.value,
                    QuestionRoundRecord.started_at,
                    PlayerQuestionStateRecord.buzzed_at,
                )
                .join(
                    GameResultRecord,
                    and_(
                        GameResultRecord.game_id == GameRecord.id,
                        GameResultRecord.player_id == player_id,
                    ),
                )
                .join(
                    GameRulesetVersionRecord,
                    GameRulesetVersionRecord.id == GameRecord.game_ruleset_version_id,
                )
                .join(
                    GameParticipantRecord,
                    and_(
                        GameParticipantRecord.game_id == GameRecord.id,
                        GameParticipantRecord.player_id == player_id,
                    ),
                )
                .join(QuestionRoundRecord, QuestionRoundRecord.game_id == GameRecord.id)
                .join(
                    PlayerQuestionStateRecord,
                    and_(
                        PlayerQuestionStateRecord.round_id == QuestionRoundRecord.id,
                        PlayerQuestionStateRecord.participant_id
                        == GameParticipantRecord.id,
                    ),
                )
                .join(
                    PacketQuestionRecord,
                    PacketQuestionRecord.question_revision_id
                    == QuestionRoundRecord.question_revision_id,
                )
                .join(
                    GameThemeRecord,
                    and_(
                        GameThemeRecord.game_id == GameRecord.id,
                        GameThemeRecord.theme_revision_id
                        == PacketQuestionRecord.theme_revision_id,
                        GameThemeRecord.source_packet_version_id
                        == PacketQuestionRecord.packet_version_id,
                    ),
                )
                .where(
                    GameRulesetVersionRecord.key == ruleset_key,
                    QuestionRoundRecord.status != "invalidated",
                    PlayerQuestionStateRecord.accepted_buzz_order.is_not(None),
                )
            )
        ).all()
        delays: dict[int, list[float]] = {}
        accepted: set[int] = set()
        for game_id, value, started_at, buzzed_at in buzz_rows:
            canonical = mappings.get(game_id, {}).get(value)
            if canonical is None:
                LOGGER.warning(
                    "Question value %s is outside the game scale game=%s", value, game_id
                )
                continue
            accepted.add(canonical)
            if started_at is None or buzzed_at is None:
                continue
            delay = (buzzed_at - started_at).total_seconds()
            if delay >= 0:
                delays.setdefault(canonical, []).append(delay)
        return [
            {
                "value": canonical,
                "average_seconds": (
                    round(sum(samples) / len(samples), 2) if samples else None
                ),
                "samples": len(samples),
            }
            for canonical in sorted(accepted)
            for samples in (delays.get(canonical, []),)
        ]

    async def _si_game_scales(
        self, session: AsyncSession, player_id: UUID, ruleset_key: str
    ) -> dict[UUID, dict[int, int]]:
        # The scale of a game is every value it could ask, not only the values this
        # player attempted; otherwise unattempted values would shift the mapping.
        scale_rows = (
            await session.execute(
                select(GameRecord.id, PacketQuestionRecord.value)
                .join(
                    GameResultRecord,
                    and_(
                        GameResultRecord.game_id == GameRecord.id,
                        GameResultRecord.player_id == player_id,
                    ),
                )
                .join(
                    GameRulesetVersionRecord,
                    GameRulesetVersionRecord.id == GameRecord.game_ruleset_version_id,
                )
                .join(QuestionRoundRecord, QuestionRoundRecord.game_id == GameRecord.id)
                .join(
                    PacketQuestionRecord,
                    PacketQuestionRecord.question_revision_id
                    == QuestionRoundRecord.question_revision_id,
                )
                .join(
                    GameThemeRecord,
                    and_(
                        GameThemeRecord.game_id == GameRecord.id,
                        GameThemeRecord.theme_revision_id
                        == PacketQuestionRecord.theme_revision_id,
                        GameThemeRecord.source_packet_version_id
                        == PacketQuestionRecord.packet_version_id,
                    ),
                )
                .where(GameRulesetVersionRecord.key == ruleset_key)
            )
        ).all()
        scales: dict[UUID, set[int]] = {}
        for game_id, value in scale_rows:
            scales.setdefault(game_id, set()).add(value)
        return {
            game_id: canonical_question_values(values) for game_id, values in scales.items()
        }

    async def _si_attempt_rows(
        self, session: AsyncSession, player_id: UUID, ruleset_key: str
    ) -> list[tuple[UUID, int, bool]]:
        return list(
            (
                await session.execute(
                    select(
                        GameRecord.id,
                        PacketQuestionRecord.value,
                        AnswerAttemptRecord.final_correct,
                    )
                    .join(
                        GameResultRecord,
                        and_(
                            GameResultRecord.game_id == GameRecord.id,
                            GameResultRecord.player_id == player_id,
                        ),
                    )
                    .join(
                        GameRulesetVersionRecord,
                        GameRulesetVersionRecord.id == GameRecord.game_ruleset_version_id,
                    )
                    .join(
                        GameParticipantRecord,
                        and_(
                            GameParticipantRecord.game_id == GameRecord.id,
                            GameParticipantRecord.player_id == player_id,
                        ),
                    )
                    .join(QuestionRoundRecord, QuestionRoundRecord.game_id == GameRecord.id)
                    .join(
                        PacketQuestionRecord,
                        PacketQuestionRecord.question_revision_id
                        == QuestionRoundRecord.question_revision_id,
                    )
                    .join(
                        GameThemeRecord,
                        and_(
                            GameThemeRecord.game_id == GameRecord.id,
                            GameThemeRecord.theme_revision_id
                            == PacketQuestionRecord.theme_revision_id,
                            GameThemeRecord.source_packet_version_id
                            == PacketQuestionRecord.packet_version_id,
                        ),
                    )
                    .join(
                        AnswerAttemptRecord,
                        and_(
                            AnswerAttemptRecord.round_id == QuestionRoundRecord.id,
                            AnswerAttemptRecord.participant_id == GameParticipantRecord.id,
                        ),
                    )
                    .where(
                        GameRulesetVersionRecord.key == ruleset_key,
                        QuestionRoundRecord.status != "invalidated",
                    )
                )
            ).all()
        )

    async def _game_summaries(
        self,
        session: AsyncSession,
        viewer_player_id: UUID | None,
        results: list[tuple[GameResultRecord, GameRecord]],
    ) -> list[dict[str, object]]:
        games = [game for _, game in results]
        if not games:
            return []
        tournaments = {
            tournament.id: tournament
            for tournament in (
                await session.execute(
                    select(TournamentRecord).where(
                        TournamentRecord.id.in_({game.tournament_id for game in games})
                    )
                )
            ).scalars()
        }
        viewer_admin = await self._is_administrator(session, viewer_player_id)
        accessible = await self._accessible_tournaments(
            session, {game.tournament_id for game in games}, viewer_player_id
        )
        visible_by_game: dict[UUID, bool] = {}
        for game in games:
            tournament = tournaments.get(game.tournament_id)
            if tournament is None:
                LOGGER.warning("Game references a missing tournament game=%s", game.id)
                continue
            visible_by_game[game.id] = (
                tournament.visibility == "public"
                or viewer_admin
                or tournament.id in accessible
            )
        participants = await self._participant_summaries(
            session, tuple(game.id for game in games),
            tournament_rating_game_ids={
                game_id for game_id, visible in visible_by_game.items() if visible
            },
        )
        packets = await self._packet_labels(
            session, viewer_player_id, tuple(game.id for game in games)
        )
        summaries = []
        for game in games:
            tournament = tournaments.get(game.tournament_id)
            if tournament is None:
                continue
            visible = visible_by_game[game.id]
            summaries.append(
                {
                    "game_id": game.id,
                    "tournament_id": tournament.id,
                    "tournament_name": tournament.name if visible else None,
                    "tournament_visible": visible,
                    "stage": None,
                    "played_at": game.completed_at,
                    "participants": participants[game.id],
                    "packets": packets[game.id],
                }
            )
        return summaries

    async def _participant_summaries(
        self,
        session: AsyncSession,
        game_ids: tuple[UUID, ...],
        *,
        tournament_rating_game_ids: frozenset[UUID] | set[UUID] = frozenset(),
    ) -> dict[UUID, list[dict[str, object]]]:
        # Rating snapshots come from the settlement ledger rows written when the
        # game was finalized; current ratings are never substituted. The ruleset
        # ledger carries the global rating and the tournament ledger the scoped
        # one, so the join keys are already that game's ruleset and tournament.
        flat_game_ids = set(
            (
                await session.execute(
                    select(GameRecord.id)
                    .join(
                        GameRulesetVersionRecord,
                        GameRulesetVersionRecord.id == GameRecord.game_ruleset_version_id,
                    )
                    .where(
                        GameRecord.id.in_(set(game_ids)),
                        GameRulesetVersionRecord.key == FLAT_RULESET_KEY,
                    )
                )
            ).scalars()
        )
        rows = (
            await session.execute(
                select(
                    GameParticipantRecord,
                    PlayerRecord,
                    RulesetRatingLedgerRecord.rating_after,
                    RatingLedgerRecord.rating_after,
                )
                .join(PlayerRecord, PlayerRecord.id == GameParticipantRecord.player_id)
                .outerjoin(
                    RulesetRatingLedgerRecord,
                    and_(
                        RulesetRatingLedgerRecord.game_id == GameParticipantRecord.game_id,
                        RulesetRatingLedgerRecord.player_id
                        == GameParticipantRecord.player_id,
                        RulesetRatingLedgerRecord.reason == SETTLEMENT_REASON,
                    ),
                )
                .outerjoin(
                    RatingLedgerRecord,
                    and_(
                        RatingLedgerRecord.game_id == GameParticipantRecord.game_id,
                        RatingLedgerRecord.player_id == GameParticipantRecord.player_id,
                        RatingLedgerRecord.reason == SETTLEMENT_REASON,
                    ),
                )
                .where(GameParticipantRecord.game_id.in_(set(game_ids)))
            )
        ).all()
        grouped: dict[UUID, list[dict[str, object]]] = {game_id: [] for game_id in game_ids}
        for participant, player, ruleset_after, tournament_after in rows:
            summary: dict[str, object] = {
                "participant_id": participant.id,
                "player_id": player.id,
                "nickname": player.public_nickname,
                "score": participant.score,
                "place": participant.final_place,
                "global_rating_after": (
                    float(ruleset_after) if ruleset_after is not None else None
                ),
            }
            if participant.game_id in flat_game_ids:
                # Flat performance is the counter pair and early outcome; the
                # retained scalar score column is not a flat performance fact.
                summary.update(
                    {
                        "correct_count": participant.correct_count,
                        "incorrect_count": participant.incorrect_count,
                        "outcome": participant.outcome,
                        "winning_order": participant.winning_order,
                    }
                )
            if participant.game_id in tournament_rating_game_ids:
                summary["tournament_rating_after"] = (
                    float(tournament_after) if tournament_after is not None else None
                )
            grouped.setdefault(participant.game_id, []).append(summary)
        for summaries in grouped.values():
            summaries.sort(
                key=lambda item: (item["place"] or Decimal(99), item["participant_id"])
            )
        return grouped

    async def _packet_labels(
        self, session: AsyncSession, viewer_player_id: UUID | None,
        game_ids: tuple[UUID, ...],
    ) -> dict[UUID, list[dict[str, object]] | None]:
        """List the packets each game used, with viewer-authorized names only.

        A name is visible to administrators, managers of the game's tournament,
        players who participated in the game, and anyone the packet version has
        been released to in the library. Withheld names stay as ``null`` entries;
        ``None`` marks games whose packet list is not available. Labels never
        grant access to packet content.
        """
        if not game_ids:
            return {}
        selection_rows = (
            await session.execute(
                select(
                    GamePacketVersionRecord.game_id,
                    GamePacketVersionRecord.selection_order,
                    PacketVersionRecord,
                )
                .join(
                    PacketVersionRecord,
                    PacketVersionRecord.id == GamePacketVersionRecord.packet_version_id,
                )
                .where(GamePacketVersionRecord.game_id.in_(set(game_ids)))
                .order_by(
                    GamePacketVersionRecord.game_id, GamePacketVersionRecord.selection_order
                )
            )
        ).all()
        theme_rows = (
            await session.execute(
                select(
                    GameThemeRecord.game_id,
                    GameThemeRecord.position,
                    PacketVersionRecord,
                )
                .join(
                    PacketVersionRecord,
                    PacketVersionRecord.id == GameThemeRecord.source_packet_version_id,
                )
                .where(GameThemeRecord.game_id.in_(set(game_ids)))
                .order_by(GameThemeRecord.game_id, GameThemeRecord.position)
            )
        ).all()
        # Game packet selections are authoritative; themes are the fallback for
        # rows written without the selection ledger.
        ordered: dict[UUID, list[tuple[int, PacketVersionRecord]]] = {}
        seen: set[tuple[UUID, UUID]] = set()
        for source in (selection_rows, theme_rows):
            for game_id, order_key, version in source:
                if (game_id, version.id) in seen:
                    continue
                seen.add((game_id, version.id))
                ordered.setdefault(game_id, []).append((order_key, version))
        for versions in ordered.values():
            versions.sort(key=lambda item: item[0])
        tournaments = {
            game_id: tournament_id
            for game_id, tournament_id in (
                await session.execute(
                    select(GameRecord.id, GameRecord.tournament_id).where(
                        GameRecord.id.in_(set(game_ids))
                    )
                )
            ).all()
        }
        viewer_admin = await self._is_administrator(session, viewer_player_id)
        participated: set[UUID] = set()
        managed: set[UUID] = set()
        if viewer_player_id is not None:
            participated = set(
                (
                    await session.execute(
                        select(GameParticipantRecord.game_id).where(
                            GameParticipantRecord.game_id.in_(set(game_ids)),
                            GameParticipantRecord.player_id == viewer_player_id,
                        )
                    )
                ).scalars()
            )
            managed = set(
                (
                    await session.execute(
                        select(TournamentManagerRecord.tournament_id).where(
                            TournamentManagerRecord.tournament_id.in_(
                                set(tournaments.values())
                            ),
                            TournamentManagerRecord.player_id == viewer_player_id,
                            TournamentManagerRecord.revoked_at.is_(None),
                        )
                    )
                ).scalars()
            )
        labels: dict[UUID, list[dict[str, object]] | None] = {}
        for game_id in game_ids:
            versions = ordered.get(game_id)
            if not versions:
                labels[game_id] = None
                continue
            entries = []
            for _, version in versions:
                authorized = (
                    viewer_admin
                    or game_id in participated
                    or tournaments.get(game_id) in managed
                    or (
                        version.state == "published"
                        and version.deleted_at is None
                        and version.library_released_at is not None
                    )
                )
                entries.append({"name": version.name if authorized else None})
            labels[game_id] = entries
        return labels

    async def _theme_grids(
        self, session: AsyncSession, game_id: UUID
    ) -> list[dict[str, object]]:
        theme_positions = {
            theme_revision_id: position
            for theme_revision_id, position in (
                await session.execute(
                    select(
                        GameThemeRecord.theme_revision_id, GameThemeRecord.position
                    ).where(GameThemeRecord.game_id == game_id)
                )
            ).all()
        }
        question_rows = (
            await session.execute(
                select(
                    QuestionRoundRecord.id,
                    PacketQuestionRecord.theme_revision_id,
                    PacketQuestionRecord.value,
                )
                .join(
                    PacketQuestionRecord,
                    PacketQuestionRecord.question_revision_id
                    == QuestionRoundRecord.question_revision_id,
                )
                .join(
                    GameThemeRecord,
                    and_(
                        GameThemeRecord.game_id == QuestionRoundRecord.game_id,
                        GameThemeRecord.theme_revision_id
                        == PacketQuestionRecord.theme_revision_id,
                        GameThemeRecord.source_packet_version_id
                        == PacketQuestionRecord.packet_version_id,
                    ),
                )
                .where(
                    QuestionRoundRecord.game_id == game_id,
                    QuestionRoundRecord.status != "invalidated",
                )
            )
        ).all()
        attempt_rows = (
            await session.execute(
                select(
                    AnswerAttemptRecord.round_id,
                    AnswerAttemptRecord.participant_id,
                    AnswerAttemptRecord.final_correct,
                )
                .join(
                    GameParticipantRecord,
                    GameParticipantRecord.id == AnswerAttemptRecord.participant_id,
                )
                .where(GameParticipantRecord.game_id == game_id)
            )
        ).all()
        answers: dict[UUID, dict[UUID, str]] = {}
        for round_id, participant_id, final_correct in attempt_rows:
            answers.setdefault(round_id, {})[participant_id] = (
                "correct" if final_correct else "incorrect"
            )
        grouped: dict[int, list[tuple[int, UUID]]] = {}
        for round_id, theme_revision_id, value in question_rows:
            position = theme_positions.get(theme_revision_id)
            if position is None:
                continue
            grouped.setdefault(position, []).append((value, round_id))
        themes = []
        for position in sorted(grouped):
            questions = [
                {"value": value, "answers": answers.get(round_id, {})}
                for value, round_id in sorted(grouped[position])
            ]
            themes.append({"index": position, "questions": questions})
        return themes

    async def _tournament_visible(
        self, session: AsyncSession, tournament: TournamentRecord, viewer_player_id: UUID | None
    ) -> bool:
        if tournament.visibility == "public":
            return True
        if await self._is_administrator(session, viewer_player_id):
            return True
        return tournament.id in await self._accessible_tournaments(
            session, {tournament.id}, viewer_player_id
        )

    @staticmethod
    async def _accessible_tournaments(
        session: AsyncSession, tournament_ids: set[UUID], viewer_player_id: UUID | None
    ) -> set[UUID]:
        if not tournament_ids or viewer_player_id is None:
            return set()
        memberships = set(
            (
                await session.execute(
                    select(TournamentMembershipRecord.tournament_id).where(
                        TournamentMembershipRecord.tournament_id.in_(tournament_ids),
                        TournamentMembershipRecord.player_id == viewer_player_id,
                        TournamentMembershipRecord.status.in_(MEMBERSHIP_VISIBLE_STATUSES),
                    )
                )
            ).scalars()
        )
        managers = set(
            (
                await session.execute(
                    select(TournamentManagerRecord.tournament_id).where(
                        TournamentManagerRecord.tournament_id.in_(tournament_ids),
                        TournamentManagerRecord.player_id == viewer_player_id,
                        TournamentManagerRecord.revoked_at.is_(None),
                    )
                )
            ).scalars()
        )
        return memberships | managers

    @staticmethod
    async def _is_administrator(session: AsyncSession, player_id: UUID | None) -> bool:
        if player_id is None:
            return False
        administrator = await session.get(PlatformAdministratorRecord, player_id)
        return administrator is not None and administrator.revoked_at is None
