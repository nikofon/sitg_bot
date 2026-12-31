"""Run explicitly with TEST_DATABASE_URL; no Telegram credentials are needed."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from test_flat_packets import ADAPTERS as FLAT_ADAPTERS
from test_flat_packets import RULESETS as FLAT_RULESETS
from test_flat_packets import flat_fixture, publish_flat
from test_lobby_architecture import database_url as database_url
from test_lobby_architecture import packet as architecture_packet
from test_lobby_architecture import tournament_fixture

from sitg_bot.application.contracts import ActionCode, GameActOperation
from sitg_bot.domain.game_deadlines import (
    FINISHED_GAME_CLOSURE_TIMEOUT,
    PAUSED_GAME_INACTIVITY_TIMEOUT,
)
from sitg_bot.domain.game_settings import GameSettings
from sitg_bot.domain.packet import FlatPacket, Question
from sitg_bot.domain.seven_o_three_x_settings import SevenOThreeXSettings
from sitg_bot.services.matchmaking import InvitationMatchmakingService
from sitg_bot.services.navigation import TelegramNavigationService
from sitg_bot.services.persistent_game import PersistentGameService
from sitg_bot.services.reliable_delivery import DurableJobQueue
from sitg_bot.services.reliable_scheduling import AutomaticJobScheduler
from sitg_bot.services.telegram_game import TelegramGameService
from sitg_bot.services.trust import TrustService
from sitg_bot.storage.database import Database
from sitg_bot.storage.models import (
    AnswerAttemptRecord,
    AppealRecord,
    DurableJobRecord,
    GameEventRecord,
    GameObserverRecord,
    GameRecord,
    GameResultRecord,
    GameThemeRecord,
    OutboxEventRecord,
    PacketVersionRecord,
    PlayerExposureClaimRecord,
    PlayerRecord,
    QuestionRoundRecord,
    RatingLedgerRecord,
    RulesetRatingLedgerRecord,
    ScoreLedgerRecord,
    SIPlayerQuestionSuspicionMetricRecord,
    TelegramGameViewRecord,
    ThemeRevisionRecord,
    TournamentMembershipRecord,
    TournamentPolicyVersionRecord,
)

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("via_lobby", [True, False])
async def test_zero_point_gameplay_timeout_appeal_and_recovery(
    database_url, monkeypatch, via_lobby,
):
    original = architecture_packet()
    packet = replace(original, themes=(replace(
        original.themes[0],
        questions=(Question("Warmup question", "warmup", "Explanation", 0),
                   *original.themes[0].questions),
    ),))
    monkeypatch.setattr("test_lobby_architecture.packet", lambda: packet)
    database = Database(database_url)
    try:
        fixture = await tournament_fixture(database, player_count=3)
        async with database.transaction() as session:
            policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
                TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
            ))
            policy.default_parameters = {**policy.default_parameters, "minus_multiplier": 0.25}
            version_id = await session.scalar(select(PacketVersionRecord.id).where(
                PacketVersionRecord.packet_id == fixture.packet_id,
            ))
        if via_lobby:
            matchmaking = InvitationMatchmakingService(database)
            lobby = await matchmaking.create_lobby(
                fixture.inputs[0], tournament_id=fixture.tournament_id, max_players=3,
            )
            for player in fixture.inputs[1:]:
                await matchmaking.join(lobby.invitation_code, player)
            await matchmaking.select_packet(
                lobby.id, fixture.inputs[0].telegram_user_id, fixture.packet_id,
            )
            for player in fixture.inputs:
                await matchmaking.set_ready(lobby.id, player.telegram_user_id)
            result = await matchmaking.start(lobby.id, fixture.inputs[0].telegram_user_id)
            game_id = result.game.id
        else:
            game = await PersistentGameService(database).create_game(
                version_id, list(fixture.inputs), tournament_id=fixture.tournament_id,
            )
            game_id = game.id
        service = TelegramGameService(database)
        first, second, third = fixture.inputs
        for player in fixture.inputs:
            await act(service, player, game_id, "join")
        view = await progress_until(database, game_id, first, lambda v: "buzz" in v["actions"])
        assert view["question"]["value"] == 0
        round_id = view["question"]["round_id"]
        await act(service, first, game_id, "buzz", round_id=round_id)
        await act(service, first, game_id, "answer", round_id=round_id, text="wrong")
        await act(service, second, game_id, "buzz", round_id=round_id)
        await progress_until(database, game_id, third, lambda v: "buzz" in v["actions"])
        await act(service, third, game_id, "buzz", round_id=round_id)
        await act(service, third, game_id, "answer", round_id=round_id, text="warmup")
        view = await service.view(first.telegram_user_id, game_id)
        assert all(p["score"] == p["correct_points"] == 0 for p in view["participants"])
        target = next(a for a in view["appeal_targets"]
                      if a["player_id"] == str(fixture.players[0].id))
        await act(service, first, game_id, "appeal", round_id=round_id, target_id=target["id"])
        view = await service.view(first.telegram_user_id, game_id)
        for player in (first, second):
            await act(
                service, player, game_id, "vote", appeal_id=view["appeal"]["id"], approve=True,
            )
        # Restart on the next regular question; its value and scoring are unchanged.
        service = TelegramGameService(database)
        view = await progress_until(database, game_id, third, lambda v: "buzz" in v["actions"])
        assert view["question"]["value"] == 10
        await act(service, third, game_id, "buzz", round_id=view["question"]["round_id"])
        await act(service, third, game_id, "answer",
                  round_id=view["question"]["round_id"], text="answer 10")
        final = await progress_until(database, game_id, first, lambda v: v["status"] == "finalized")
        players = {p["id"]: p for p in final["participants"]}
        for player in fixture.players[:2]:
            assert players[str(player.id)]["score"] == 0
            assert players[str(player.id)]["place"] == 2.5
        assert players[str(fixture.players[2].id)]["score"] == 10
        async with database.sessions() as session:
            attempts = list(await session.scalars(select(AnswerAttemptRecord).where(
                AnswerAttemptRecord.round_id == round_id,
            ).order_by(AnswerAttemptRecord.attempt_number)))
            assert [a.final_correct for a in attempts] == [True, False, False]
            assert attempts[1].timed_out
            deltas = list(await session.scalars(select(ScoreLedgerRecord.delta).where(
                ScoreLedgerRecord.round_id == round_id,
            )))
            assert deltas and all(delta == 0 for delta in deltas)
        async with database.transaction() as session:
            game = await session.get(GameRecord, game_id)
            await TrustService(database)._materialize_si_game(session, game)
        async with database.sessions() as session:
            metrics = list(await session.scalars(
                select(SIPlayerQuestionSuspicionMetricRecord).where(
                    SIPlayerQuestionSuspicionMetricRecord.round_id == round_id,
                ),
            ))
            assert len(metrics) == 3
            assert all(metric.question_value == 0 for metric in metrics)
    finally:
        await database.close()


async def test_quit_notifies_remaining_players_once(database_url):
    database = Database(database_url)
    try:
        fixture, game_id = await assigned_game(database, 3)
        service = TelegramGameService(database)
        first, second, third = fixture.inputs
        for player in fixture.inputs:
            await act(service, player, game_id, "join")
        with pytest.raises(ValueError, match="must be abandoned"):
            await act(service, first, game_id, "quit")
        await progress_until(
            database, game_id, first, lambda v: v["status"] in {"completed", "finalized"},
        )
        await act(service, first, game_id, "quit")
        with pytest.raises(PermissionError, match="has been left"):
            await act(service, first, game_id, "quit")
        restarted = TelegramGameService(database)
        assert (await restarted.delivery(first.telegram_user_id, game_id))["skip"]
        for player in (second, third):
            delivered = await restarted.delivery(player.telegram_user_id, game_id)
            departures = [event for event in delivered["events"] if event["kind"] == "player_quit"]
            assert len(departures) == 1
            departure = departures[0]
            assert departure["parameters"]["name"] == fixture.players[0].public_nickname
            assert departure["parameters"]["mine"] is False
            await restarted.record_delivery(
                player.telegram_user_id, game_id, sequence=departure["sequence"],
            )
            assert not (await restarted.delivery(player.telegram_user_id, game_id))["events"]
        async with database.sessions() as session:
            notices = list(await session.scalars(select(OutboxEventRecord).where(
                OutboxEventRecord.aggregate_id == game_id,
                OutboxEventRecord.topic == "game.event",
                OutboxEventRecord.aggregate_sequence == departure["sequence"],
            )))
        assert {event.payload["recipient_telegram_user_id"] for event in notices} >= {
            second.telegram_user_id, third.telegram_user_id,
        }
        await act(service, second, game_id, "quit")
        assert (await restarted.delivery(first.telegram_user_id, game_id))["skip"]
        departures = (await restarted.delivery(third.telegram_user_id, game_id))["events"]
        assert len(departures) == 1 and departures[0]["kind"] == "player_quit"
        assert departures[0]["parameters"]["name"] == fixture.players[1].public_nickname
    finally:
        await database.close()


async def test_finished_games_close_automatically_after_timeout(database_url):
    database = Database(database_url)
    try:
        fixture, game_id = await assigned_game(database, 3)
        service = TelegramGameService(database)
        for player in fixture.inputs:
            await act(service, player, game_id, "join")
        await service.observe(fixture.manager.telegram_user_id, game_id)
        await progress_until(
            database, game_id, fixture.inputs[0],
            lambda v: v["status"] in {"completed", "finalized"},
        )
        assert not (await service.delivery(
            fixture.inputs[1].telegram_user_id, game_id
        ))["skip"]
        assert await service.close_finished_games() == ()
        await act(service, fixture.inputs[0], game_id, "quit")
        async with database.transaction() as session:
            game = await session.get(GameRecord, game_id, with_for_update=True)
            stale = datetime.now(UTC) - FINISHED_GAME_CLOSURE_TIMEOUT - timedelta(minutes=1)
            for field in ("completed_at", "finalized_at"):
                if getattr(game, field) is not None:
                    setattr(game, field, stale)
        restarted = TelegramGameService(database)
        assert await restarted.close_finished_games() == (game_id,)
        assert await restarted.close_finished_games() == ()
        for player in fixture.inputs:
            assert (await restarted.delivery(player.telegram_user_id, game_id))["skip"]
        with pytest.raises(PermissionError, match="has been left"):
            await act(restarted, fixture.inputs[1], game_id, "quit")
        async with database.sessions() as session:
            views = list(await session.scalars(select(TelegramGameViewRecord).where(
                TelegramGameViewRecord.game_id == game_id,
            )))
            assert views and all(view.dismissed_at is not None for view in views)
            cleanups = list(await session.scalars(select(OutboxEventRecord).where(
                OutboxEventRecord.aggregate_id == game_id,
                OutboxEventRecord.topic == "telegram.game.cleanup",
            )))
            assert {event.payload["recipient_telegram_user_id"] for event in cleanups} == {
                player.telegram_user_id for player in (*fixture.inputs, fixture.manager)
            }
            observers = list(await session.scalars(select(GameObserverRecord).where(
                GameObserverRecord.game_id == game_id,
            )))
            assert observers and all(not observer.active for observer in observers)
            closed_event = await session.scalar(select(GameEventRecord).where(
                GameEventRecord.game_id == game_id,
                GameEventRecord.kind == "game_closed",
            ))
            assert closed_event is not None
            assert closed_event.payload["reason"] == "closure_timeout"
    finally:
        await database.close()


async def test_abandon_dismisses_only_leaving_players_and_survives_restart(database_url):
    database = Database(database_url)
    try:
        fixture, game_id = await assigned_game(database, 2)
        service = TelegramGameService(database)
        for player in fixture.inputs:
            await act(service, player, game_id, "join")
        await progress_until(database, game_id, fixture.inputs[0], lambda v: "buzz" in v["actions"])
        await service.record_delivery(
            fixture.inputs[0].telegram_user_id, game_id, key="question", value={"ids": [321]}
        )
        await act(service, fixture.inputs[0], game_id, "abandon")
        restarted = TelegramGameService(database)
        assert (await restarted.delivery(fixture.inputs[0].telegram_user_id, game_id))["skip"]
        remaining = await restarted.delivery(fixture.inputs[1].telegram_user_id, game_id)
        assert not remaining["skip"]
        departure = next(e for e in remaining["events"] if e["kind"] == "player_abandoned")
        assert departure["parameters"]["name"] == fixture.players[0].public_nickname
        assert departure["parameters"]["mine"] is False
        with pytest.raises(LookupError):
            await restarted.view(fixture.inputs[0].telegram_user_id)
        with pytest.raises(PermissionError):
            await act(restarted, fixture.inputs[0], game_id, "buzz")
        async with database.sessions() as session:
            assert (
                await TelegramNavigationService._active_game(session, fixture.players[0].id) is None
            )
            assert (
                await TelegramNavigationService._active_game(session, fixture.players[1].id)
                is not None
            )
        # Explicit reconnection uses join and starts a fresh presentation ledger.
        reconnect = await restarted.view(fixture.inputs[0].telegram_user_id, reconnect=True)
        assert reconnect["id"] == str(game_id)
        assert (await act(restarted, fixture.inputs[0], game_id, "join"))["accepted"]
        assert await restarted.presentation(fixture.inputs[0].telegram_user_id, game_id) == {
            "messages": {}, "dismissed": False
        }
        await act(restarted, fixture.inputs[0], game_id, "abandon")
        # Finishing the old game must not pull an abandoned player back into it.
        await progress_until(
            database, game_id, fixture.inputs[1], lambda v: v["status"] == "finalized"
        )
        with pytest.raises(LookupError):
            await restarted.view(fixture.inputs[0].telegram_user_id)
        with pytest.raises(PermissionError):
            await act(
                restarted,
                fixture.inputs[0],
                game_id,
                "reputation",
                target_id=fixture.players[1].id,
                approve=True,
            )
    finally:
        await database.close()


async def test_early_departure_delivery_names_player(database_url):
    database = Database(database_url)
    try:
        fixture, game_id = await assigned_game(database, 2)
        service = TelegramGameService(database)
        assert (await act(service, fixture.inputs[0], game_id, "abandon"))["accepted"]
        delivery = await service.delivery(fixture.inputs[1].telegram_user_id, game_id)
        assert not delivery["skip"]
        event = next(e for e in delivery["events"] if e["kind"] == "game_cancelled")
        assert event["parameters"]["reason"] == "player_abandoned_before_theme_reveal"
        assert event["parameters"]["name"] == fixture.players[0].public_nickname
        assert event["parameters"]["mine"] is False
        assert (await service.delivery(fixture.inputs[0].telegram_user_id, game_id))["skip"]
    finally:
        await database.close()


async def assigned_game(database, count, *, escalation=False):
    fixture = await tournament_fixture(database, player_count=count)
    if escalation:
        async with database.transaction() as session:
            policy = await session.scalar(
                select(TournamentPolicyVersionRecord).where(
                    TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id
                )
            )
            policy.policies = {**policy.policies, "appeal_escalation_enabled": True}
    matchmaking = InvitationMatchmakingService(database)
    lobby = await matchmaking.create_lobby(
        fixture.inputs[0], tournament_id=fixture.tournament_id, max_players=count
    )
    for participant in fixture.inputs[1:]:
        await matchmaking.join(lobby.invitation_code, participant)
    await matchmaking.select_packet(lobby.id, fixture.inputs[0].telegram_user_id, fixture.packet_id)
    for participant in fixture.inputs:
        await matchmaking.set_ready(lobby.id, participant.telegram_user_id)
    result = await matchmaking.start(lobby.id, fixture.inputs[0].telegram_user_id)
    return fixture, result.game.id


@pytest.mark.parametrize("rating_enabled", [None, False])
async def test_ladder_default_rating_settlement(database_url, rating_enabled):
    database = Database(database_url)
    try:
        fixture, game_id = await assigned_game(database, 2)
        async with database.transaction() as session:
            game = await session.get(GameRecord, game_id)
            policy = await session.get(
                TournamentPolicyVersionRecord, game.tournament_policy_version_id
            )
            policies = dict(policy.policies)
            policies.pop("rating_enabled", None)
            if rating_enabled is not None:
                policies["rating_enabled"] = rating_enabled
            policy.policies = policies
        service = TelegramGameService(database)
        for player in fixture.inputs:
            await act(service, player, game_id, "join")
        player = fixture.inputs[0]
        view = await progress_until(database, game_id, player, lambda v: "buzz" in v["actions"])
        round_id = view["question"]["round_id"]
        await act(service, player, game_id, "buzz", round_id=round_id)
        await act(service, player, game_id, "answer", round_id=round_id, text="answer 10")
        result = await progress_until(
            database, game_id, player, lambda v: v["status"] == "finalized"
        )
        changes = result["rating_changes"]
        assert len([c for c in changes if c["scope"] == "ruleset"]) == 2
        local = [c for c in changes if c["scope"] == "tournament"]
        assert len(local) == (2 if rating_enabled is None else 0)
        async with database.sessions() as session:
            ledger = list(await session.scalars(
                select(RatingLedgerRecord).where(RatingLedgerRecord.game_id == game_id)
            ))
            assert len(ledger) == len(local)
            for row in ledger:
                membership = await session.get(
                    TournamentMembershipRecord, (fixture.tournament_id, row.player_id)
                )
                assert row.delta != 0
                assert membership.rating == row.rating_after == row.rating_before + row.delta
        await PersistentGameService(database).settle_pending_ratings()
        assert (await service.view(player.telegram_user_id, game_id))["rating_changes"] == changes
    finally:
        await database.close()


@pytest.mark.parametrize("target_index", [0, 3])
@pytest.mark.parametrize("selection_mode", [
    "direct", "running", "paused", "disabled", "expired_worker", "expired_submit", "paused_expired",
])
async def test_appeal_choice_after_several_wrong_answers_then_correct_answer(
    database_url, target_index, selection_mode,
):
    database = Database(database_url)
    try:
        fixture, game_id = await assigned_game(database, 4)
        service = TelegramGameService(database)
        for player in fixture.inputs:
            await act(service, player, game_id, "join")
        view = await progress_until(
            database, game_id, fixture.inputs[0], lambda v: "buzz" in v["actions"]
        )
        round_id = view["question"]["round_id"]
        for index, player in enumerate(fixture.inputs):
            await act(service, player, game_id, "buzz", round_id=round_id)
            await act(
                service, player, game_id, "answer", round_id=round_id,
                text="answer 10" if index == 3 else "wrong",
            )
        for index, player in enumerate(fixture.inputs):
            view = await service.view(player.telegram_user_id, game_id)
            assert not view["paused"]
            assert [a["player_id"] for a in view["appeal_targets"]] == [
                str(fixture.players[i].id) for i in ([index, 3] if index < 3 else [3])
            ]
        view = await service.view(fixture.inputs[0].telegram_user_id, game_id)
        target = next(a for a in view["appeal_targets"]
                      if a["player_id"] == str(fixture.players[target_index].id))
        if selection_mode in {"paused", "paused_expired"}:
            await act(service, fixture.inputs[0], game_id, "pause", round_id=round_id)
        elif selection_mode == "disabled":
            async with database.transaction() as session:
                game = await session.get(GameRecord, game_id)
                game.assignment_plan = {
                    **game.assignment_plan,
                    "parameters": {**game.assignment_plan["parameters"], "pausing_allowed": False},
                }
        if selection_mode != "direct":
            selection_deadline = None
            for _ in range(2):
                result = await act(
                    service, fixture.inputs[0], game_id, "appeal", round_id=round_id,
                )
                assert result["accepted"]
                async with database.sessions() as session:
                    game = await session.get(GameRecord, game_id)
                    if selection_deadline is None:
                        selection_deadline = game.appeal_selection_deadline
                    assert game.appeal_selection_deadline == selection_deadline
            async with database.transaction() as session:
                game = await session.get(GameRecord, game_id)
                assert game.paused and game.progression_deadline is None
                assert datetime.now(UTC) + timedelta(days=6) < game.pause_inactivity_deadline
                # A previously scheduled progression must not close the choice window.
                game.progression_deadline = datetime.now(UTC) - timedelta(seconds=1)
            assert not (await PersistentGameService(database).progress_due(game_id)).accepted
            service = TelegramGameService(database)
            choosing = await service.view(fixture.inputs[0].telegram_user_id, game_id)
            assert choosing["paused"] and choosing["appeal"] is None
            assert choosing["question"]["round_id"] == round_id
            assert choosing["appeal_targets"] == view["appeal_targets"]
            for player in fixture.inputs:
                assert not (await act(service, player, game_id, "resume", round_id=round_id))[
                    "accepted"
                ]
                with pytest.raises(ValueError, match="appeal selection"):
                    await PersistentGameService(database).resume(game_id, player.telegram_user_id)
            assert "appeal" not in (
                await service.view(fixture.inputs[1].telegram_user_id, game_id)
            )["actions"]
            if "expired" in selection_mode:
                async with database.transaction() as session:
                    game = await session.get(GameRecord, game_id)
                    game.appeal_selection_deadline = datetime.now(UTC) - timedelta(seconds=1)
                games = PersistentGameService(database)
                if selection_mode != "expired_submit":
                    assert game_id in await games.progress_due_appeals()
                assert not (await act(
                    service, fixture.inputs[0], game_id, "appeal",
                    round_id=round_id, target_id=target["id"],
                ))["accepted"]
                expired = await service.view(fixture.inputs[0].telegram_user_id, game_id)
                assert expired["appeal"] is None
                assert not expired["appeal_selecting"]
                assert "appeal" not in expired["actions"]
                assert expired["paused"] == (selection_mode == "paused_expired")
                assert game_id not in await games.progress_due_appeals()
                return
        await act(
            service, fixture.inputs[0], game_id, "appeal",
            round_id=round_id, target_id=target["id"],
        )
        view = await service.view(fixture.inputs[0].telegram_user_id, game_id)
        if selection_mode != "direct":
            assert view["appeal"]["vote_deadline"] == selection_deadline
        assert view["appeal"]["kind"] == (
            "accept_incorrect" if target_index == 0 else "reject_correct"
        )
        voting_started = datetime.now(UTC)
        for player in fixture.inputs[:3]:
            await act(
                service, player, game_id, "vote", appeal_id=view["appeal"]["id"], approve=True
            )
        result = await service.view(fixture.inputs[0].telegram_user_id, game_id)
        assert result["paused"] == (selection_mode == "paused")
        async with database.sessions() as session:
            game = await session.get(GameRecord, game_id)
            assert (game.pause_inactivity_deadline is not None) == result["paused"]
        if not result["paused"]:
            async with database.sessions() as session:
                game = await session.get(GameRecord, game_id)
                assert game.progression_deadline >= voting_started
        scores = {p["id"]: p["score"] for p in result["participants"]}
        assert [scores[str(p.id)] for p in fixture.players] == (
            [10, 0, 0, 0] if target_index == 0 else [-10, -10, -10, -10]
        )
    finally:
        await database.close()


@pytest.mark.parametrize("approve_second", [True, False])
async def test_second_wrong_answer_can_be_appealed_after_rejection_during_pause(
    database_url, approve_second
):
    database = Database(database_url)
    try:
        fixture, game_id = await assigned_game(database, 2)
        service = TelegramGameService(database)
        games = PersistentGameService(database)
        first, second = fixture.inputs
        for player in fixture.inputs:
            await act(service, player, game_id, "join")
        view = await progress_until(database, game_id, first, lambda v: "buzz" in v["actions"])
        round_id = view["question"]["round_id"]
        for player in fixture.inputs:
            await act(service, player, game_id, "buzz", round_id=round_id)
            await act(service, player, game_id, "answer", round_id=round_id, text="wrong")
        await act(service, first, game_id, "pause", round_id=round_id)
        await act(service, first, game_id, "appeal", round_id=round_id)
        voting = await service.view(first.telegram_user_id, game_id)
        first_appeal = voting["appeal"]["id"]
        assert "appeal" not in (await service.view(second.telegram_user_id, game_id))["actions"]
        await act(service, second, game_id, "vote", appeal_id=first_appeal, approve=False)
        assert "appeal" not in (await service.view(first.telegram_user_id, game_id))["actions"]
        with pytest.raises(ValueError, match="no answer"):
            await games.submit_appeal(
                game_id, first.telegram_user_id, {p.telegram_user_id for p in fixture.inputs}
            )
        # An expired progression deadline cannot close the window during a manual pause.
        async with database.transaction() as session:
            game = await session.get(GameRecord, game_id)
            game.progression_deadline = datetime.now(UTC) - timedelta(seconds=1)
        assert not (await games.progress_due(game_id)).accepted
        view = await service.view(second.telegram_user_id, game_id)
        assert view["paused"] and "appeal" in view["actions"]
        assert len(view["appeal_targets"]) == 1
        assert view["appeal_targets"][0]["player_id"] == str(fixture.players[1].id)
        await act(service, second, game_id, "appeal", round_id=round_id)
        view = await TelegramGameService(database).view(second.telegram_user_id, game_id)
        second_appeal = view["appeal"]["id"]
        assert second_appeal != first_appeal
        await act(service, first, game_id, "vote", appeal_id=second_appeal, approve=approve_second)
        if approve_second:
            await act(service, second, game_id, "vote", appeal_id=second_appeal, approve=True)
        view = await service.view(second.telegram_user_id, game_id)
        assert view["paused"]
        assert "appeal" not in view["actions"]
        scores = {p["id"]: p["score"] for p in view["participants"]}
        assert scores[str(fixture.players[0].id)] == -10
        assert scores[str(fixture.players[1].id)] == (10 if approve_second else -10)
    finally:
        await database.close()


async def test_rejected_appeal_escalates_and_manager_corrects_completed_game(database_url):
    database = Database(database_url)
    try:
        fixture, game_id = await assigned_game(database, 1, escalation=True)
        service = TelegramGameService(database)
        player = fixture.inputs[0]
        await act(service, player, game_id, "join")
        view = await progress_until(database, game_id, player, lambda v: "buzz" in v["actions"])
        round_id = view["question"]["round_id"]
        await act(service, player, game_id, "buzz", round_id=round_id)
        await act(service, player, game_id, "answer", round_id=round_id, text="wrong")
        await act(service, player, game_id, "appeal", round_id=round_id)
        appeal_id = (await service.view(player.telegram_user_id, game_id))["appeal"]["id"]
        await act(service, player, game_id, "vote", appeal_id=appeal_id, approve=False)
        assert "escalate" in (await service.view(player.telegram_user_id, game_id))["actions"]
        await act(service, player, game_id, "escalate", appeal_id=appeal_id, approve=True)
        await act(service, player, game_id, "commentary", appeal_id=appeal_id, text="Please review")
        await progress_until(database, game_id, player, lambda v: v["status"] == "completed")
        games = PersistentGameService(database)
        tickets = await games.manager_appeal_tickets(fixture.manager.id)
        assert len(tickets) == 1
        assert tickets[0].commentary == "Please review"
        assert not hasattr(tickets[0], "player_id")
        with pytest.raises(PermissionError):
            await games.decide_escalated_appeal(tickets[0].id, fixture.players[0].id, approve=True)
        await games.decide_escalated_appeal(tickets[0].id, fixture.manager.id, approve=True)
        final = await service.view(player.telegram_user_id, game_id)
        assert final["status"] == "finalized"
        assert final["participants"][0]["score"] == 10
        assert final["participants"][0]["correct_points"] == 10
        with pytest.raises(ValueError):
            await games.decide_escalated_appeal(tickets[0].id, fixture.manager.id, approve=False)
    finally:
        await database.close()


async def act(service, player, game_id, command, **values):
    return await service.act(
        player.telegram_user_id,
        GameActOperation(action=ActionCode.GAME_ACT, game_id=game_id, command=command, **values),
    )


async def progress_until(database, game_id, player, predicate):
    service = TelegramGameService(database)
    games = PersistentGameService(database)
    for _ in range(150):
        view = await service.view(player.telegram_user_id, game_id)
        if predicate(view):
            return view
        async with database.transaction() as session:
            game = await session.get(GameRecord, game_id, with_for_update=True)
            for field in ("progression_deadline", "buzz_deadline", "answer_deadline"):
                if getattr(game, field) is not None:
                    setattr(game, field, datetime.now(UTC) - timedelta(seconds=1))
        await games.progress_due(game_id)
    pytest.fail("Game did not reach the requested state")


async def test_paused_inactivity_boundary_restart_and_actual_results(database_url):
    database = Database(database_url)
    try:
        assert timedelta(days=7) == PAUSED_GAME_INACTIVITY_TIMEOUT
        fixture, game_id = await assigned_game(database, 2)
        service = TelegramGameService(database)
        first, second = fixture.inputs
        for player in fixture.inputs:
            await act(service, player, game_id, "join")
        view = await progress_until(database, game_id, first, lambda v: "buzz" in v["actions"])
        round_id = view["question"]["round_id"]
        await act(service, first, game_id, "buzz", round_id=round_id)
        await act(service, first, game_id, "answer", round_id=round_id, text="wrong")
        await act(service, second, game_id, "buzz", round_id=round_id)
        await act(service, second, game_id, "answer", round_id=round_id, text="answer 10")
        before_pause = datetime.now(UTC)
        await act(service, first, game_id, "pause", round_id=round_id)
        async with database.sessions() as session:
            game = await session.get(GameRecord, game_id)
            assert before_pause + timedelta(days=7) <= game.pause_inactivity_deadline
            assert game.pause_inactivity_deadline <= datetime.now(UTC) + timedelta(days=7)
        view = await service.view(first.telegram_user_id, game_id)
        target = next(a for a in view["appeal_targets"]
                      if a["player_id"] == str(fixture.players[0].id))
        await act(service, first, game_id, "appeal", round_id=round_id, target_id=target["id"])
        async with database.sessions() as session:
            game = await session.get(GameRecord, game_id)
            deadline = game.pause_inactivity_deadline
            ledger = list(await session.scalars(select(ScoreLedgerRecord.delta).where(
                ScoreLedgerRecord.game_id == game_id,
            )))
            burnt = set(await session.scalars(select(PlayerExposureClaimRecord.id).where(
                PlayerExposureClaimRecord.game_id == game_id,
                PlayerExposureClaimRecord.state == "burnt",
            )))
        # A new service and scheduler use the stored clock, not their creation time.
        restarted = PersistentGameService(database)
        queue = DurableJobQueue(database)
        scheduler = AutomaticJobScheduler(database, queue)
        await scheduler.reconcile()
        await scheduler.reconcile()
        async with database.sessions() as session:
            jobs = list(await session.scalars(select(DurableJobRecord).where(
                DurableJobRecord.deduplication_key == scheduler._key("game", game_id, deadline),
            )))
            assert len(jobs) == 1
            assert jobs[0].scheduled_at == deadline
            assert jobs[0].payload["expected_deadline"] == deadline.isoformat()
        assert not (await restarted.progress_due(
            game_id, now=deadline - timedelta(microseconds=1),
        )).accepted
        # Concurrent/stale deliveries can settle and emit terminal events only once.
        transitions = await asyncio.gather(
            restarted.progress_due(game_id, now=deadline),
            PersistentGameService(database).progress_due(game_id, now=deadline),
        )
        assert sum(t.accepted for t in transitions) == 1
        final = await TelegramGameService(database).view(first.telegram_user_id, game_id)
        assert final["status"] == "finalized"
        players = {p["id"]: p for p in final["participants"]}
        assert players[str(fixture.players[0].id)]["score"] == -10
        assert players[str(fixture.players[1].id)]["score"] == 10
        assert players[str(fixture.players[1].id)]["correct_points"] == 10
        assert players[str(fixture.players[1].id)]["place"] == 1
        await restarted.settle_pending_ratings()
        assert not (await restarted.progress_due(game_id, now=deadline)).accepted
        async with database.sessions() as session:
            game = await session.get(GameRecord, game_id)
            assert not game.paused and game.pause_inactivity_deadline is None
            assert game.abandoned_at is None
            assert game.progression_deadline is game.answer_deadline is game.buzz_deadline is None
            assert game.appeal_selection_deadline is game.appeal_selection_player_id is None
            assert (await session.get(QuestionRoundRecord, round_id)).status == "completed"
            appeal = await session.scalar(select(AppealRecord).where(
                AppealRecord.game_id == game_id,
            ))
            assert appeal.status == "rejected" and appeal.decision_source == "timeout"
            assert list(await session.scalars(select(ScoreLedgerRecord.delta).where(
                ScoreLedgerRecord.game_id == game_id,
            ))) == ledger
            assert set(await session.scalars(select(PlayerExposureClaimRecord.id).where(
                PlayerExposureClaimRecord.game_id == game_id,
                PlayerExposureClaimRecord.state == "burnt",
            ))) == burnt
            for model in (GameResultRecord, RatingLedgerRecord, RulesetRatingLedgerRecord):
                assert await session.scalar(select(func.count()).select_from(model).where(
                    model.game_id == game_id,
                )) == 2
            assert await session.scalar(select(func.count()).select_from(GameEventRecord).where(
                GameEventRecord.game_id == game_id,
                GameEventRecord.kind == "game_inactivity_closed",
            )) == 1
        for player in fixture.inputs:
            delivery = await service.delivery(player.telegram_user_id, game_id)
            kinds = [e["kind"] for e in delivery["events"]]
            assert kinds.index("game_inactivity_closed") < kinds.index("game_completed")
            assert kinds.count("game_completed") == kinds.count("game_finalized") == 1
            await service.record_delivery(player.telegram_user_id, game_id,
                                          sequence=delivery["events"][-1]["sequence"])
            assert (await TelegramGameService(database).delivery(
                player.telegram_user_id, game_id,
            ))["events"] == []
    finally:
        await database.close()


async def test_paused_activity_refresh_resume_and_old_deadline(database_url):
    database = Database(database_url)
    try:
        fixture, game_id = await assigned_game(database, 1)
        first = fixture.inputs[0]
        service = TelegramGameService(database)
        games = PersistentGameService(database)
        await act(service, first, game_id, "join")
        view = await progress_until(database, game_id, first, lambda v: "buzz" in v["actions"])
        round_id = view["question"]["round_id"]
        await act(service, first, game_id, "buzz", round_id=round_id)
        await act(service, first, game_id, "answer", round_id=round_id, text="answer 10")
        await act(service, first, game_id, "pause", round_id=round_id)
        async with database.transaction() as session:
            game = await session.get(GameRecord, game_id)
            old_deadline = game.pause_inactivity_deadline - timedelta(days=1)
            game.pause_inactivity_deadline = old_deadline
        await games.recover(game_id)
        await service.view(first.telegram_user_id, game_id)
        await service.delivery(first.telegram_user_id, game_id)
        await games.sync_pause_abandonment_deadlines({game_id: {fixture.players[0].id}})
        assert not (await games.pause(game_id, first.telegram_user_id)).accepted
        async with database.sessions() as session:
            game = await session.get(GameRecord, game_id)
            assert game.pause_inactivity_deadline == old_deadline
        before_activity = datetime.now(UTC)
        await games.request_score(game_id, first.telegram_user_id)
        async with database.sessions() as session:
            refreshed = (await session.get(GameRecord, game_id)).pause_inactivity_deadline
            assert refreshed >= before_activity + timedelta(days=7)
            assert refreshed > old_deadline
        assert not (await PersistentGameService(database).progress_due(
            game_id, now=old_deadline,
        )).accepted
        await act(service, first, game_id, "resume", round_id=round_id)
        async with database.transaction() as session:
            game = await session.get(GameRecord, game_id)
            assert game.pause_inactivity_deadline is None
            # No unrelated progression is due while the old job executes.
            game.progression_deadline = refreshed + timedelta(days=1)
        assert not (await games.progress_due(game_id, now=refreshed)).accepted
        await act(service, first, game_id, "pause", round_id=round_id)
        async with database.sessions() as session:
            deadline = (await session.get(GameRecord, game_id)).pause_inactivity_deadline
            assert deadline >= refreshed
        await games.resume(game_id, first.telegram_user_id)
        await progress_until(database, game_id, first, lambda v: v["status"] == "finalized")
    finally:
        await database.close()


async def test_native_si_join_answer_appeal_pause_finish_and_recovery(database_url):
    database = Database(database_url)
    try:
        fixture, game_id = await assigned_game(database, 1)
        player = fixture.inputs[0]
        service = TelegramGameService(database)
        initial = await service.view(player.telegram_user_id, game_id)
        assert "join" in initial["actions"]
        assert "themes" not in initial["actions"]
        assert initial["themes"] == []
        await act(service, player, game_id, "join")
        question = await progress_until(database, game_id, player, lambda v: "buzz" in v["actions"])
        assert "themes" in question["actions"]
        assert question["themes"][0]["position"] == 1
        assert question["themes"][0]["name"]
        round_id = question["question"]["round_id"]
        assert question["question"]["revealed_answer"] is None
        assert question["question"]["form"] is None
        assert await act(service, player, game_id, "buzz", round_id=uuid4()) == {
            "accepted": False, "reason": "question_changed",
        }
        await act(service, player, game_id, "buzz", round_id=round_id)
        answering = await service.view(player.telegram_user_id, game_id)
        assert answering["question"]["form"] == "ANSWER"
        await act(service, player, game_id, "answer", round_id=round_id, text="incorrect answer")
        after = await service.view(player.telegram_user_id, game_id)
        assert after["participants"][0]["score"] == -10
        assert "appeal" in after["actions"]
        await act(service, player, game_id, "pause", round_id=round_id)
        assert "resume" in (await service.view(player.telegram_user_id, game_id))["actions"]
        await act(service, player, game_id, "resume", round_id=round_id)
        await act(
            service,
            player,
            game_id,
            "appeal",
            round_id=round_id,
            target_id=after["appeal_targets"][0]["id"],
        )
        voting = await service.view(player.telegram_user_id, game_id)
        assert "vote" in voting["actions"]
        assert "resume" not in voting["actions"]
        await act(service, player, game_id, "vote", appeal_id=voting["appeal"]["id"], approve=True)
        corrected = await service.view(player.telegram_user_id, game_id)
        assert corrected["participants"][0]["score"] == 10
        assert corrected["participants"][0]["correct_points"] == 10
        final = await progress_until(
            database, game_id, player, lambda v: v["status"] == "finalized"
        )
        assert final["participants"][0]["place"] == 1
        recovered = await TelegramGameService(database).view(player.telegram_user_id)
        assert recovered["id"] == str(game_id)
        assert recovered["status"] == "finalized"
        delivery = await service.delivery(player.telegram_user_id, game_id)
        assert any(n["kind"] == "question_completed" for n in delivery["events"])
        kinds = [e["kind"] for e in delivery["events"]]
        assert kinds.index("question_cost_announced") < kinds.index("question_token_revealed")
        buzz = next(e for e in delivery["events"] if e["kind"] == "player_buzzed")
        assert buzz["parameters"]["round_id"] == str(round_id)
        assert buzz["parameters"]["mine"]
        assert buzz["parameters"]["name"] == question["participants"][0]["name"]
        assert buzz["parameters"]["form"] == "ANSWER"
        await service.record_delivery(
            player.telegram_user_id,
            game_id,
            sequence=final["last_sequence"],
            key="prompt",
            value={"ids": [123], "kind": "answer", "round_id": str(round_id)},
        )
        restarted = TelegramGameService(database)
        restored = await restarted.delivery(player.telegram_user_id, game_id)
        assert restored["messages"]["prompt"]["ids"] == [123]
        assert restored["events"] == []
        navigation = TelegramNavigationService(database)
        before_exit = await navigation.snapshot(player.telegram_user_id)
        await navigation.set_mode(
            player.telegram_user_id, "manager", expected_version=before_exit.navigation_version
        )
        await act(service, player, game_id, "quit")
        after_exit = await navigation.snapshot(player.telegram_user_id)
        assert after_exit.context == "menu"
        assert after_exit.active_mode == "manager"
        assert (await restarted.delivery(player.telegram_user_id, game_id))["skip"]
        assert (await restarted.presentation(player.telegram_user_id, game_id))["dismissed"]
        with pytest.raises(LookupError):
            await restarted.view(player.telegram_user_id)
        async with database.sessions() as session:
            assert (
                await TelegramNavigationService._active_game(session, fixture.players[0].id) is None
            )
            cleanup = await session.scalar(
                select(OutboxEventRecord).where(
                    OutboxEventRecord.aggregate_id == game_id,
                    OutboxEventRecord.topic == "telegram.game.cleanup",
                )
            )
            assert cleanup.payload["recipient_telegram_user_id"] == player.telegram_user_id
        async with database.sessions() as session:
            assert (
                await session.scalar(
                    select(OutboxEventRecord.id)
                    .where(
                        OutboxEventRecord.aggregate_id == game_id,
                        OutboxEventRecord.topic == "game.event",
                    )
                    .limit(1)
                )
                is not None
            )
    finally:
        await database.close()


async def test_simultaneous_buzzes_privacy_reputation_and_duplicate_reports(database_url):
    database = Database(database_url)
    try:
        fixture, game_id = await assigned_game(database, 2)
        service = TelegramGameService(database)
        for player in fixture.inputs:
            await act(service, player, game_id, "join")
        view = await progress_until(
            database, game_id, fixture.inputs[0], lambda v: "buzz" in v["actions"]
        )
        round_id = view["question"]["round_id"]
        results = await asyncio.gather(
            *(
                act(service, player, game_id, "buzz", round_id=round_id)
                for player in fixture.inputs
            ),
            return_exceptions=True,
        )
        assert sum(isinstance(r, dict) and r["accepted"] for r in results) == 1
        assert [r["reason"] for r in results if isinstance(r, dict) and not r["accepted"]] == [
            "another_answering"
        ]
        async with database.transaction() as session:
            private = await session.get(PlayerRecord, fixture.players[1].id)
            private.real_name = "DO NOT DISCLOSE"
            private.telegram_username = "private_username"
            private.telegram_public = False
        private_view = await service.view(fixture.inputs[0].telegram_user_id, game_id)
        encoded = json.dumps(private_view, default=str)
        assert "DO NOT DISCLOSE" not in encoded
        assert "private_username" not in encoded
        assert '"telegram_user_id"' not in encoded
        with pytest.raises(PermissionError):
            await service.view(fixture.manager.telegram_user_id, game_id)
        await progress_until(
            database,
            game_id,
            fixture.inputs[0],
            lambda v: v["status"] in {"completed", "finalized"},
        )
        target_id = fixture.players[1].id
        await act(
            service, fixture.inputs[0], game_id, "reputation", target_id=target_id, approve=True
        )
        result = await service.view(fixture.inputs[0].telegram_user_id, game_id)
        assert result["participants"][1]["vote_reason"] == "voted"
        with pytest.raises(ValueError):
            await act(
                service,
                fixture.inputs[0],
                game_id,
                "reputation",
                target_id=target_id,
                approve=False,
            )
        report = await act(
            service,
            fixture.inputs[0],
            game_id,
            "report",
            target_id=target_id,
            report_kind="toxicity",
            text="test report",
        )
        assert report["receipt"]["report_id"]
        with pytest.raises(ValueError):
            await act(
                service,
                fixture.inputs[0],
                game_id,
                "report",
                target_id=target_id,
                report_kind="cheating",
            )
        async with database.sessions() as session:
            assert await session.get(TelegramGameViewRecord, (game_id, fixture.players[0].id))
    finally:
        await database.close()


async def test_theme_commentary_is_announced_between_theme_and_first_question(database_url):
    database = Database(database_url)
    try:
        fixture, game_id = await assigned_game(database, 2)
        async with database.transaction() as session:
            theme = await session.scalar(
                select(ThemeRevisionRecord)
                .join(GameThemeRecord, GameThemeRecord.theme_revision_id == ThemeRevisionRecord.id)
                .where(GameThemeRecord.game_id == game_id)
            )
            assert theme is not None
            theme.commentary = "Integration theme commentary"
        service = TelegramGameService(database)
        for player in fixture.inputs:
            await act(service, player, game_id, "join")
        await progress_until(database, game_id, fixture.inputs[0], lambda v: "buzz" in v["actions"])
        events = await PersistentGameService(database).events(game_id)
        kinds = [event["kind"] for event in events]
        assert "theme_commentary_announced" in kinds
        started = kinds.index("theme_started")
        commentary = kinds.index("theme_commentary_announced")
        cost = kinds.index("question_cost_announced")
        assert started < commentary < cost
        payload = events[commentary]["payload"]
        assert payload["commentary"] == "Integration theme commentary"
        assert payload["name"] == "Theme"
        delivery = await service.delivery(fixture.inputs[0].telegram_user_id, game_id)
        async with database.sessions() as session:
            game = await session.get(GameRecord, game_id)
            expected = GameSettings.from_mapping(game.assignment_plan["parameters"])
        assert delivery["view"]["timing_settings"] == {
            name: value for name, value in expected.to_dict().items()
            if name.endswith(("_delay", "_timeout"))
        }
        await progress_until(
            database, game_id, fixture.inputs[0], lambda v: v["status"] == "finalized"
        )
        delivery = await service.delivery(fixture.inputs[0].telegram_user_id, game_id)
        scoreboards = [e for e in delivery["events"] if e["kind"] == "scoreboard"]
        assert scoreboards
        assert scoreboards[-1]["parameters"]["reason"] == "theme_completed"
    finally:
        await database.close()


async def flat_assigned_game(database, *, correct_target=2, incorrect_target=1, player_count=3):
    """An explicit-registry flat Ladder game with immediate timings for delivery tests."""
    fixture, packets = await flat_fixture(database, player_count=player_count)
    content = FlatPacket(
        "Delivery packet",
        tuple(
            Question(f"Delivery question {i}", f"Delivery answer {i}", "")
            for i in range(4)
        ),
    )
    stored, assignment = await publish_flat(database, fixture, packets, content)
    async with database.transaction() as session:
        policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
            TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
        ))
        policy.default_parameters = SevenOThreeXSettings(
            minimum_players=1, maximum_players=3,
            correct_target=correct_target, incorrect_target=incorrect_target,
            ready_delay=0, message_delay=0, question_token_delay=0,
            between_questions_delay=0,
        ).to_dict()
        assignment = await session.get(type(assignment), assignment.id)
        assignment.playable_by_members = True
    games = PersistentGameService(
        database, rulesets=FLAT_RULESETS, content_adapters=FLAT_ADAPTERS
    )
    snapshot = await games.create_game(
        stored.version_id, list(fixture.inputs), tournament_id=fixture.tournament_id
    )
    service = TelegramGameService(
        database, rulesets=FLAT_RULESETS, content_adapters=FLAT_ADAPTERS,
    )
    for player in fixture.inputs:
        assert (await act(service, player, snapshot.id, "join"))["accepted"]
    return fixture, games, snapshot.id


async def flat_progress_until(database, games, game_id, player, predicate):
    service = TelegramGameService(
        database, rulesets=FLAT_RULESETS, content_adapters=FLAT_ADAPTERS
    )
    for _ in range(200):
        view = await service.view(player.telegram_user_id, game_id)
        if predicate(view):
            return view
        async with database.transaction() as session:
            game = await session.get(GameRecord, game_id, with_for_update=True)
            for field in ("progression_deadline", "buzz_deadline", "answer_deadline"):
                if getattr(game, field) is not None:
                    setattr(game, field, datetime.now(UTC) - timedelta(seconds=1))
        await games.progress_due(game_id)
    pytest.fail("Flat game did not reach the requested state")


async def test_bananza_native_actions_projection_and_durable_event(database_url):
    database = Database(database_url)
    try:
        fixture, games, game_id = await flat_assigned_game(
            database, correct_target=1, incorrect_target=1,
        )
        first, second, third = fixture.inputs
        service = TelegramGameService(
            database, rulesets=FLAT_RULESETS, content_adapters=FLAT_ADAPTERS,
        )
        view = await flat_progress_until(
            database, games, game_id, first, lambda v: "buzz" in v["actions"],
        )
        round_id = view["question"]["round_id"]
        for player in fixture.inputs:
            assert (await act(service, player, game_id, "buzz", round_id=round_id))["accepted"]
            assert (await act(
                service, player, game_id, "answer", round_id=round_id, text="wrong",
            ))["accepted"]
        view = await service.view(first.telegram_user_id, game_id)
        assert not view["bananza"]
        assert "buzz" not in view["actions"]
        view = await flat_progress_until(
            database, games, game_id, first,
            lambda v: v["question"]["sequence"] == 2 and "buzz" in v["actions"],
        )
        frames = (await service.delivery(first.telegram_user_id, game_id))["events"]
        activation = [e for e in frames if e["kind"] == "bananza_activated"]
        assert len(activation) == 1
        activation_index = frames.index(activation[0])
        assert [e["kind"] for e in frames[activation_index - 2:activation_index + 2]] == [
            "question_completed", "scoreboard", "bananza_activated", "question_started",
        ]
        await service.record_delivery(first.telegram_user_id, game_id,
                                      sequence=view["last_sequence"])
        # Restarted projection and stale deadline retry retain the phase and cursor.
        service = TelegramGameService(database, rulesets=FLAT_RULESETS,
                                      content_adapters=FLAT_ADAPTERS)
        assert (await service.view(first.telegram_user_id, game_id))["bananza"]
        assert not (await games.progress_due(game_id)).accepted
        round_id = view["question"]["round_id"]
        await act(service, first, game_id, "buzz", round_id=round_id)
        await act(service, first, game_id, "answer", round_id=round_id, text="Delivery answer 1")
        delivery = await service.delivery(first.telegram_user_id, game_id)
        assert [e["kind"] for e in delivery["events"]] == [
            "player_buzzed", "answer_judged", "question_completed",
        ]
        assert delivery["events"][1]["parameters"]["count_delta"] == {
            "correct": 0, "incorrect": 0,
        }
        assert delivery["view"]["participants"][0]["score"] == {"correct": 0, "incorrect": 1}
        assert not delivery["view"]["question"]["attempts"][0]["competitive"]
    finally:
        await database.close()


async def test_flat_question_score_protocol(database_url):
    """Real wrong attempts stay open; compare changed and unchanged completions."""
    database = Database(database_url)
    try:
        fixture, games, game_id = await flat_assigned_game(
            database, correct_target=7, incorrect_target=3,
        )
        first, second, third = fixture.inputs
        service = TelegramGameService(
            database, rulesets=FLAT_RULESETS, content_adapters=FLAT_ADAPTERS,
        )
        await flat_progress_until(
            database, games, game_id, first, lambda v: "buzz" in v["actions"],
        )
        for number in (1, 2):
            snapshot = await games.recover(game_id)
            assert snapshot.question.sequence == number
            await service.record_delivery(
                first.telegram_user_id, game_id, sequence=(
                    await service.view(first.telegram_user_id, game_id)
                )["last_sequence"],
            )
            await games.buzz(game_id, first.telegram_user_id)
            wrong = await games.answer(game_id, first.telegram_user_id, "wrong")
            assert wrong.snapshot.phase == "question"
            frames = (await service.delivery(first.telegram_user_id, game_id))["events"]
            assert [e["kind"] for e in frames] == [
                "player_buzzed", "answer_judged", "answer_counts_updated",
            ]
            assert frames[-1]["parameters"]["incorrect_count"] == number
            await games.buzz(game_id, second.telegram_user_id)
            closed = await games.answer(
                game_id, second.telegram_user_id, f"Delivery answer {number - 1}",
            )
            assert closed.snapshot.phase == "intermission"
            assert [e["kind"] for e in closed.events][-2:] == [
                "question_completed", "scoreboard",
            ]
            frames = (await service.delivery(first.telegram_user_id, game_id))["events"]
            summary = frames[-1]
            assert summary["kind"] == "scoreboard"
            assert summary["parameters"]["reason"] == "question_completed"
            assert summary["parameters"]["players"][0]["score"] == {
                "correct": 0, "incorrect": number,
            }
            assert summary["parameters"]["players"][1]["score"] == {
                "correct": number, "incorrect": 0,
            }
            await service.record_delivery(
                first.telegram_user_id, game_id, sequence=summary["sequence"],
            )
            assert not (await service.delivery(first.telegram_user_id, game_id))["events"]
            await games.advance(game_id)
        snapshot = await games.recover(game_id)
        assert snapshot.question.sequence == 3
        unchanged = await games.progress_due(game_id, now=snapshot.buzz_deadline)
        assert [e["kind"] for e in unchanged.events] == ["question_completed"]
        assert third.telegram_user_id in snapshot.question.eligible_player_ids
    finally:
        await database.close()


async def test_flat_delivery_projection_terminal_buzz_denial_and_appeal_recovery(database_url):
    database = Database(database_url)
    try:
        fixture, games, game_id = await flat_assigned_game(database)
        service = TelegramGameService(
            database, rulesets=FLAT_RULESETS, content_adapters=FLAT_ADAPTERS
        )
        first, second, third = fixture.inputs
        # Start and progress to the first revealed question.
        view = await flat_progress_until(
            database, games, game_id, first, lambda v: "buzz" in v["actions"]
        )
        assert view["ruleset"] == "7o3x"
        assert view["targets"] == {"correct": 2, "incorrect": 1}
        assert view["question_total"] == 4
        assert view["question"]["value"] is None
        assert view["themes"] == [] and "themes" not in view["actions"]
        assert view["participants"][0]["score"] == {"correct": 0, "incorrect": 0}
        delivery = await service.delivery(first.telegram_user_id, game_id)
        kinds = [e["kind"] for e in delivery["events"]]
        assert "question_started" in kinds
        assert "themes_announced" not in kinds and "question_cost_announced" not in kinds
        started = next(e for e in delivery["events"] if e["kind"] == "question_started")
        assert started["parameters"]["total"] == 4
        assert started["parameters"]["sequence"] == 1
        round_id = view["question"]["round_id"]
        # First player wins with two correct answers.
        await act(service, first, game_id, "buzz", round_id=round_id)
        await act(service, first, game_id, "answer", round_id=round_id, text="Delivery answer 0")
        next_question = await flat_progress_until(
            database, games, game_id, first,
            lambda v: v["question"] and v["question"]["sequence"] == 2 and "buzz" in v["actions"],
        )
        round_id = next_question["question"]["round_id"]
        await act(service, first, game_id, "buzz", round_id=round_id)
        result = await act(
            service, first, game_id, "answer", round_id=round_id, text="Delivery answer 1"
        )
        assert result["accepted"]
        delivery = await service.delivery(first.telegram_user_id, game_id)
        judged = [e for e in delivery["events"] if e["kind"] == "answer_judged"]
        assert judged[-1]["parameters"]["count_delta"] == {"correct": 1, "incorrect": 0}
        assert "score_delta" not in judged[-1]["parameters"]
        assert judged[-1]["parameters"]["mine"] and judged[-1]["parameters"]["name"]
        counts = [e for e in delivery["events"] if e["kind"] == "answer_counts_updated"]
        assert counts[-1]["parameters"]["outcome"] == "won"
        assert counts[-1]["parameters"]["winning_order"]
        assert counts[-1]["parameters"]["mine"]
        # The winner stays a participant/spectator: no buzz, but appeal rights remain.
        won = await flat_progress_until(
            database, games, game_id, first,
            lambda v: v["participants"][0]["outcome"] == "won",
        )
        assert won["participants"][0]["active"]
        assert won["participants"][0]["score"] == {"correct": 2, "incorrect": 0}
        assert "buzz" not in won["actions"]
        # Second player loses with one incorrect answer on a later question.
        live = await flat_progress_until(
            database, games, game_id, second,
            lambda v: v["question"] and v["question"]["sequence"] == 3
            and v["phase"] == "question",
        )
        round_id = live["question"]["round_id"]
        assert live["question"]["accepted_answers"] == []  # secrecy before completion
        # The winner keeps spectating but buzzing is denied by the live question.
        denied = await act(service, first, game_id, "buzz", round_id=round_id)
        assert denied == {"accepted": False, "reason": "outcome_won"}
        await act(service, second, game_id, "buzz", round_id=round_id)
        await act(service, second, game_id, "answer", round_id=round_id, text="wrong answer")
        lost = await service.view(second.telegram_user_id, game_id)
        assert lost["participants"][1]["outcome"] == "lost"
        assert lost["participants"][1]["score"] == {"correct": 0, "incorrect": 1}
        denied = await act(service, second, game_id, "buzz", round_id=round_id)
        assert denied == {"accepted": False, "reason": "outcome_lost"}
        # Appeal by the eliminated player, approved by the electorate including the winner.
        window = await flat_progress_until(
            database, games, game_id, second, lambda v: "appeal" in v["actions"]
        )
        target = window["appeal_targets"][0]
        await act(
            service, second, game_id, "appeal",
            round_id=window["question"]["round_id"], target_id=target["id"],
        )
        voting = await service.view(second.telegram_user_id, game_id)
        assert "vote" in voting["actions"]
        winner_view = await service.view(first.telegram_user_id, game_id)
        assert "vote" in winner_view["actions"]  # terminal players keep the electorate
        appeal_id = voting["appeal"]["id"]
        await act(service, second, game_id, "vote", appeal_id=appeal_id, approve=True)
        await act(service, first, game_id, "vote", appeal_id=appeal_id, approve=True)
        corrected = await service.view(second.telegram_user_id, game_id)
        assert corrected["participants"][1]["outcome"] is None
        assert corrected["participants"][1]["score"] == {"correct": 1, "incorrect": 0}
        delivery = await service.delivery(second.telegram_user_id, game_id)
        assert any(e["kind"] == "appeal_score_corrected" for e in delivery["events"])
        # Eligibility is restored without replay: buzzing works on a later question.
        restored = await flat_progress_until(
            database, games, game_id, second, lambda v: "buzz" in v["actions"]
        )
        assert (
            await act(
                service, second, game_id, "buzz",
                round_id=restored["question"]["round_id"],
            )
        )["accepted"]
        # A wrong answer again eliminates; then the game runs to completion.
        await act(
            service, second, game_id, "answer",
            round_id=restored["question"]["round_id"], text="wrong again",
        )
        final = await flat_progress_until(
            database, games, game_id, first, lambda v: v["status"] == "finalized"
        )
        assert final["participants"][0]["place"] == Decimal(1)
        assert final["participants"][0]["outcome"] == "won"
        assert final["rating_changes"]
        delivery = await service.delivery(first.telegram_user_id, game_id)
        finalized = next(
            e for e in delivery["events"] if e["kind"] == "game_finalized"
        )
        assert finalized["parameters"]["ruleset_key"] == "7o3x"
        assert all(
            isinstance(place["score"], dict)
            for place in finalized["parameters"]["places"]
        )
        # Delivery acknowledgement: recording the cursor makes replays empty.
        await service.record_delivery(
            first.telegram_user_id, game_id, sequence=final["last_sequence"]
        )
        assert (await service.delivery(first.telegram_user_id, game_id))["events"] == []
    finally:
        await database.close()
