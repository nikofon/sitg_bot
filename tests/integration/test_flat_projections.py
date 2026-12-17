"""Backend Ladder 7o3x settings/discovery/listing/profile/statistics projections.

Descriptor rows and registries used here are explicitly injected test state.
Rows the fixture creates are deactivated during cleanup; rows that already exist
(production descriptors registered by migration 0025) are restored to their prior
state instead, so activation survives test teardown.
"""

import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import select, update
from test_flat_packets import ADAPTERS, RULESETS, flat_fixture, identities, publish_flat
from test_lobby_architecture import database_url as database_url
from test_lobby_architecture import tournament_fixture
from test_player_profiles import build_fixture, record_game

from sitg_bot.domain.packet import FLAT_PACKET_SCHEMA, FlatPacket, Question
from sitg_bot.domain.seven_o_three_x_settings import SevenOThreeXSettings
from sitg_bot.services.author_profiles import AuthorProfileService
from sitg_bot.services.matchmaking import InvitationMatchmakingService
from sitg_bot.services.packet_blocks import PacketBlockService
from sitg_bot.services.profiles import PlayerProfileService
from sitg_bot.services.tournament_profiles import TournamentProfileService
from sitg_bot.services.tournaments import TournamentService
from sitg_bot.storage.database import Database
from sitg_bot.storage.models import (
    AnswerAttemptRecord,
    AuthorRecord,
    FlatPacketQuestionRecord,
    GamePacketVersionRecord,
    GameParticipantRecord,
    GameRecord,
    GameResultRecord,
    GameRulesetVersionRecord,
    LogicalQuestionRecord,
    PlayerExposureClaimRecord,
    PlayerQuestionStateRecord,
    QuestionRevisionRecord,
    QuestionRoundRecord,
    RulesetRatingLedgerRecord,
    RulesetRatingRecord,
    TournamentCreationTokenRecord,
    TournamentPolicyVersionRecord,
    TournamentRecord,
    TournamentTypeVersionRecord,
)

pytestmark = pytest.mark.integration

FLAT_RULESET_KEY = "7o3x"
SI_ONLY_PARAMETERS = ("question_values", "minus_multiplier", "theme_count")
SI_ONLY_MESSAGE_TIMINGS = (
    "game_start_to_first_theme_delay", "theme_to_first_question_delay",
    "theme_author_to_commentary_delay", "theme_commentary_to_question_delay",
    "question_cost_announcement_delay", "last_question_to_theme_complete_delay",
    "theme_complete_to_scoreboard_delay", "between_themes_delay",
)


class _Descriptors:
    """Explicit injected descriptor state with exact generated-record ownership.

    ``created`` marks rows this fixture inserted; only those are deactivated on
    cleanup. Pre-existing rows (e.g. production descriptors registered by
    migration 0025) keep their prior ``active`` flag and ``rules``.
    """

    def __init__(
        self,
        ruleset_id: UUID,
        ladder_v2_id: UUID,
        classic_v2_id: UUID,
        *,
        ruleset_created: bool,
        ladder_created: bool,
        classic_created: bool,
        ladder_prior: tuple[bool, dict] | None,
        classic_prior: tuple[bool, dict] | None,
    ) -> None:
        self.ruleset_id = ruleset_id
        self.ladder_v2_id = ladder_v2_id
        self.classic_v2_id = classic_v2_id
        self.ruleset_created = ruleset_created
        self.ladder_created = ladder_created
        self.classic_created = classic_created
        self.ladder_prior = ladder_prior
        self.classic_prior = classic_prior


async def _activate_descriptors(database: Database) -> _Descriptors:
    async with database.transaction() as session:
        ruleset = await session.scalar(
            select(GameRulesetVersionRecord).where(
                GameRulesetVersionRecord.key == FLAT_RULESET_KEY,
                GameRulesetVersionRecord.version == 1,
            )
        )
        ruleset_created = ruleset is None
        if ruleset is None:
            ruleset = GameRulesetVersionRecord(
                key=FLAT_RULESET_KEY, version=1, name="Test only", active=True,
            )
            session.add(ruleset)
        else:
            ruleset.active = True
        await session.flush()
        rows = (
            await session.execute(
                select(TournamentTypeVersionRecord).where(
                    TournamentTypeVersionRecord.key.in_(("ladder", "classic")),
                    TournamentTypeVersionRecord.version.in_((1, 2)),
                )
            )
        ).scalars()
        versions: dict[tuple[str, int], TournamentTypeVersionRecord] = {
            (version.key, version.version): version for version in rows
        }
        injected = []
        created = {}
        prior: dict[str, tuple[bool, dict] | None] = {}
        for key in ("ladder", "classic"):
            existing = versions.get((key, 2))
            rules = {**versions[(key, 1)].rules,
                     "compatible_rulesets": ["si", FLAT_RULESET_KEY]}
            if existing is not None:
                created[key] = False
                prior[key] = (existing.active, dict(existing.rules))
                existing.rules = rules
                existing.active = True
                injected.append(existing)
            else:
                created[key] = True
                prior[key] = None
                injected.append(TournamentTypeVersionRecord(
                    key=key, version=2, name=key.capitalize(), active=True, rules=rules,
                ))
        session.add_all(injected)
        await session.flush()
        return _Descriptors(
            ruleset.id, injected[0].id, injected[1].id,
            ruleset_created=ruleset_created,
            ladder_created=created["ladder"],
            classic_created=created["classic"],
            ladder_prior=prior["ladder"],
            classic_prior=prior["classic"],
        )


async def _deactivate_descriptors(database: Database, state: _Descriptors) -> None:
    async with database.transaction() as session:
        if state.ruleset_created:
            record = await session.get(GameRulesetVersionRecord, state.ruleset_id)
            if record is not None:
                record.active = False
        for identity, created, prior in (
            (state.ladder_v2_id, state.ladder_created, state.ladder_prior),
            (state.classic_v2_id, state.classic_created, state.classic_prior),
        ):
            record = await session.get(TournamentTypeVersionRecord, identity)
            if record is None:
                continue
            if created:
                record.active = False
            elif prior is not None:
                record.active, record.rules = prior[0], prior[1]


async def _creation_token(
    database: Database, tournaments: TournamentService, issuer: UUID
) -> str:
    raw_token = secrets.token_urlsafe(32)
    async with database.transaction() as session:
        digest = tournaments._token_digest(raw_token)
        session.add(TournamentCreationTokenRecord(
            token_digest=digest, fingerprint=digest[:12], issued_by_id=issuer,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        ))
    return raw_token


async def test_ladder_7o3x_creation_settings_finalization_and_listings(database_url):
    database = Database(database_url)
    state = None
    try:
        fixture = await tournament_fixture(database, player_count=2)
        state = await _activate_descriptors(database)
        tournaments = TournamentService(database, rulesets=RULESETS)
        token = await _creation_token(database, tournaments, fixture.manager.id)
        create = dict(
            creator_id=fixture.manager.id, name="Flat ladder",
            slug=f"flat-{secrets.token_hex(8)}",
            type_key="ladder", game_ruleset_key=FLAT_RULESET_KEY, visibility="public",
        )

        # Ladder-only compatibility: rejected even when a type descriptor
        # advertises 7o3x, and SI-only fields never reach flat storage.
        with pytest.raises(ValueError, match="7o3x supports Ladder tournaments only"):
            await tournaments.create_tournament(
                raw_token=token, **{**create, "type_key": "classic"}
            )
        with pytest.raises(ValueError, match="Unknown 7o3x setting"):
            await tournaments.create_tournament(
                raw_token=token,
                default_parameters={"question_values": [10, 20, 30, 40, 50]}, **create,
            )
        with pytest.raises(ValueError, match="Unknown 7o3x setting"):
            await tournaments.create_tournament(
                raw_token=token, default_parameters={"minus_multiplier": 1}, **create,
            )
        with pytest.raises(ValueError, match="Unknown mutable parameter"):
            await tournaments.create_tournament(
                raw_token=token, player_mutable_parameters={"theme_count"}, **create,
            )

        created = await tournaments.create_tournament(
            raw_token=token,
            player_mutable_parameters={"maximum_players", "correct_target"},
            **create,
        )
        assert created.ruleset_key == FLAT_RULESET_KEY and created.ruleset_version == 1

        settings = await tournaments.manager_settings(created.id, fixture.manager.id)
        assert settings.default_parameters == SevenOThreeXSettings().to_dict()
        assert settings.default_parameters["correct_target"] == 7
        assert settings.default_parameters["incorrect_target"] == 3
        descriptor_names = {item.name for item in settings.setting_descriptors}
        assert descriptor_names == set(SevenOThreeXSettings.__dataclass_fields__)
        assert not descriptor_names.intersection(SI_ONLY_PARAMETERS)
        assert not descriptor_names.intersection(SI_ONLY_MESSAGE_TIMINGS)
        targets = {item.name: item for item in settings.setting_descriptors}
        assert targets["correct_target"].value_type == "integer"
        assert targets["correct_target"].value == 7
        assert targets["incorrect_target"].value == 3
        assert FLAT_RULESET_KEY in settings.ruleset_options

        # Unfinalized discovery stays hidden from players (the shared test DB may
        # retain finalized leftovers, so membership is asserted, not totals).
        page = await tournaments.list_visible(
            fixture.players[0].id, ruleset_key=FLAT_RULESET_KEY, limit=100
        )
        assert all(listed.id != created.id for listed in page.items)

        values = dict(
            name=created.name, slug=created.slug, type_key="ladder",
            game_ruleset_key=FLAT_RULESET_KEY, visibility="public", language="und",
            payment_type="free", pricing_plans=[], registration_open=False,
            registration_starts_at=None, registration_ends_at=None, starts_at=None,
            planned_ends_at=None, author_names=(),
            default_parameters=dict(settings.default_parameters),
            player_mutable_parameters=set(settings.player_mutable_parameters),
            policies=dict(settings.policies),
        )

        # Strict flat settings reject SI-only fields server-side, and an
        # incompatible type switch is refused by the pinned descriptor rules.
        with pytest.raises(ValueError, match="Unknown 7o3x setting"):
            await tournaments.update_manager_settings(
                created.id, fixture.manager.id, expected_version=settings.settings_version,
                **{**values, "default_parameters": {**values["default_parameters"],
                                                    "theme_count": 5}},
            )
        with pytest.raises(ValueError, match="7o3x supports Ladder tournaments only"):
            await tournaments.update_manager_settings(
                created.id, fixture.manager.id, expected_version=settings.settings_version,
                **{**values, "type_key": "classic"},
            )

        # Version pinning: a newer active descriptor version is only picked on an
        # explicit key change; same-key updates keep the pinned version, and a
        # fresh creation fails loudly instead of reinterpreting the registry.
        async with database.transaction() as session:
            version_two = await session.scalar(
                select(GameRulesetVersionRecord).where(
                    GameRulesetVersionRecord.key == FLAT_RULESET_KEY,
                    GameRulesetVersionRecord.version == 2,
                )
            )
            if version_two is None:
                version_two = GameRulesetVersionRecord(
                    key=FLAT_RULESET_KEY, version=2, name="Test only v2", active=True,
                )
                session.add(version_two)
            else:
                version_two.active = True
            await session.flush()
            version_two_id = version_two.id
        settings = await tournaments.update_manager_settings(
            created.id, fixture.manager.id, expected_version=settings.settings_version,
            **{**values, "default_parameters": {**values["default_parameters"],
                                                "correct_target": 5}},
        )
        assert settings.default_parameters["correct_target"] == 5
        async with database.sessions() as session:
            tournament = await session.get(TournamentRecord, created.id)
            assert tournament.game_ruleset_version_id == state.ruleset_id
        token_v2 = await _creation_token(database, tournaments, fixture.manager.id)
        with pytest.raises(LookupError, match="Unsupported game ruleset"):
            await tournaments.create_tournament(
                raw_token=token_v2, **{
                    **create, "slug": f"flat-v2-{secrets.token_hex(6)}",
                },
            )
        async with database.transaction() as session:
            record = await session.get(GameRulesetVersionRecord, version_two_id)
            record.active = False

        settings = await tournaments.finalize_tournament_setup(
            created.id, fixture.manager.id, expected_version=settings.settings_version,
        )
        assert settings.finalized_at is not None
        with pytest.raises(ValueError, match="cannot change after finalization"):
            await tournaments.update_manager_settings(
                created.id, fixture.manager.id, expected_version=settings.settings_version,
                **{**values, "game_ruleset_key": "si",
                   "default_parameters": {"theme_count": 1}},
            )

        # Discovery and listings expose the pinned ruleset identity.
        page = await tournaments.list_visible(
            fixture.players[0].id, ruleset_key=FLAT_RULESET_KEY, limit=100
        )
        item = next(listed for listed in page.items if listed.id == created.id)
        assert item.ruleset_key == FLAT_RULESET_KEY and item.ruleset_version == 1
        assert all(listed.ruleset_key == FLAT_RULESET_KEY for listed in page.items)
        si_page = await tournaments.list_visible(fixture.players[0].id, ruleset_key="si")
        assert all(listed.id != created.id for listed in si_page.items)
        listing = await tournaments.list_public()
        listed = next(
            entry for entry in listing.ongoing + listing.future + listing.past
            if entry.id == created.id
        )
        assert listed.ruleset_key == FLAT_RULESET_KEY
        details = await tournaments.tournament_details(created.id, fixture.players[0].id)
        assert details.tournament.ruleset_key == FLAT_RULESET_KEY
        assert details.default_parameters["correct_target"] == 5
        assert "correct_target" in details.player_mutable_parameters
    finally:
        if state is not None:
            await _deactivate_descriptors(database, state)
        await database.close()


async def test_lobby_settings_strictness_and_whole_packet_metadata(database_url):
    database = Database(database_url)
    try:
        fixture, packets = await flat_fixture(database, player_count=3)
        content = FlatPacket("Projections", tuple(
            Question(f"Question {index}", f"Answer {index}", "") for index in range(5)
        ))
        stored, assignment = await publish_flat(database, fixture, packets, content)
        async with database.transaction() as session:
            policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
                TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
            ))
            policy.default_parameters = SevenOThreeXSettings(
                minimum_players=1, maximum_players=3,
            ).to_dict()
            # A stored grant naming an SI-only field must not make it acceptable.
            policy.player_mutable_parameters = ["theme_count", "correct_target"]
            assignment = await session.get(type(assignment), assignment.id)
            assignment.discoverable_by_members = True
            assignment.playable_by_members = True
        lobbies = InvitationMatchmakingService(
            database, rulesets=RULESETS, content_adapters=ADAPTERS
        )
        creator = fixture.inputs[0]
        lobby = await lobbies.create_lobby(creator, tournament_id=fixture.tournament_id)
        assert isinstance(lobby.settings, SevenOThreeXSettings)
        assert lobby.settings.correct_target == 7 and lobby.settings.incorrect_target == 3

        # Ruleset-owned strictness: an SI-only field is rejected server-side even
        # though the policy mutability list names it; locked fields stay locked.
        with pytest.raises(ValueError, match="Unknown 7o3x setting"):
            await lobbies.set_settings(lobby.id, creator.telegram_user_id, {"theme_count": 5})
        with pytest.raises(PermissionError, match="locks parameter"):
            await lobbies.set_settings(
                lobby.id, creator.telegram_user_id, {"question_values": [10, 20]}
            )
        updated = await lobbies.set_settings(
            lobby.id, creator.telegram_user_id, {"correct_target": 4}
        )
        assert updated.settings.correct_target == 4

        await lobbies.join(lobby.invitation_code, fixture.inputs[1])
        lobby = await lobbies.select_packet(
            lobby.id, creator.telegram_user_id, stored.logical_id
        )
        card = lobby.selected_packets[0]
        assert card.content_schema == FLAT_PACKET_SCHEMA
        assert card.question_count == 5
        assert (card.total_play_unit_count, card.fresh_play_unit_count) == (1, 1)
        assert card.whole_packet_fresh is True

        # One burnt question for one member invalidates the entire packet unit;
        # the real question count metadata stays intact.
        async with database.transaction() as session:
            rows = await identities(session, stored.version_id)
            session.add(PlayerExposureClaimRecord(
                player_id=fixture.players[1].id, claim_namespace="question",
                claim_id=rows[0][0], state="burnt", burnt_at=datetime.now(UTC),
                packet_version_id=stored.version_id,
            ))
        lobby = await lobbies.get(lobby.id)
        card = lobby.selected_packets[0]
        assert (card.total_play_unit_count, card.fresh_play_unit_count) == (1, 0)
        assert card.whole_packet_fresh is False
        assert card.question_count == 5

        # Ongoing lobby cards and tournament packet listings expose the same facts.
        ongoing = await lobbies.ongoing_lobbies(fixture.players[1].id)
        lobby_card = next(card for card in ongoing if UUID(card["id"]) == lobby.id)
        packet_card = lobby_card["selected_packets"][0]
        assert packet_card["content_schema"] == FLAT_PACKET_SCHEMA
        assert packet_card["question_count"] == 5
        assert packet_card["whole_packet_fresh"] is False

        blocks = PacketBlockService(database, rulesets=RULESETS, content_adapters=ADAPTERS)
        listing = await blocks.list_tournament_packets(
            fixture.players[0].id, fixture.tournament_id
        )
        item = next(entry for entry in listing["items"]
                    if UUID(entry["version_id"]) == stored.version_id)
        assert item["content_schema"] == FLAT_PACKET_SCHEMA
        assert item["question_count"] == 5
        assert item["total_play_unit_count"] == 1
        assert item["whole_packet_fresh"] is True
    finally:
        await database.close()


async def record_flat_game(
    database: Database,
    fixture,
    stored,
    assignment,
    *,
    results,
    attempts,
    neutralized=(),
    ineligible=(),
):
    """Insert the rows a settled flat game leaves behind, without running it.

    results: [(player, place, correct, incorrect, outcome, winning_order)]
    attempts: {player_id: {position: final_correct}}
    neutralized: {(player_id, position)} neutralized attempts (count neither way)
    ineligible: {(player_id, position)} historical participation opportunities
        whose current eligibility ended (terminal spectators); they stay
        exposures and are never removed from historical denominators.
    """
    now = datetime.now(UTC)
    async with database.transaction() as session:
        ruleset_version = await session.scalar(
            select(GameRulesetVersionRecord).where(
                GameRulesetVersionRecord.key == FLAT_RULESET_KEY,
                GameRulesetVersionRecord.version == 1,
            )
        )
        tournament = await session.get(TournamentRecord, fixture.tournament_id)
        policy = await session.scalar(
            select(TournamentPolicyVersionRecord)
            .where(TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id)
            .order_by(TournamentPolicyVersionRecord.version.desc())
        )
        game = GameRecord(
            tournament_id=fixture.tournament_id,
            tournament_type_version_id=tournament.type_version_id,
            game_ruleset_version_id=ruleset_version.id,
            tournament_policy_version_id=policy.id,
            host_player_id=fixture.manager.id,
            status="finalized",
            phase="finished",
            completed_at=now,
            finalized_at=now,
            assignment_plan={},
        )
        session.add(game)
        await session.flush()
        session.add(GamePacketVersionRecord(
            game_id=game.id, packet_version_id=stored.version_id,
            assignment_id=assignment.id, selection_order=1,
        ))
        placements = await identities(session, stored.version_id)
        participants = {}
        for seat, (player, place, correct, incorrect, outcome, order) in enumerate(
            results, start=1
        ):
            participant = GameParticipantRecord(
                tournament_id=fixture.tournament_id, game_id=game.id, player_id=player.id,
                seat=seat, rating_sequence=seat, global_game_sequence=seat, joined=True,
                score=Decimal(0), correct_count=correct, incorrect_count=incorrect,
                outcome=outcome, winning_order=order, final_place=place, active=False,
            )
            session.add(participant)
            participants[player.id] = participant
        await session.flush()
        for position, (_, revision_id) in enumerate(placements, start=1):
            round_record = QuestionRoundRecord(
                game_id=game.id, question_revision_id=revision_id, sequence=position,
                source_packet_version_id=stored.version_id, source_position=position,
                status="completed", started_at=now, completed_at=now,
            )
            session.add(round_record)
            await session.flush()
            attempt_number = 0
            for player_id, participant in participants.items():
                buzzed = position in attempts.get(player_id, {})
                session.add(PlayerQuestionStateRecord(
                    round_id=round_record.id, participant_id=participant.id,
                    eligible=(player_id, position) not in ineligible,
                    attempted=buzzed,
                    accepted_buzz_order=1 if buzzed else None,
                ))
                if not buzzed:
                    continue
                attempt_number += 1
                correct = attempts[player_id][position]
                session.add(AnswerAttemptRecord(
                    round_id=round_record.id, participant_id=participant.id,
                    attempt_number=attempt_number, submitted_answer="answer",
                    timed_out=False,
                    original_correct=correct, final_correct=correct,
                    neutralized=(player_id, position) in neutralized,
                    answer_event_sequence=position,
                ))
        for player, place, correct, incorrect, outcome, order in results:
            session.add(GameResultRecord(
                game_id=game.id, player_id=player.id, tournament_id=fixture.tournament_id,
                tournament_policy_version_id=policy.id, place=place, score=Decimal(0),
                correct_count=correct, incorrect_count=incorrect, outcome=outcome,
                winning_order=order, settled_at=now,
            ))
        winner = next(
            (player for player, _, _, _, outcome, _ in results if outcome == "won"), None
        )
        if winner is not None:
            session.add(RulesetRatingRecord(
                ruleset_key=FLAT_RULESET_KEY, player_id=winner.id, rating=Decimal("1040"),
            ))
            session.add(RulesetRatingLedgerRecord(
                ruleset_key=FLAT_RULESET_KEY, tournament_id=fixture.tournament_id,
                game_id=game.id, player_id=winner.id, rating_before=Decimal("1000"),
                delta=Decimal("40"), rating_after=Decimal("1040"),
                confidence_before=Decimal("0.5"), confidence_after=Decimal("0.55"),
                k_factor=Decimal("25"), tournament_weight=Decimal("1"),
                rating_model="time_weighted", reason="pairwise_elo", played_at=now,
            ))
        return game.id


async def test_flat_profile_statistics_separation_and_shared_author_identity(database_url):
    database = Database(database_url)
    try:
        # Flat side: a real published packet plus settled counter-fact rows.
        fixture, packets = await flat_fixture(database, player_count=2)
        content = FlatPacket("Statistics", tuple(
            Question(f"Question {index}", f"Answer {index}", "") for index in range(4)
        ))
        stored, assignment = await publish_flat(database, fixture, packets, content)
        first, second = fixture.players[0], fixture.players[1]
        game_id = await record_flat_game(
            database, fixture, stored, assignment,
            results=[
                (first, Decimal(1), 3, 1, "won", 1),
                (second, Decimal(2), 1, 2, "lost", None),
            ],
            attempts={
                first.id: {1: True, 2: False, 3: True, 4: True},
                second.id: {1: False, 2: True},
            },
            neutralized={(first.id, 2)},
            ineligible={(second.id, 3), (second.id, 4)},
        )

        # SI side: an existing settled SI game for a different player set.
        si_fixture = await build_fixture(database)
        si_first, si_second = si_fixture.members
        si_game_id = await record_game(database, si_fixture, results=[
            (si_first, Decimal(1), Decimal(10)), (si_second, Decimal(2), Decimal(0)),
        ], attempts={si_first.id: {10: True, 20: False}})

        # One shared author identity statistically credited in both rulesets.
        async with database.transaction() as session:
            author = AuthorRecord(display_name="Shared Identity Author")
            session.add(author)
            await session.flush()
            flat_logical = select(QuestionRevisionRecord.question_id).where(
                QuestionRevisionRecord.id.in_(
                    select(FlatPacketQuestionRecord.question_revision_id).where(
                        FlatPacketQuestionRecord.packet_version_id == stored.version_id
                    )
                )
            )
            await session.execute(
                update(LogicalQuestionRecord)
                .where(LogicalQuestionRecord.id.in_(flat_logical))
                .values(statistical_author_id=author.id)
            )
            si_logical = select(QuestionRevisionRecord.question_id).where(
                QuestionRevisionRecord.id.in_(
                    [question[0] for question in si_fixture.questions]
                )
            )
            await session.execute(
                update(LogicalQuestionRecord)
                .where(LogicalQuestionRecord.id.in_(si_logical))
                .values(statistical_author_id=author.id)
            )
            author_id = author.id

        profiles = PlayerProfileService(database)
        flat_profile = await profiles.profile(first.id, first.id, ruleset_key=FLAT_RULESET_KEY)
        assert flat_profile["ruleset_key"] == FLAT_RULESET_KEY
        assert flat_profile["si_question_stats"] is None
        assert flat_profile["si_statistics"] is None
        # Result counter facts drive the flat aggregates; the neutralized attempt
        # is excluded from both counters by the settled result rows.
        assert flat_profile["flat_statistics"] == {
            "games": 1, "won": 1, "lost": 0, "correct": 3, "incorrect": 1,
            "accuracy": 75.0,
        }
        assert flat_profile["rating"]["value"] == 1040.0
        assert [entry["rating"] for entry in flat_profile["rating"]["history"]] == [1040.0]
        assert flat_profile["stats"]["games"] == 1 and flat_profile["stats"]["wins"] == 1
        card = flat_profile["games"][0]
        assert UUID(str(card["game_id"])) == game_id
        top = next(p for p in card["participants"] if p["player_id"] == first.id)
        assert top["correct_count"] == 3 and top["incorrect_count"] == 1
        assert top["outcome"] == "won" and top["winning_order"] == 1
        runner_up = next(p for p in card["participants"] if p["player_id"] == second.id)
        assert runner_up["correct_count"] == 1 and runner_up["outcome"] == "lost"
        assert runner_up["winning_order"] is None

        results_view = await profiles.game_results(first.id, first.id, game_id)
        assert results_view["ruleset"] == {"key": FLAT_RULESET_KEY, "version": 1}
        assert results_view["themes"] == []
        questions = results_view["questions"]
        assert [entry["position"] for entry in questions] == [1, 2, 3, 4]
        first_participant = next(
            value["participant_id"] for value in results_view["participants"]
            if value["player_id"] == first.id
        )
        second_participant = next(
            value["participant_id"] for value in results_view["participants"]
            if value["player_id"] == second.id
        )
        marks = {entry["position"]: entry["answers"] for entry in questions}
        assert marks[1][first_participant] == "correct"
        assert marks[2][first_participant] == "neutralized"
        assert marks[3][first_participant] == "correct"
        assert marks[4][first_participant] == "correct"
        assert marks[1][second_participant] == "incorrect"
        assert marks[2][second_participant] == "correct"
        # A terminal spectator has no buzzing opportunity after finishing.
        assert second_participant not in marks[3]
        assert second_participant not in marks[4]

        # SI profiles keep scalar/SI projections without flat contamination.
        si_profile = await profiles.profile(si_first.id, si_first.id, ruleset_key="si")
        assert si_profile["flat_statistics"] is None
        assert si_profile["si_question_stats"] is not None
        assert [item["key"] for item in si_profile["rulesets"]] == ["si"]
        si_results = await profiles.game_results(si_first.id, si_first.id, si_game_id)
        assert si_results["ruleset"] == {"key": "si", "version": 1}
        assert si_results["questions"] is None
        assert si_results["themes"]
        assert all("correct_count" not in row for row in si_results["participants"])

        # The flat game never feeds the SI player directory or vice versa.
        directory = await profiles.list_players(ruleset_key="si")
        assert all(entry["id"] != str(first.id) for entry in directory["items"])
        flat_directory = await profiles.list_players(ruleset_key=FLAT_RULESET_KEY)
        assert all(entry["id"] != str(si_first.id) for entry in flat_directory["items"])

        # Shared author identity, strictly separated per-ruleset statistics.
        authors = AuthorProfileService(database)
        catalogue = await authors.catalogue()
        assert catalogue["ruleset_key"] == "si"
        si_card = next(item for item in catalogue["items"] if item["id"] == author_id)
        assert si_card["question_count"] == len(si_fixture.questions)
        flat_catalogue = await authors.catalogue(FLAT_RULESET_KEY)
        flat_card = next(item for item in flat_catalogue["items"] if item["id"] == author_id)
        assert flat_card["question_count"] == 4
        assert {item["key"] for item in flat_catalogue["rulesets"]} >= {"si", FLAT_RULESET_KEY}
        with pytest.raises(ValueError, match="Unknown ruleset"):
            await authors.catalogue("chess")

        flat_author = await authors.profile(author_id, FLAT_RULESET_KEY)
        assert flat_author["ruleset_key"] == FLAT_RULESET_KEY
        assert flat_author["by_value"] == []
        statistics = flat_author["statistics"]
        assert statistics["presentations"] == 4
        # Terminal spectators keep their historical participation opportunities.
        assert statistics["exposures"] == 8
        assert statistics["buzzes"] == 6
        assert statistics["attempts"] == 5
        assert statistics["correct"] == 4
        assert statistics["accuracy"] == 80.0
        assert statistics["solved"] == 4
        si_author = await authors.profile(author_id, "si")
        assert si_author["by_value"]
        assert si_author["statistics"]["attempts"] == 2
        assert si_author["statistics"]["correct"] == 1

        # Tournament profile exposes counter pairs for flat ladder games and
        # keeps SI participant rows scalar.
        tournament_profiles = TournamentProfileService(database)
        profile = await tournament_profiles.profile(first.id, fixture.tournament_id)
        assert profile["ruleset_key"] == FLAT_RULESET_KEY
        games = profile["games"]["items"]
        assert len(games) == 1
        leader = next(
            row for row in games[0]["participants"] if row["player_id"] == str(first.id)
        )
        assert leader["correct_count"] == 3 and leader["incorrect_count"] == 1
        assert leader["outcome"] == "won" and leader["winning_order"] == 1
        si_tournament_profile = await tournament_profiles.profile(
            si_first.id, si_fixture.tournament.id
        )
        assert si_tournament_profile["ruleset_key"] == "si"
        si_row = si_tournament_profile["games"]["items"][0]["participants"][0]
        assert "correct_count" not in si_row
    finally:
        await database.close()
