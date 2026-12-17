"""Administrator-only catalogue and audited tournament/author actions."""

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, text, update

from sitg_bot.services.author_exposure import burn_author_content, lock_author_exposure
from sitg_bot.services.author_links import AuthorLinkService
from sitg_bot.services.concurrency import StaleWriteError
from sitg_bot.services.moderation import _require_administrator, _resolve_player
from sitg_bot.services.packet_catalogue import background_packet_batch
from sitg_bot.services.tournaments import TournamentService
from sitg_bot.storage.authorship import packet_author_rows
from sitg_bot.storage.content import question_placements
from sitg_bot.storage.database import Database
from sitg_bot.storage.models import (
    AuthorRecord,
    GameParticipantRecord,
    GameRecord,
    GameRulesetVersionRecord,
    LogicalPacketRecord,
    LogicalQuestionRecord,
    PacketDraftRecord,
    PacketVersionRecord,
    PacketVersionTesterRecord,
    PlatformAdministratorRecord,
    PlayerAuthorLinkRecord,
    PlayerAuthorLinkRequestRecord,
    PlayerBanRecord,
    PlayerRecord,
    PlayerReportRecord,
    PlayerTesterLinkRecord,
    PlayerTesterLinkRequestRecord,
    QuestionRevisionRecord,
    RulesetRatingLedgerRecord,
    RulesetRatingRecord,
    TesterRecord,
    ThemeRecord,
    ThemeRevisionRecord,
    TournamentAuthorRecord,
    TournamentManagerRecord,
    TournamentMembershipRecord,
    TournamentPacketAssignmentRecord,
    TournamentPolicyVersionRecord,
    TournamentPricingPlanPriceRecord,
    TournamentPricingPlanRecord,
    TournamentRecord,
    TournamentRegistrationRequirementRecord,
    TournamentTypeVersionRecord,
)


def fields(record) -> dict:
    """Full metadata is confined to the administrator projection."""
    return {column.key: getattr(record, column.key) for column in record.__table__.columns}


def author_version(author: AuthorRecord) -> str:
    values = [str(author.id), author.display_name, author.first_name, author.second_name,
              author.surname, author.telegram_link, author.telegram_username]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def tester_version(tester: TesterRecord) -> str:
    values = [str(tester.id), tester.display_name, tester.first_name, tester.second_name,
              tester.surname, tester.telegram_link, tester.telegram_username]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def split_author_names(name: str) -> list[str]:
    names = [" ".join(part.split()) for part in name.split(",") if part.strip()]
    return names if len(names) > 1 else []


GAME_SECTION_STATUSES = {
    "ongoing_games": ("lobby", "active"),
    "active_lobbies": ("lobby",),
    "past_games": (
        "completed", "finalized", "failed_to_start", "cancelled", "abandoned", "invalidated",
    ),
}


class AdminManagementService:
    def __init__(self, database: Database) -> None:
        self.database = database

    async def catalogue(
        self, administrator_id: UUID, section: str, *, include_items: bool = True,
    ) -> dict:
        if section not in {
            "tournaments", "authors", "testers", "players", "packets", "link_requests",
            "ongoing_games", "active_lobbies", "past_games",
        }:
            raise ValueError("Unknown management section")
        async with self.database.sessions() as session:
            await _require_administrator(session, administrator_id)
            items = []
            if section == "testers":
                for tester in await session.scalars(select(TesterRecord).order_by(TesterRecord.id)):
                    packets = list(await session.scalars(
                        select(PacketVersionRecord).join(PacketVersionTesterRecord).where(
                            PacketVersionTesterRecord.tester_id == tester.id,
                        ).order_by(PacketVersionRecord.packet_id,
                                   PacketVersionRecord.version_number)
                    ))
                    players = await session.scalars(select(PlayerRecord).join(
                        PlayerTesterLinkRecord, PlayerTesterLinkRecord.player_id == PlayerRecord.id,
                    ).where(PlayerTesterLinkRecord.tester_id == tester.id))
                    items.append({
                        **fields(tester), "version": tester_version(tester),
                        "packet_count": len({p.packet_id for p in packets}),
                        "packets": [{"id": p.id, "packet_id": p.packet_id, "name": p.name,
                                     "version_number": p.version_number} for p in packets],
                        "players": [{"id": p.id, "public_nickname": p.public_nickname,
                                     "telegram_username": p.telegram_username} for p in players],
                    })
                return {"kind": "admin_management", "state": "ready", "section": section,
                        "items": items}
            if section == "packets":
                if include_items:
                    versions = tuple(await session.scalars(
                        select(PacketVersionRecord).order_by(PacketVersionRecord.id)
                    ))
                    items = await self._packet_cards(session, versions)
                return {
                    "kind": "admin_management", "state": "ready", "section": section,
                    "items": items, **({"packets_deferred": True} if not include_items else {}),
                }
            if section == "link_requests":
                requests = await session.scalars(
                    select(PlayerAuthorLinkRequestRecord).order_by(
                        PlayerAuthorLinkRequestRecord.created_at.desc(),
                        PlayerAuthorLinkRequestRecord.id.desc(),
                    )
                )
                for record in requests:
                    player = await session.get(PlayerRecord, record.player_id)
                    author = await session.get(AuthorRecord, record.author_id)
                    if player is None or author is None:
                        continue
                    items.append({
                        "id": record.id,
                        "name": author.display_name,
                        "status": record.status,
                        "request_note": record.request_note,
                        "decision_note": record.decision_note,
                        "created_at": record.created_at,
                        "decided_at": record.decided_at,
                        "cancelled_at": record.cancelled_at,
                        "player": await self._player(session, player),
                        "author": {
                            **fields(author),
                            "questions": await session.scalar(
                                select(func.count(func.distinct(QuestionRevisionRecord.question_id))).where(
                                    QuestionRevisionRecord.has_author(author.id)
                                )
                            ),
                            "themes": await session.scalar(
                                select(func.count(func.distinct(ThemeRevisionRecord.theme_id))).where(
                                    ThemeRevisionRecord.has_author(author.id)
                                )
                            ),
                        },
                    })
                return {
                    "kind": "admin_management",
                    "state": "ready",
                    "section": section,
                    "items": items,
                }
            if section in GAME_SECTION_STATUSES:
                if section == "past_games" and not include_items:
                    return {
                        "kind": "admin_management", "state": "ready", "section": section,
                        "items": [], "games_deferred": True,
                    }
                for game in await session.scalars(
                    select(GameRecord)
                    .where(GameRecord.status.in_(GAME_SECTION_STATUSES[section]))
                    .order_by(GameRecord.created_at.desc(), GameRecord.id.desc())
                ):
                    card = await self._game_card(session, game)
                    if card is not None:
                        items.append(card)
                return {
                    "kind": "admin_management",
                    "state": "ready",
                    "section": section,
                    "items": items,
                }
            model = {
                "tournaments": TournamentRecord,
                "authors": AuthorRecord,
                "players": PlayerRecord,
            }[section]
            records = tuple(await session.scalars(select(model).order_by(model.id)))
            tournament_packets = {}
            author_packets = {}
            if records and section == "tournaments":
                latest = select(
                    PacketVersionRecord.packet_id, PacketVersionRecord.name,
                    func.row_number().over(
                        partition_by=PacketVersionRecord.packet_id,
                        order_by=PacketVersionRecord.version_number.desc(),
                    ).label("position"),
                ).subquery()
                for assignment, name in await session.execute(
                    select(TournamentPacketAssignmentRecord, latest.c.name)
                    .outerjoin(latest, and_(
                        latest.c.packet_id == TournamentPacketAssignmentRecord.packet_id,
                        latest.c.position == 1,
                    ))
                    .where(TournamentPacketAssignmentRecord.tournament_id.in_(
                        [record.id for record in records]
                    ))
                ):
                    tournament_packets.setdefault(assignment.tournament_id, []).append({
                        **fields(assignment), "name": name or "",
                    })
            if records and section == "authors":
                attribution = packet_author_rows(select(PacketVersionRecord.id)).subquery()
                for author_id, version in await session.execute(
                    select(attribution.c.author_id, PacketVersionRecord)
                    .join(PacketVersionRecord,
                          PacketVersionRecord.id == attribution.c.packet_version_id)
                    .where(attribution.c.author_id.in_([record.id for record in records]))
                    .order_by(PacketVersionRecord.id)
                ):
                    author_packets.setdefault(author_id, []).append(version)
            for record in records:
                card = fields(record)
                if section == "players":
                    card = await self._player(session, record)
                elif section == "tournaments":
                    card["managers"] = [
                        fields(p)
                        for p in await session.scalars(
                            select(PlayerRecord)
                            .join(
                                TournamentManagerRecord,
                                TournamentManagerRecord.player_id == PlayerRecord.id,
                            )
                            .where(
                                TournamentManagerRecord.tournament_id == record.id,
                                TournamentManagerRecord.revoked_at.is_(None),
                            )
                        )
                    ]
                    card["participants"] = await session.scalar(
                        select(func.count())
                        .select_from(TournamentMembershipRecord)
                        .where(
                            TournamentMembershipRecord.tournament_id == record.id,
                            TournamentMembershipRecord.status == "active",
                        )
                    )
                    card["packets"] = tournament_packets.get(record.id, [])
                    policy = await session.scalar(
                        select(TournamentPolicyVersionRecord)
                        .where(TournamentPolicyVersionRecord.tournament_id == record.id)
                        .order_by(TournamentPolicyVersionRecord.version.desc())
                        .limit(1)
                    )
                    card["settings"] = fields(policy) if policy else {}
                    card["authors"] = [
                        fields(a)
                        for a in await session.scalars(
                            select(AuthorRecord)
                            .join(
                                TournamentAuthorRecord,
                                TournamentAuthorRecord.author_id == AuthorRecord.id,
                            )
                            .where(TournamentAuthorRecord.tournament_id == record.id)
                        )
                    ]
                    card["requirements"] = [
                        fields(r)
                        for r in await session.scalars(
                            select(TournamentRegistrationRequirementRecord).where(
                                TournamentRegistrationRequirementRecord.tournament_id == record.id
                            )
                        )
                    ]
                    card["pricing_plans"] = []
                    for plan in await session.scalars(
                        select(TournamentPricingPlanRecord).where(
                            TournamentPricingPlanRecord.tournament_id == record.id
                        )
                    ):
                        card["pricing_plans"].append(
                            {
                                **fields(plan),
                                "prices": [
                                    fields(price)
                                    for price in await session.scalars(
                                        select(TournamentPricingPlanPriceRecord).where(
                                            TournamentPricingPlanPriceRecord.pricing_plan_id
                                            == plan.id
                                        )
                                    )
                                ],
                            }
                        )
                    card["type"] = (
                        await session.get(TournamentTypeVersionRecord, record.type_version_id)
                    ).key
                    card["ruleset"] = (
                        await session.get(GameRulesetVersionRecord, record.game_ruleset_version_id)
                    ).key
                else:
                    card["version"] = author_version(record)
                    card["split_names"] = split_author_names(record.display_name)
                    packets = author_packets.get(record.id, [])
                    card["packets"] = [fields(p) for p in packets]
                    card["packet_count"] = len({p.packet_id for p in packets})
                    card["questions"] = await session.scalar(
                        select(func.count(func.distinct(QuestionRevisionRecord.question_id))).where(
                            QuestionRevisionRecord.has_author(record.id)
                        )
                    )
                    card["themes"] = await session.scalar(
                        select(func.count(func.distinct(ThemeRevisionRecord.theme_id))).where(
                            ThemeRevisionRecord.has_author(record.id)
                        )
                    )
                    associated = select(TournamentPacketAssignmentRecord.tournament_id).where(
                        TournamentPacketAssignmentRecord.packet_id.in_(
                            {p.packet_id for p in packets}
                        )
                    )
                    direct = select(TournamentAuthorRecord.tournament_id).where(
                        TournamentAuthorRecord.author_id == record.id
                    )
                    card["tournaments"] = [
                        fields(t)
                        for t in await session.scalars(
                            select(TournamentRecord).where(
                                TournamentRecord.id.in_(associated.union(direct))
                            )
                        )
                    ]
                    card["players"] = [
                        await self._player(session, p)
                        for p in await session.scalars(
                            select(PlayerRecord)
                            .join(
                                PlayerAuthorLinkRecord,
                                PlayerAuthorLinkRecord.player_id == PlayerRecord.id,
                            )
                            .where(PlayerAuthorLinkRecord.author_id == record.id)
                        )
                    ]
                items.append(card)
            return {
                "kind": "admin_management",
                "state": "ready",
                "section": section,
                "items": items,
            }

    async def packet_page(
        self, administrator_id: UUID, *, cursor: UUID | None = None, limit: int = 25,
    ) -> dict:
        if not 1 <= limit <= 25:
            raise ValueError("Packet page size must be between 1 and 25")
        async with self.database.sessions() as session:
            await _require_administrator(session, administrator_id)
            async with background_packet_batch():
                query = (
                    select(PacketVersionRecord).order_by(PacketVersionRecord.id).limit(limit + 1)
                )
                if cursor is not None:
                    query = query.where(PacketVersionRecord.id > cursor)
                versions = tuple(await session.scalars(query))
                page = versions[:limit]
                return {
                    "items": await self._packet_cards(session, page),
                    "next_cursor": page[-1].id if len(versions) > limit else None,
                }

    async def game_page(
        self, administrator_id: UUID, *, cursor: UUID | None = None, limit: int = 25,
    ) -> dict:
        if not 1 <= limit <= 25:
            raise ValueError("Game page size must be between 1 and 25")
        async with self.database.sessions() as session:
            await _require_administrator(session, administrator_id)
            query = (
                select(GameRecord)
                .where(GameRecord.status.in_(GAME_SECTION_STATUSES["past_games"]))
                .order_by(GameRecord.created_at.desc(), GameRecord.id.desc())
                .limit(limit + 1)
            )
            if cursor is not None:
                anchor = await session.get(GameRecord, cursor)
                if anchor is None:
                    return {"items": [], "next_cursor": None}
                query = query.where(or_(
                    GameRecord.created_at < anchor.created_at,
                    and_(
                        GameRecord.created_at == anchor.created_at,
                        GameRecord.id < anchor.id,
                    ),
                ))
            games = tuple(await session.scalars(query))
            page = games[:limit]
            cards = []
            for game in page:
                card = await self._game_card(session, game)
                if card is not None:
                    cards.append(card)
            return {
                "items": cards,
                "next_cursor": page[-1].id if len(games) > limit else None,
            }

    @staticmethod
    async def _game_card(session, game: GameRecord) -> dict | None:
        tournament = await session.get(TournamentRecord, game.tournament_id)
        policy = await session.get(
            TournamentPolicyVersionRecord, game.tournament_policy_version_id
        )
        host = await session.get(PlayerRecord, game.host_player_id)
        type_version = await session.get(
            TournamentTypeVersionRecord, game.tournament_type_version_id
        )
        ruleset_version = await session.get(
            GameRulesetVersionRecord, game.game_ruleset_version_id
        )
        if (
            tournament is None
            or policy is None
            or host is None
            or type_version is None
            or ruleset_version is None
        ):
            return None
        card = fields(game)
        card["name"] = tournament.name
        card["tournament"] = {"id": tournament.id, "name": tournament.name}
        card["host"] = {
            "id": host.id,
            "public_nickname": host.public_nickname,
        }
        card["participants"] = [
            {
                "id": player.id,
                "public_nickname": player.public_nickname,
                "seat": participant.seat,
                "score": participant.score,
                "ready": participant.ready,
                "joined": participant.joined,
                "active": participant.active,
                "is_chair": participant.is_chair,
                "abandoned_at": participant.abandoned_at,
                # Flat counter facts; SI participants keep their scalar score as
                # the only performance fact (their counters stay at zero defaults).
                **(
                    {
                        "correct_count": participant.correct_count,
                        "incorrect_count": participant.incorrect_count,
                        "outcome": participant.outcome,
                        "winning_order": participant.winning_order,
                    }
                    if ruleset_version.key == "7o3x"
                    else {}
                ),
            }
            for participant, player in await session.execute(
                select(GameParticipantRecord, PlayerRecord)
                .join(
                    PlayerRecord,
                    PlayerRecord.id == GameParticipantRecord.player_id,
                )
                .where(GameParticipantRecord.game_id == game.id)
                .order_by(GameParticipantRecord.seat)
            )
        ]
        card["participant_count"] = len(card["participants"])
        card["settings"] = fields(policy)
        card["type"] = type_version.key
        card["ruleset"] = ruleset_version.key
        return card

    @staticmethod
    async def _packet_cards(session, versions) -> list[dict]:
        if not versions:
            return []
        version_ids = [version.id for version in versions]
        packet_ids = {version.packet_id for version in versions}
        packets = {packet.id: fields(packet) for packet in await session.scalars(
            select(LogicalPacketRecord).where(LogicalPacketRecord.id.in_(packet_ids))
        )}
        assignments, tournaments, authors = {}, {}, {}
        for assignment, tournament in await session.execute(
            select(TournamentPacketAssignmentRecord, TournamentRecord)
            .outerjoin(TournamentRecord,
                       TournamentRecord.id == TournamentPacketAssignmentRecord.tournament_id)
            .where(TournamentPacketAssignmentRecord.packet_id.in_(packet_ids))
            .order_by(TournamentPacketAssignmentRecord.id)
        ):
            assignments.setdefault(assignment.packet_id, []).append(fields(assignment))
            if tournament is not None:
                tournaments.setdefault(assignment.packet_id, []).append(fields(tournament))
        themes = dict((await session.execute(
            select(ThemeRevisionRecord.packet_version_id, func.count())
            .where(ThemeRevisionRecord.packet_version_id.in_(version_ids))
            .group_by(ThemeRevisionRecord.packet_version_id)
        )).all())
        placements = question_placements()
        questions = dict((await session.execute(
            select(placements.c.packet_version_id, func.count())
            .where(placements.c.packet_version_id.in_(version_ids))
            .group_by(placements.c.packet_version_id)
        )).all())
        attribution = packet_author_rows(version_ids).subquery()
        for version_id, author in await session.execute(
            select(attribution.c.packet_version_id, AuthorRecord)
            .join(AuthorRecord, AuthorRecord.id == attribution.c.author_id)
            .order_by(AuthorRecord.id)
        ):
            authors.setdefault(version_id, []).append(fields(author))
        return [{
            **fields(version), "packet": packets.get(version.packet_id),
            "tournaments": tournaments.get(version.packet_id, []),
            "assignments": assignments.get(version.packet_id, []),
            "themes": themes.get(version.id, 0), "questions": questions.get(version.id, 0),
            "authors": authors.get(version.id, []),
        } for version in versions]

    @staticmethod
    async def _player(session, player) -> dict:
        card = fields(player)
        ban = await session.get(PlayerBanRecord, player.id)
        admin = await session.get(PlatformAdministratorRecord, player.id)
        card["ban"] = fields(ban) if ban and ban.lifted_at is None else None
        card["administrator"] = bool(admin and admin.revoked_at is None)
        card["tournaments"] = []
        for membership, tournament in await session.execute(
            select(TournamentMembershipRecord, TournamentRecord).join(
                TournamentRecord, TournamentRecord.id == TournamentMembershipRecord.tournament_id
            ).where(TournamentMembershipRecord.player_id == player.id)
        ):
            card["tournaments"].append({
                **fields(membership), "id": tournament.id, "name": tournament.name,
            })
        card["authors"] = [fields(author) for author in await session.scalars(
            select(AuthorRecord).join(PlayerAuthorLinkRecord,
                PlayerAuthorLinkRecord.author_id == AuthorRecord.id).where(
                PlayerAuthorLinkRecord.player_id == player.id))]
        card["rulesets"] = [
            fields(r)
            for r in await session.scalars(
                select(RulesetRatingRecord).where(RulesetRatingRecord.player_id == player.id)
            )
        ]
        card["games_played"] = await session.scalar(
            select(func.count())
            .select_from(GameParticipantRecord)
            .join(GameRecord, GameRecord.id == GameParticipantRecord.game_id)
            .where(
                GameParticipantRecord.player_id == player.id,
                GameRecord.status.in_(("completed", "finalized")),
            )
        )
        card["reports"] = [
            {"kind": kind, "count": count}
            for kind, count in (
                await session.execute(
                    select(PlayerReportRecord.kind, func.count())
                    .where(PlayerReportRecord.reported_player_id == player.id)
                    .group_by(PlayerReportRecord.kind)
                )
            )
        ]
        return card

    async def moderate_tournament(
        self,
        administrator_id: UUID,
        tournament_id: UUID,
        *,
        command: str,
        expected_version: int,
        confirm: bool,
    ) -> dict:
        if not confirm or command not in {"halt", "resume", "abolish"}:
            raise ValueError("Explicit confirmation is required")
        async with self.database.transaction() as session:
            await _require_administrator(session, administrator_id)
            tournament = await session.get(TournamentRecord, tournament_id, with_for_update=True)
            if tournament is None:
                raise LookupError("Tournament not found")
            if tournament.settings_version != expected_version:
                raise StaleWriteError("Tournament changed")
            if tournament.moderation_status == "abolished":
                raise ValueError("Abolition is permanent")
            if command == "halt" and not (
                tournament.moderation_status == "normal"
                and tournament.status == "active"
                and tournament.actual_starts_at is not None
                and tournament.actual_ends_at is None
            ):
                raise ValueError("Only ongoing tournaments can be halted")
            if command == "resume" and tournament.moderation_status != "halted":
                raise ValueError("Only halted tournaments can be resumed")
            now = datetime.now(UTC)
            tournament.moderation_status = {
                "halt": "halted",
                "resume": "normal",
                "abolish": "abolished",
            }[command]
            tournament.moderated_by_id = administrator_id
            tournament.moderated_at = now
            tournament.settings_version += 1
            if command == "abolish":
                tournament.status = "completed"
                tournament.actual_ends_at = now
                tournament.registration_open = False
                tournament.registration_open_override = False
                entries = list(
                    await session.scalars(
                        select(RulesetRatingLedgerRecord)
                        .where(
                            RulesetRatingLedgerRecord.tournament_id == tournament_id,
                            RulesetRatingLedgerRecord.reason == "pairwise_elo",
                        )
                        .order_by(RulesetRatingLedgerRecord.player_id, RulesetRatingLedgerRecord.id)
                    )
                )
                for entry in entries:
                    rating = await session.get(
                        RulesetRatingRecord,
                        (entry.ruleset_key, entry.player_id),
                        with_for_update=True,
                    )
                    before = Decimal(rating.rating)
                    delta = -Decimal(entry.delta)
                    rating.rating = before + delta
                    session.add(
                        RulesetRatingLedgerRecord(
                            ruleset_key=entry.ruleset_key,
                            tournament_id=tournament_id,
                            game_id=entry.game_id,
                            player_id=entry.player_id,
                            rating_before=before,
                            delta=delta,
                            rating_after=before + delta,
                            confidence_before=entry.confidence_after,
                            confidence_after=entry.confidence_after,
                            k_factor=entry.k_factor,
                            tournament_weight=entry.tournament_weight,
                            rating_model=entry.rating_model,
                            reason="admin_correction",
                            played_at=now,
                        )
                    )
            return fields(tournament)

    async def set_tournament_rating_weight(
        self,
        administrator_id: UUID,
        tournament_id: UUID,
        *,
        weight: float,
        expected_version: int,
    ) -> dict:
        decimal_weight = Decimal(str(weight))
        if not 0.1 <= decimal_weight <= 1:
            raise ValueError("Rating weight must be between 0.1 and 1")
        async with self.database.transaction() as session:
            await _require_administrator(session, administrator_id)
            tournament = await session.get(TournamentRecord, tournament_id, with_for_update=True)
            if tournament is None:
                raise LookupError("Tournament not found")
            if tournament.settings_version != expected_version:
                raise StaleWriteError("Tournament changed")
            if tournament.moderation_status != "normal":
                raise PermissionError("Tournament is halted or abolished")
            policy = await session.scalar(
                select(TournamentPolicyVersionRecord)
                .where(TournamentPolicyVersionRecord.tournament_id == tournament_id)
                .order_by(TournamentPolicyVersionRecord.version.desc())
                .limit(1)
            )
            if policy is None:
                raise LookupError("Tournament settings not found")
            session.add(
                TournamentPolicyVersionRecord(
                    tournament_id=tournament_id,
                    version=policy.version + 1,
                    default_parameters=policy.default_parameters,
                    player_mutable_parameters=policy.player_mutable_parameters,
                    policies={
                        **policy.policies,
                        "ruleset_rating_weight": weight,
                    },
                    created_by_id=administrator_id,
                )
            )
            tournament.settings_version += 1
            await session.flush()
            return fields(tournament)

    async def save_tester(
        self, administrator_id: UUID, *, display_name: str, tester_id: UUID | None = None,
        expected_version: str | None = None, first_name: str | None = None,
        second_name: str | None = None, surname: str | None = None,
        telegram_link: str | None = None,
    ) -> dict:
        async with self.database.transaction() as session:
            await lock_author_exposure(session)
            await _require_administrator(session, administrator_id)
            if tester_id is None:
                tester = TesterRecord()
                session.add(tester)
            else:
                tester = await session.get(TesterRecord, tester_id, with_for_update=True)
                if tester is None:
                    raise LookupError("Tester not found")
                if tester_version(tester) != expected_version:
                    raise StaleWriteError("Tester data has changed")
            name = " ".join(display_name.split())
            if not name or len(name) > 300:
                raise ValueError("Tester display name must contain 1–300 characters")
            tester.display_name = name
            for key, value in {"first_name": first_name, "second_name": second_name,
                               "surname": surname}.items():
                setattr(tester, key, TournamentService._normalize_author_component(value, key)
                        if value and value.strip() else None)
            tester.telegram_link, tester.telegram_username = (
                TournamentService._normalize_telegram_link(telegram_link)
            )
            await session.flush()
            return {**fields(tester), "version": tester_version(tester)}

    async def link_tester(self, administrator_id: UUID, tester_id: UUID, target: str) -> dict:
        async with self.database.transaction() as session:
            await lock_author_exposure(session)
            await _require_administrator(session, administrator_id)
            if not target.startswith("@"):
                UUID(target)
            player = await _resolve_player(session, target.removeprefix("@"))
            tester = await session.get(TesterRecord, tester_id)
            if player is None or player.status != "active" or tester is None:
                raise LookupError("Active player or tester not found")
            await session.execute(select(func.pg_advisory_xact_lock(
                AuthorLinkService._pair_lock_key(player.id, tester_id)
            )))
            if await session.get(PlayerTesterLinkRecord, (player.id, tester_id)):
                return {"linked": True}
            request = await session.scalar(select(PlayerTesterLinkRequestRecord).where(
                PlayerTesterLinkRequestRecord.player_id == player.id,
                PlayerTesterLinkRequestRecord.tester_id == tester_id,
                PlayerTesterLinkRequestRecord.status == "pending",
            ).with_for_update())
            if request is None:
                request = PlayerTesterLinkRequestRecord(player_id=player.id, tester_id=tester_id)
                session.add(request)
            now = datetime.now(UTC)
            request.status = "approved"
            request.decided_by_id = administrator_id
            request.decided_at = now
            request.decision_note = "Linked through administrator management"
            await session.flush()
            session.add(PlayerTesterLinkRecord(
                player_id=player.id, tester_id=tester_id, approved_request_id=request.id,
                approved_by_id=administrator_id, approved_at=now,
            ))
            await burn_author_content(session, tester_id=tester_id)
            return {"linked": True}

    async def unlink_tester(
        self, administrator_id: UUID, tester_id: UUID, player_id: UUID, *, confirm: bool,
    ) -> dict:
        async with self.database.transaction() as session:
            await lock_author_exposure(session)
            await _require_administrator(session, administrator_id)
            if not confirm:
                raise ValueError("Tester unlink requires confirmation")
            if await session.get(TesterRecord, tester_id) is None:
                raise LookupError("Tester not found")
            # Burn before removal as well: unlinking never restores freshness or deletes history.
            await burn_author_content(session, tester_id=tester_id)
            await session.execute(delete(PlayerTesterLinkRecord).where(
                PlayerTesterLinkRecord.tester_id == tester_id,
                PlayerTesterLinkRecord.player_id == player_id,
            ))
            return {"unlinked": True}

    async def merge_testers(
        self, administrator_id: UUID, tester_id: UUID, merge_tester_id: UUID, *, confirm: bool,
    ) -> dict:
        async with self.database.transaction() as session:
            await lock_author_exposure(session)
            await _require_administrator(session, administrator_id)
            if not confirm or tester_id == merge_tester_id:
                raise ValueError("Confirm a merge of two distinct testers")
            primary = await session.get(TesterRecord, tester_id, with_for_update=True)
            secondary = await session.get(TesterRecord, merge_tester_id, with_for_update=True)
            if primary is None or secondary is None:
                raise LookupError("Tester not found")
            # All link players survive, as for authors; no player account itself is merged.
            await burn_author_content(session, tester_id=tester_id)
            await burn_author_content(session, tester_id=merge_tester_id)
            for membership in await session.scalars(select(PacketVersionTesterRecord).where(
                PacketVersionTesterRecord.tester_id == merge_tester_id,
            )):
                existing = await session.get(PacketVersionTesterRecord,
                                             (membership.packet_version_id, tester_id))
                if existing is not None:
                    await session.delete(membership)
                else:
                    membership.tester_id = tester_id
            # Preserve explicit namesake choices and the default resolution of unsaved slots.
            # Source text and played content remain untouched.
            from sitg_bot.services.packets import PacketAdminService

            draft_testers = PacketDraftRecord.content.op("->")("testers")
            for draft in await session.scalars(select(PacketDraftRecord).where(or_(
                PacketDraftRecord.tester_bindings != text("'{}'::jsonb"),
                and_(
                    func.jsonb_typeof(draft_testers) == "array",
                    func.jsonb_array_length(draft_testers) > 0,
                ),
            )).with_for_update()):
                bindings = dict(draft.tester_bindings)
                names = draft.content.get("testers", [])
                for index, name in enumerate(names if isinstance(names, (list, tuple)) else ()):
                    slot = str(index)
                    if slot in bindings or not isinstance(name, str):
                        continue
                    default = await session.scalar(select(TesterRecord.id).where(
                        func.regexp_replace(func.lower(TesterRecord.display_name), r"\s+", " ", "g")
                        .in_(PacketAdminService._name_match_forms(name))
                    ).order_by(func.lower(TesterRecord.display_name), TesterRecord.id).limit(1))
                    if default == merge_tester_id:
                        bindings[slot] = str(merge_tester_id)
                bindings = {slot: str(tester_id) if value == str(merge_tester_id) else value
                            for slot, value in bindings.items()}
                if bindings != draft.tester_bindings:
                    draft.tester_bindings = bindings
                    draft.version += 1
            links = list(await session.scalars(select(PlayerTesterLinkRecord).where(
                PlayerTesterLinkRecord.tester_id.in_((tester_id, merge_tester_id)),
            )))
            linked_players = {link.player_id for link in links}
            requests = list(await session.scalars(select(PlayerTesterLinkRequestRecord).where(
                PlayerTesterLinkRequestRecord.tester_id.in_((tester_id, merge_tester_id)),
            ).order_by(PlayerTesterLinkRequestRecord.created_at,
                       PlayerTesterLinkRequestRecord.id).with_for_update()))
            pending_players = set()
            for request in sorted(requests, key=lambda r: r.tester_id != tester_id):
                if request.status != "pending":
                    continue
                if request.player_id in linked_players or request.player_id in pending_players:
                    request.status = "cancelled"
                    request.cancelled_at = datetime.now(UTC)
                    request.decision_note = "Superseded by administrator tester merge"
                else:
                    pending_players.add(request.player_id)
            # Close collisions before moving identities to satisfy the partial unique index.
            await session.flush()
            for request in requests:
                request.tester_id = tester_id
            primary_players = {link.player_id for link in links if link.tester_id == tester_id}
            for link in links:
                if link.tester_id == tester_id:
                    continue
                if link.player_id in primary_players:
                    await session.delete(link)
                else:
                    link.tester_id = tester_id
            await session.flush()
            await burn_author_content(session, tester_id=tester_id)
            await session.delete(secondary)
            await session.flush()
            return {"merged": True, "tester_id": str(tester_id),
                    "merged_tester_id": str(merge_tester_id), "display_name": primary.display_name}

    async def update_author(
        self, administrator_id: UUID, author_id: UUID, *, expected_version: str,
        display_name: str, first_name: str | None = None, second_name: str | None = None,
        surname: str | None = None, telegram_link: str | None = None,
    ) -> dict:
        async with self.database.transaction() as session:
            await _require_administrator(session, administrator_id)
            author = await session.get(AuthorRecord, author_id, with_for_update=True)
            if author is None:
                raise LookupError("Author not found")
            if author_version(author) != expected_version:
                raise StaleWriteError("Author data has changed")
            name = " ".join(display_name.split())
            if not name or len(name) > 300:
                raise ValueError("Author display name must contain 1–300 characters")
            components = {
                key: TournamentService._normalize_author_component(value, key)
                if value and value.strip() else None
                for key, value in {"first_name": first_name, "second_name": second_name,
                                   "surname": surname}.items()
            }
            link, username = TournamentService._normalize_telegram_link(telegram_link)
            author.display_name = name
            for key, value in components.items():
                setattr(author, key, value)
            author.telegram_link, author.telegram_username = link, username
            await session.flush()
            return {**fields(author), "version": author_version(author)}

    async def split_author(
        self, administrator_id: UUID, author_id: UUID, *, expected_version: str,
        recipient_index: int, confirm: bool,
    ) -> dict:
        """Replace a combined identity with new coauthors in one transaction."""
        async with self.database.transaction() as session:
            await lock_author_exposure(session)
            await _require_administrator(session, administrator_id)
            original = await session.get(AuthorRecord, author_id, with_for_update=True)
            if original is None:
                raise LookupError("Author not found")
            if author_version(original) != expected_version:
                raise StaleWriteError("Author data has changed")
            names = split_author_names(original.display_name)
            if not confirm or not names or not 0 <= recipient_index < len(names):
                raise ValueError("Confirm the split and select the recipient of existing links")
            await burn_author_content(session, author_id=author_id)
            authors = [AuthorRecord(display_name=name) for name in names]
            session.add_all(authors)
            await session.flush()
            recipient = authors[recipient_index]
            recipient.telegram_link = original.telegram_link
            recipient.telegram_username = original.telegram_username
            ids = tuple(author.id for author in authors)
            for model in (ThemeRecord, ThemeRevisionRecord, LogicalQuestionRecord,
                          QuestionRevisionRecord):
                for record in await session.scalars(
                    select(model).where(model.has_author(author_id))
                ):
                    record.author_ids = tuple(dict.fromkeys(
                        replacement for value in record.author_ids
                        for replacement in (ids if value == author_id else (value,))
                    ))
            await session.execute(update(PacketVersionRecord).where(
                PacketVersionRecord.lead_author_id == author_id,
            ).values(lead_author_id=recipient.id))
            await session.execute(update(LogicalPacketRecord).where(
                LogicalPacketRecord.statistical_author_id == author_id,
            ).values(statistical_author_id=recipient.id))
            for draft in await session.scalars(select(PacketDraftRecord).with_for_update()):
                self._split_draft_author(draft, original, authors, recipient)
            for model in (PlayerAuthorLinkRecord, PlayerAuthorLinkRequestRecord):
                await session.execute(update(model).where(model.author_id == author_id).values(
                    author_id=recipient.id,
                ))
            for membership in await session.scalars(select(TournamentAuthorRecord).where(
                TournamentAuthorRecord.author_id == author_id,
            )):
                session.add_all([TournamentAuthorRecord(
                    tournament_id=membership.tournament_id, author_id=value,
                    added_by_id=administrator_id,
                ) for value in ids])
                tournament = await session.get(TournamentRecord, membership.tournament_id)
                tournament.settings_version += 1
                await session.delete(membership)
            await session.flush()
            await burn_author_content(session, author_id=recipient.id)
            await session.delete(original)
            await session.flush()
            return {"split": True, "original_author_id": str(author_id),
                    "recipient_author_id": str(recipient.id),
                    "authors": [{"id": str(author.id), "display_name": author.display_name}
                                for author in authors]}

    @staticmethod
    def _split_draft_author(draft, original, authors, recipient) -> None:
        content = deepcopy(draft.content)
        bindings = dict(draft.author_bindings)
        original_id = str(original.id)

        def matches(name):
            if not isinstance(name, str):
                return False
            bound = bindings.get(name)
            return bound == original_id if bound else (
                " ".join(name.split()).casefold()
                == " ".join(original.display_name.split()).casefold()
            )

        def source_names(item):
            names = item.get("authors", [item.get("author", "")])
            return [name for name in names if isinstance(name, str)] if isinstance(
                names, (list, tuple)
            ) else []

        containers = []
        themes = content.get("themes", [])
        for theme in themes if isinstance(themes, (list, tuple)) else ():
            if isinstance(theme, dict):
                containers.append(theme)
                questions = theme.get("questions", [])
                if isinstance(questions, (list, tuple)):
                    containers.extend(q for q in questions if isinstance(q, dict))
        existing_names = {
            name for item in containers
            for name in source_names(item)
            if isinstance(name, str) and not matches(name)
        } | set(bindings)
        aliases = []
        for index, author in enumerate(authors, 1):
            alias = author.display_name
            suffix = index
            # Preserve unrelated bindings when a new author has the same source spelling.
            while alias in existing_names:
                alias = f"{author.display_name[:270]} (coauthor {suffix})"
                suffix += 1
            aliases.append(alias)
            existing_names.add(alias)
        changed = False
        for item in containers:
            names = source_names(item)
            if not any(matches(name) for name in names):
                continue
            item["authors"] = [part for name in names
                               for part in (aliases if matches(name) else [name]) if part]
            item["author"] = ", ".join(item["authors"])
            changed = True
        if draft.lead_author_id == original.id or (
            draft.lead_author_id is None and matches(content.get("lead_author", ""))
        ):
            content["lead_author"] = aliases[authors.index(recipient)]
            draft.lead_author_id = recipient.id
            changed = True
        if original_id in bindings.values():
            bindings = {name: value for name, value in bindings.items() if value != original_id}
            changed = True
        if changed:
            bindings.update({
                name: str(author.id) for name, author in zip(aliases, authors, strict=True)
            })
            draft.content, draft.author_bindings = content, bindings
            draft.version += 1

    async def link_author(self, administrator_id: UUID, author_id: UUID, target: str) -> dict:
        # Use the same pair lock and approval records as player-requested links.
        async with self.database.transaction() as session:
            await lock_author_exposure(session)
            await _require_administrator(session, administrator_id)
            if not target.startswith("@"):
                UUID(target)
            player = await _resolve_player(session, target.removeprefix("@"))
            author = await session.get(AuthorRecord, author_id)
            if player is None or player.status != "active" or author is None:
                raise LookupError("Active player or author not found")
            await session.execute(
                select(
                    func.pg_advisory_xact_lock(
                        AuthorLinkService._pair_lock_key(player.id, author_id)
                    )
                )
            )
            if await session.get(PlayerAuthorLinkRecord, (player.id, author_id)):
                return {"linked": True}
            request = await session.scalar(
                select(PlayerAuthorLinkRequestRecord)
                .where(
                    PlayerAuthorLinkRequestRecord.player_id == player.id,
                    PlayerAuthorLinkRequestRecord.author_id == author_id,
                    PlayerAuthorLinkRequestRecord.status == "pending",
                )
                .with_for_update()
            )
            if request is None:
                request = PlayerAuthorLinkRequestRecord(player_id=player.id, author_id=author_id)
                session.add(request)
            now = datetime.now(UTC)
            request.status = "approved"
            request.decided_by_id = administrator_id
            request.decided_at = now
            request.decision_note = "Linked through administrator management"
            await session.flush()
            session.add(
                PlayerAuthorLinkRecord(
                    player_id=player.id,
                    author_id=author_id,
                    approved_request_id=request.id,
                    approved_by_id=administrator_id,
                    approved_at=now,
                )
            )
            await burn_author_content(session, author_id=author_id)
            return {"linked": True}

    async def merge_authors(
        self,
        administrator_id: UUID,
        author_id: UUID,
        merge_author_id: UUID,
        *,
        confirm: bool,
    ) -> dict:
        """Join two author identities into one.

        The second author is deleted; their statistics, attributions, links, and
        requests transfer to the first author. Rows that would collide with the
        surviving identity (duplicate links, tournament authorships, and pending
        requests that can no longer be approved) are dropped in favour of the
        surviving author's row.
        """
        if author_id == merge_author_id:
            raise ValueError("An author cannot be joined with itself")
        if not confirm:
            raise ValueError("Author merge requires confirmation")
        async with self.database.transaction() as session:
            await lock_author_exposure(session)
            await _require_administrator(session, administrator_id)
            primary = await session.get(AuthorRecord, author_id, with_for_update=True)
            secondary = await session.get(AuthorRecord, merge_author_id, with_for_update=True)
            if primary is None or secondary is None:
                raise LookupError("Author not found")
            summary = {
                "questions": await session.scalar(
                    select(func.count()).select_from(QuestionRevisionRecord).where(
                        QuestionRevisionRecord.has_author(merge_author_id)
                    )
                ),
                "themes": await session.scalar(
                    select(func.count()).select_from(ThemeRevisionRecord).where(
                        ThemeRevisionRecord.has_author(merge_author_id)
                    )
                ),
                "packets": await session.scalar(
                    select(func.count()).select_from(LogicalPacketRecord).where(
                        LogicalPacketRecord.statistical_author_id == merge_author_id
                    )
                ),
                "linked_players": await session.scalar(
                    select(func.count()).select_from(PlayerAuthorLinkRecord).where(
                        PlayerAuthorLinkRecord.author_id == merge_author_id
                    )
                ),
                "tournaments": await session.scalar(
                    select(func.count()).select_from(TournamentAuthorRecord).where(
                        TournamentAuthorRecord.author_id == merge_author_id
                    )
                ),
            }
            await session.execute(
                update(PacketDraftRecord)
                .where(PacketDraftRecord.lead_author_id == merge_author_id)
                .values(lead_author_id=author_id)
            )
            await session.execute(
                update(PacketVersionRecord)
                .where(PacketVersionRecord.lead_author_id == merge_author_id)
                .values(lead_author_id=author_id)
            )
            await session.execute(
                update(LogicalPacketRecord)
                .where(LogicalPacketRecord.statistical_author_id == merge_author_id)
                .values(statistical_author_id=author_id)
            )
            for model in (ThemeRecord, ThemeRevisionRecord, LogicalQuestionRecord,
                          QuestionRevisionRecord):
                for record in await session.scalars(select(model).where(
                    model.has_author(merge_author_id)
                )):
                    record.author_ids = tuple(dict.fromkeys(
                        author_id if value == merge_author_id else value
                        for value in record.author_ids
                    ))
            await session.flush()
            # Draft Telegram author bindings map display names to author IDs.
            secondary_text = str(merge_author_id)
            for draft in await session.scalars(
                select(PacketDraftRecord).where(
                    PacketDraftRecord.author_bindings != {}  # type: ignore[comparison-overlap]
                )
            ):
                if secondary_text not in set(draft.author_bindings.values()):
                    continue
                draft.author_bindings = {
                    name: str(author_id) if value == secondary_text else value
                    for name, value in draft.author_bindings.items()
                }
            # Pending requests that could never be approved after the merge are
            # dropped; every other request is re-pointed at the surviving author.
            blocked_players = select(PlayerAuthorLinkRequestRecord.player_id).where(
                PlayerAuthorLinkRequestRecord.status == "pending",
                PlayerAuthorLinkRequestRecord.author_id == author_id,
            ).union(
                select(PlayerAuthorLinkRecord.player_id).where(
                    PlayerAuthorLinkRecord.author_id == author_id
                )
            )
            await session.execute(
                delete(PlayerAuthorLinkRequestRecord).where(
                    PlayerAuthorLinkRequestRecord.author_id == merge_author_id,
                    PlayerAuthorLinkRequestRecord.status == "pending",
                    PlayerAuthorLinkRequestRecord.player_id.in_(blocked_players),
                )
            )
            await session.execute(
                update(PlayerAuthorLinkRequestRecord)
                .where(PlayerAuthorLinkRequestRecord.author_id == merge_author_id)
                .values(author_id=author_id)
            )
            await session.execute(
                delete(PlayerAuthorLinkRecord).where(
                    PlayerAuthorLinkRecord.author_id == merge_author_id,
                    PlayerAuthorLinkRecord.player_id.in_(
                        select(PlayerAuthorLinkRecord.player_id).where(
                            PlayerAuthorLinkRecord.author_id == author_id
                        )
                    ),
                )
            )
            await session.execute(
                update(PlayerAuthorLinkRecord)
                .where(PlayerAuthorLinkRecord.author_id == merge_author_id)
                .values(author_id=author_id)
            )
            await session.execute(
                delete(TournamentAuthorRecord).where(
                    TournamentAuthorRecord.author_id == merge_author_id,
                    TournamentAuthorRecord.tournament_id.in_(
                        select(TournamentAuthorRecord.tournament_id).where(
                            TournamentAuthorRecord.author_id == author_id
                        )
                    ),
                )
            )
            await session.execute(
                update(TournamentAuthorRecord)
                .where(TournamentAuthorRecord.author_id == merge_author_id)
                .values(author_id=author_id)
            )
            # Players inherited from the joined author must be burned on the
            # surviving author's content, including the transferred attribution.
            await burn_author_content(session, author_id=author_id)
            await session.delete(secondary)
            await session.flush()
            return {
                "merged": True,
                "author_id": str(author_id),
                "merged_author_id": str(merge_author_id),
                "display_name": primary.display_name,
                **summary,
            }
