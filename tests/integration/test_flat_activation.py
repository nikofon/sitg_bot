"""Activated 7o3x composition: real default registries plus registered descriptors.

Unlike the sibling flat suites, nothing here injects registries or descriptor rows:
every service is constructed exactly like production (``Service(database)``), so the
tests prove the single composition owner (``sitg_bot.registries``) and migration
``0025_register_7o3x_descriptors`` jointly enable the Ladder ruleset while Classic
stays SI-only.
"""

import secrets
from decimal import Decimal

import pytest
from sqlalchemy import func, select, update
from test_flat_packets import flat_fixture, publish_flat
from test_flat_projections import _creation_token
from test_lobby_architecture import database_url as database_url
from test_lobby_architecture import tournament_fixture
from test_telegram_gameplay_integration import act, progress_until

from sitg_bot.application.contracts import (
    ActionCode,
    GatewayRequest,
    RequestMetadata,
    TournamentCreationOptionsOperation,
)
from sitg_bot.application.gateway import ApplicationGateway, ApplicationPrincipal
from sitg_bot.domain.game_rulesets import GameRulesetRegistry
from sitg_bot.domain.packet import FlatPacket, Question
from sitg_bot.domain.seven_o_three_x import SevenOThreeXRuleset
from sitg_bot.domain.seven_o_three_x_settings import SevenOThreeXSettings
from sitg_bot.registries import DEFAULT_CONTENT_ADAPTERS, DEFAULT_RULESETS
from sitg_bot.services.matchmaking import InvitationMatchmakingService
from sitg_bot.services.packet_notifications import PacketAvailabilityService
from sitg_bot.services.packets import PacketAdminService
from sitg_bot.services.persistent_game import PersistentGameService
from sitg_bot.services.ruleset_content import RulesetContentRegistry
from sitg_bot.services.telegram_game import TelegramGameService
from sitg_bot.services.tournaments import TournamentService
from sitg_bot.storage.database import Database
from sitg_bot.storage.models import (
    GameResultRecord,
    GameRulesetVersionRecord,
    GameThemeRecord,
    PlayerExposureClaimRecord,
    PregameLobbyRecord,
    QuestionRoundRecord,
    RulesetRatingLedgerRecord,
    TournamentPolicyVersionRecord,
    TournamentTypeVersionRecord,
)

pytestmark = pytest.mark.integration

FLAT_RULESET_KEY = "7o3x"
SI_ONLY_PARAMETERS = ("question_values", "minus_multiplier", "theme_count")


async def test_default_registries_and_registered_descriptors_activate_flat_ladder(database_url):
    database = Database(database_url)
    try:
        # The composition owner registers both shipped rulesets exactly once.
        assert isinstance(DEFAULT_RULESETS, GameRulesetRegistry)
        assert isinstance(DEFAULT_CONTENT_ADAPTERS, RulesetContentRegistry)
        assert isinstance(DEFAULT_RULESETS.get(FLAT_RULESET_KEY, 1), SevenOThreeXRuleset)
        assert DEFAULT_CONTENT_ADAPTERS.get(FLAT_RULESET_KEY, 1).key == FLAT_RULESET_KEY
        # SI keeps its existing scalar runtime untouched.
        assert DEFAULT_RULESETS.get("si", 1).key == "si"
        assert DEFAULT_CONTENT_ADAPTERS.get("si", 1).key == "si"

        async with database.sessions() as session:
            ruleset = await session.scalar(
                select(GameRulesetVersionRecord).where(
                    GameRulesetVersionRecord.key == FLAT_RULESET_KEY,
                    GameRulesetVersionRecord.version == 1,
                )
            )
            assert ruleset is not None and ruleset.active
            assert ruleset.name == "7o3x"  # exact display name
            ladder_v2 = await session.scalar(
                select(TournamentTypeVersionRecord).where(
                    TournamentTypeVersionRecord.key == "ladder",
                    TournamentTypeVersionRecord.version == 2,
                )
            )
            assert ladder_v2 is not None and ladder_v2.active
            assert ladder_v2.rules["compatible_rulesets"] == ["si", FLAT_RULESET_KEY]
            classic_v1 = await session.scalar(
                select(TournamentTypeVersionRecord).where(
                    TournamentTypeVersionRecord.key == "classic",
                    TournamentTypeVersionRecord.version == 1,
                )
            )
            assert classic_v1.rules["compatible_rulesets"] == ["si"]

        # Default-constructed service: latest compatible descriptors are advertised.
        tournaments = TournamentService(database)
        options = {option["key"]: option for option in await tournaments.creation_options()}
        assert FLAT_RULESET_KEY in options["ladder"]["rulesets"]
        assert "si" in options["ladder"]["rulesets"]
        assert options["classic"]["rulesets"] == ("si",)
    finally:
        await database.close()


async def test_creation_finalization_and_si_switching_on_default_registries(database_url):
    database = Database(database_url)
    try:
        fixture = await tournament_fixture(database, player_count=1)
        tournaments = TournamentService(database)
        token = await _creation_token(database, tournaments, fixture.manager.id)
        suffix = secrets.token_hex(6)

        # Ladder-only, enforced twice: the production Classic descriptor never
        # advertises 7o3x, so creation is rejected at the descriptor check.
        with pytest.raises(ValueError, match="Tournament type is incompatible"):
            await tournaments.create_tournament(
                raw_token=token, creator_id=fixture.manager.id, name="Flat classic",
                slug=f"activation-classic-{suffix}", type_key="classic",
                game_ruleset_key=FLAT_RULESET_KEY, visibility="public",
            )
        # SI-only parameters never reach flat storage.
        with pytest.raises(ValueError, match="Unknown 7o3x setting"):
            await tournaments.create_tournament(
                raw_token=token, creator_id=fixture.manager.id, name="Flat ladder",
                slug=f"activation-flat-{suffix}", type_key="ladder",
                game_ruleset_key=FLAT_RULESET_KEY, visibility="public",
                default_parameters={"theme_count": 5},
            )

        created = await tournaments.create_tournament(
            raw_token=token, creator_id=fixture.manager.id, name="Flat ladder",
            slug=f"activation-flat-{suffix}", type_key="ladder",
            game_ruleset_key=FLAT_RULESET_KEY, visibility="public",
            player_mutable_parameters={"correct_target"},
        )
        assert created.ruleset_key == FLAT_RULESET_KEY and created.ruleset_version == 1
        settings = await tournaments.manager_settings(created.id, fixture.manager.id)
        # Exact product defaults and the strict flat descriptor set.
        assert settings.default_parameters == SevenOThreeXSettings().to_dict()
        assert settings.default_parameters["correct_target"] == 7
        assert settings.default_parameters["incorrect_target"] == 3
        descriptor_names = {item.name for item in settings.setting_descriptors}
        assert descriptor_names == set(SevenOThreeXSettings.__dataclass_fields__)
        assert not descriptor_names.intersection(SI_ONLY_PARAMETERS)
        targets = {item.name: item for item in settings.setting_descriptors}
        assert targets["correct_target"].value_type == "integer"

        finalized = await tournaments.finalize_tournament_setup(
            created.id, fixture.manager.id, expected_version=settings.settings_version,
        )
        assert finalized.finalized_at is not None

        # Existing SI Classic creation is unchanged and keeps its SI descriptor.
        token = await _creation_token(database, tournaments, fixture.manager.id)
        classic = await tournaments.create_tournament(
            raw_token=token, creator_id=fixture.manager.id, name="Classic cup",
            slug=f"activation-classic-ok-{suffix}", type_key="classic",
            game_ruleset_key="si", visibility="public",
        )
        assert classic.ruleset_key == "si" and classic.ruleset_version == 1

        # Unfinalized SI Ladder setup switches to 7o3x and back; submitting the new
        # ruleset key with empty parameters applies that ruleset's own defaults
        # (the web save path), never stale SI names.
        si_ladder = await tournaments.create_tournament(
            raw_token=await _creation_token(database, tournaments, fixture.manager.id),
            creator_id=fixture.manager.id, name="SI ladder",
            slug=f"activation-si-{suffix}", type_key="ladder",
            game_ruleset_key="si", visibility="public",
        )
        si_settings = await tournaments.manager_settings(si_ladder.id, fixture.manager.id)
        si_values = dict(
            name=si_ladder.name, slug=si_ladder.slug, type_key="ladder",
            game_ruleset_key="si", visibility="public", language="und",
            payment_type="free", pricing_plans=[], registration_open=False,
            registration_starts_at=None, registration_ends_at=None, starts_at=None,
            planned_ends_at=None, author_names=(),
            default_parameters=dict(si_settings.default_parameters),
            player_mutable_parameters=set(si_settings.player_mutable_parameters),
            policies=dict(si_settings.policies),
        )
        switched = await tournaments.update_manager_settings(
            si_ladder.id, fixture.manager.id,
            expected_version=si_settings.settings_version,
            **{**si_values, "game_ruleset_key": FLAT_RULESET_KEY,
               "default_parameters": {}, "player_mutable_parameters": set()},
        )
        assert switched.default_parameters == SevenOThreeXSettings().to_dict()
        assert {item.name for item in switched.setting_descriptors} == set(
            SevenOThreeXSettings.__dataclass_fields__
        )
        back = await tournaments.update_manager_settings(
            si_ladder.id, fixture.manager.id,
            expected_version=switched.settings_version,
            **{**si_values, "game_ruleset_key": "si",
               "default_parameters": {}, "player_mutable_parameters": set()},
        )
        assert "theme_count" in {item.name for item in back.setting_descriptors}
    finally:
        await database.close()


async def test_gateway_composition_wires_activated_registries(database_url):
    database = Database(database_url)
    try:
        fixture = await tournament_fixture(database, player_count=1)
        gateway = ApplicationGateway(database)
        # Default construction routes every consumer through the composition owner.
        assert gateway.tournaments.rulesets is DEFAULT_RULESETS
        assert gateway.telegram_games.rulesets is DEFAULT_RULESETS
        assert gateway.telegram_games.content_adapters is DEFAULT_CONTENT_ADAPTERS
        assert gateway.packet_blocks.content_adapters is DEFAULT_CONTENT_ADAPTERS
        assert gateway.library.content_adapters is DEFAULT_CONTENT_ADAPTERS
        assert gateway.matchmaking.rulesets is DEFAULT_RULESETS

        # Authenticated protocol roundtrip through the real gateway.
        request = GatewayRequest(
            metadata=RequestMetadata(
                channel="mini_app", client_name="activation-test", client_version="1.2.3",
            ),
            operation=TournamentCreationOptionsOperation(
                action=ActionCode.TOURNAMENT_CREATION_OPTIONS
            ),
        )
        response = await gateway.execute(
            ApplicationPrincipal(telegram_user_id=fixture.inputs[0].telegram_user_id), request,
        )
        assert response.ok
        types = {entry["key"]: entry for entry in response.data["types"]}
        assert FLAT_RULESET_KEY in types["ladder"]["rulesets"]
        assert types["classic"]["rulesets"] == ["si"]
    finally:
        await database.close()


async def test_notification_reconciliation_runs_with_activated_defaults(database_url):
    database = Database(database_url)
    try:
        # The shared database retains generated flat tournaments from earlier batches;
        # with activated defaults the durable reconciliation parses their pinned
        # rulesets instead of raising LookupError (the pre-activation failure mode).
        await PacketAvailabilityService(database).reconcile()
    finally:
        await database.close()


async def test_flat_packet_lifecycle_runs_entirely_on_default_registries(database_url, monkeypatch):
    database = Database(database_url)
    try:
        fixture, _ = await flat_fixture(database, player_count=3)
        packets = PacketAdminService(database)
        content = FlatPacket(
            "Activation packet",
            tuple(Question(f"Question {i}", f"Answer {i}", "") for i in range(4)),
        )
        stored, assignment = await publish_flat(database, fixture, packets, content)
        async with database.transaction() as session:
            policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
                TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
            ))
            policy.default_parameters = SevenOThreeXSettings(
                minimum_players=1, maximum_players=3, correct_target=2, incorrect_target=1,
                ready_delay=0, message_delay=0, question_token_delay=0,
                between_questions_delay=0,
            ).to_dict()
            assignment = await session.get(type(assignment), assignment.id)
            assignment.playable_by_members = True
        lobbies = InvitationMatchmakingService(database)
        games = PersistentGameService(database)
        first, second, third = fixture.inputs

        lobby = await lobbies.create_lobby(first, tournament_id=fixture.tournament_id)
        for player in fixture.inputs[1:]:
            await lobbies.join(lobby.invitation_code, player)
        await lobbies.select_packet(lobby.id, first.telegram_user_id, stored.logical_id)
        for player in fixture.inputs:
            await lobbies.set_ready(lobby.id, player.telegram_user_id)

        # Failed start rolls back every execution fact and burn atomically.
        original = PersistentGameService._event

        async def fail(session, game_id, kind, payload):
            if kind == "game_created":
                raise RuntimeError("deliberate assignment failure")
            return await original(session, game_id, kind, payload)

        monkeypatch.setattr(PersistentGameService, "_event", staticmethod(fail))
        with pytest.raises(RuntimeError, match="deliberate"):
            await lobbies.start(lobby.id, first.telegram_user_id)
        async with database.sessions() as session:
            assert await session.scalar(select(func.count()).select_from(
                PlayerExposureClaimRecord,
            ).where(PlayerExposureClaimRecord.player_id.in_(
                [p.id for p in fixture.players]))) == 0
        monkeypatch.setattr(PersistentGameService, "_event", staticmethod(original))

        # Successful start on the same lobby: whole packet materializes in order and
        # every question burns for every participant.
        snapshot = (await lobbies.start(lobby.id, first.telegram_user_id)).game
        game_id = snapshot.id
        assert snapshot.game_ruleset == FLAT_RULESET_KEY
        assert isinstance(snapshot.settings, SevenOThreeXSettings)
        async with database.sessions() as session:
            rounds = list(await session.scalars(select(QuestionRoundRecord).where(
                QuestionRoundRecord.game_id == game_id,
            ).order_by(QuestionRoundRecord.sequence)))
            assert [r.source_position for r in rounds] == [1, 2, 3, 4]
            assert await session.scalar(select(func.count()).select_from(GameThemeRecord).where(
                GameThemeRecord.game_id == game_id,
            )) == 0
            claims = list(await session.scalars(select(PlayerExposureClaimRecord).where(
                PlayerExposureClaimRecord.game_id == game_id,
            )))
            assert len(claims) == 12
            assert all(c.state == "burnt" and c.burnt_at for c in claims)

        # Native delivery on the default TelegramGameService: flat view contract.
        service = TelegramGameService(database)
        for player in fixture.inputs:
            await games.join(game_id, player.telegram_user_id)
        view = await progress_until(
            database, game_id, first, lambda v: "buzz" in v["actions"]
        )
        assert view["ruleset"] == FLAT_RULESET_KEY
        assert view["targets"] == {"correct": 2, "incorrect": 1}
        assert view["question_total"] == 4
        assert view["question"]["value"] is None
        assert view["themes"] == [] and "themes" not in view["actions"]

        # The winner reaches the correct target, then keeps spectating without buzz.
        round_id = view["question"]["round_id"]
        assert (await act(service, first, game_id, "buzz", round_id=round_id))["accepted"]
        await act(service, first, game_id, "answer", round_id=round_id, text="Answer 0")
        second_question = await progress_until(
            database, game_id, first,
            lambda v: v["question"] and v["question"]["sequence"] == 2
            and "buzz" in v["actions"],
        )
        round_id = second_question["question"]["round_id"]
        await act(service, first, game_id, "buzz", round_id=round_id)
        await act(service, first, game_id, "answer", round_id=round_id, text="Answer 1")
        won = await progress_until(
            database, game_id, first, lambda v: v["participants"][0]["outcome"] == "won",
        )
        assert won["participants"][0]["active"]  # spectating participant, never removed
        assert won["participants"][0]["score"] == {"correct": 2, "incorrect": 0}
        assert "buzz" not in won["actions"]

        live = await progress_until(
            database, game_id, second,
            lambda v: v["question"] and v["question"]["sequence"] == 3
            and v["phase"] == "question",
        )
        round_id = live["question"]["round_id"]
        denied = await act(service, first, game_id, "buzz", round_id=round_id)
        assert denied == {"accepted": False, "reason": "outcome_won"}
        await act(service, second, game_id, "buzz", round_id=round_id)
        await act(service, second, game_id, "answer", round_id=round_id, text="wrong answer")
        lost = await service.view(second.telegram_user_id, game_id)
        assert lost["participants"][1]["outcome"] == "lost"
        denied = await act(service, second, game_id, "buzz", round_id=round_id)
        assert denied == {"accepted": False, "reason": "outcome_lost"}

        # Approved appeal corrects counters, restores eligibility, neutralizes the
        # attempt — without replaying any question.
        window = await progress_until(
            database, game_id, second, lambda v: "appeal" in v["actions"]
        )
        target = window["appeal_targets"][0]
        await act(
            service, second, game_id, "appeal",
            round_id=window["question"]["round_id"], target_id=target["id"],
        )
        voting = await service.view(second.telegram_user_id, game_id)
        appeal_id = voting["appeal"]["id"]
        await act(service, second, game_id, "vote", appeal_id=appeal_id, approve=True)
        await act(service, first, game_id, "vote", appeal_id=appeal_id, approve=True)
        corrected = await service.view(second.telegram_user_id, game_id)
        assert corrected["participants"][1]["outcome"] is None
        assert corrected["participants"][1]["score"] == {"correct": 1, "incorrect": 0}
        restored = await progress_until(
            database, game_id, second, lambda v: "buzz" in v["actions"]
        )
        assert (
            await act(
                service, second, game_id, "buzz",
                round_id=restored["question"]["round_id"],
            )
        )["accepted"]
        await act(
            service, second, game_id, "answer",
            round_id=restored["question"]["round_id"], text="wrong again",
        )

        # All-terminal remainder: ordinary progression continues to finalization.
        snapshot = await games.recover(game_id)
        for _ in range(40):
            if snapshot.status == "finalized":
                break
            deadline = snapshot.progression_deadline or snapshot.buzz_deadline
            assert deadline is not None
            snapshot = (await games.progress_due(game_id, now=deadline)).snapshot
        assert snapshot.status == "finalized"
        assert snapshot.participants[0].outcome == "won"
        assert snapshot.participants[0].place == Decimal(1)
        # A never-answered participant keeps the honest counter pair: no fabricated
        # spectating fact, and the legacy scalar stays zero (not a performance score).
        third_result = snapshot.participants[2]
        assert third_result.outcome is None
        assert third_result.score == {"correct": 0, "incorrect": 0}

        async with database.sessions() as session:
            results = {
                r.player_id: r for r in await session.scalars(
                    select(GameResultRecord).where(GameResultRecord.game_id == game_id)
                )
            }
            assert results[fixture.players[0].id].correct_count == 2
            assert results[fixture.players[0].id].incorrect_count == 0
            assert results[fixture.players[0].id].winning_order is not None
            assert results[fixture.players[1].id].winning_order is None
            assert results[fixture.players[2].id].score == 0  # legacy scalar, not a fact
            assert set(await session.scalars(select(RulesetRatingLedgerRecord.ruleset_key).where(
                RulesetRatingLedgerRecord.game_id == game_id,
            ))) == {FLAT_RULESET_KEY}
    finally:
        # Never leave searching lobbies behind: match_searching() sweeps the whole
        # shared database and stale search flags break unrelated hybrid-search tests.
        async with database.transaction() as session:
            await session.execute(
                update(PregameLobbyRecord)
                .where(
                    PregameLobbyRecord.searching.is_(True),
                    PregameLobbyRecord.tournament_id == fixture.tournament_id,
                )
                .values(searching=False, search_started_at=None)
            )
        await database.close()
