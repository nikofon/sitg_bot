"""Real PostgreSQL execution via explicitly injected 7o3x/Ladder registries."""

import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from test_flat_packets import ADAPTERS, RULESETS, flat_fixture, publish_flat
from test_lobby_architecture import database_url as database_url
from test_packet_management import edit, save

from sitg_bot.domain.packet import FlatPacket, Question
from sitg_bot.domain.seven_o_three_x_settings import SevenOThreeXSettings
from sitg_bot.services.library import PacketLibraryService
from sitg_bot.services.matchmaking import InvitationMatchmakingService
from sitg_bot.services.packets import PacketAdminService
from sitg_bot.services.persistent_game import PersistentGameService
from sitg_bot.services.reliable_delivery import DurableJobQueue
from sitg_bot.services.reliable_scheduling import AutomaticJobScheduler
from sitg_bot.services.ruleset_content import PacketSelection
from sitg_bot.services.tournaments import TournamentService
from sitg_bot.storage.database import Database
from sitg_bot.storage.models import (
    AnswerAttemptRecord,
    DurableJobRecord,
    GameEventRecord,
    GameObserverRecord,
    GameParticipantRecord,
    GameRecord,
    GameResultRecord,
    GameThemeRecord,
    PlayerExposureClaimRecord,
    PlayerPacketBlockRecord,
    QuestionRoundRecord,
    RulesetRatingLedgerRecord,
    RulesetRatingRecord,
    ScoreLedgerRecord,
    TournamentPacketAssignmentRecord,
    TournamentPolicyVersionRecord,
    TournamentRecord,
    TournamentTypeVersionRecord,
)

pytestmark = pytest.mark.integration


@pytest.fixture
async def execution(database_url):
    database = Database(database_url)
    fixture, packets = await flat_fixture(database, player_count=3)
    content = FlatPacket("Execution", tuple(Question(f"Question {i}", f"Answer {i}", "")
                                          for i in range(7)))
    stored, assignment = await publish_flat(database, fixture, packets, content)
    async with database.transaction() as session:
        policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
            TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
        ))
        policy.default_parameters = SevenOThreeXSettings(
            minimum_players=1, maximum_players=3, correct_target=2, incorrect_target=1,
            ready_delay=0, message_delay=0, question_token_delay=0,
            between_questions_delay=3,
        ).to_dict()
        policy.policies = {**policy.policies, "observing": "unlimited"}
        assignment = await session.get(type(assignment), assignment.id)
        assignment.playable_by_members = True
    game = PersistentGameService(database, rulesets=RULESETS, content_adapters=ADAPTERS)
    lobby = InvitationMatchmakingService(database, rulesets=RULESETS, content_adapters=ADAPTERS)
    try:
        yield database, fixture, stored, game, lobby
    finally:
        await database.close()


@pytest.mark.parametrize("via_lobby", [False, True])
async def test_whole_packet_materialization_permanent_burns_and_failed_join(execution, via_lobby):
    database, fixture, stored, games, lobbies = execution
    if via_lobby:
        lobby = await lobbies.create_lobby(fixture.inputs[0], tournament_id=fixture.tournament_id)
        for player in fixture.inputs[1:]:
            await lobbies.join(lobby.invitation_code, player)
        await lobbies.select_packet(lobby.id, fixture.inputs[0].telegram_user_id, stored.logical_id)
        for player in fixture.inputs:
            await lobbies.set_ready(lobby.id, player.telegram_user_id)
        assigned = (await lobbies.start(lobby.id, fixture.inputs[0].telegram_user_id)).game
    else:
        assigned = await games.create_game(stored.version_id, list(fixture.inputs),
                                           tournament_id=fixture.tournament_id)
    assert assigned.game_ruleset == "7o3x" and isinstance(assigned.settings, SevenOThreeXSettings)
    async with database.sessions() as session:
        rounds = list(await session.scalars(select(QuestionRoundRecord).where(
            QuestionRoundRecord.game_id == assigned.id,
        ).order_by(QuestionRoundRecord.sequence)))
        assert len(rounds) == 7
        assert [r.source_position for r in rounds] == list(range(1, 8))
        assert all(r.source_packet_version_id == stored.version_id for r in rounds)
        game = await session.get(GameRecord, assigned.id)
        assert [str(r.question_revision_id) for r in rounds] == [
            unit["revision_id"] for unit in game.assignment_plan["play_units"]
        ]
        assert await session.scalar(select(func.count()).select_from(GameThemeRecord).where(
            GameThemeRecord.game_id == assigned.id,
        )) == 0
        claims = list(await session.scalars(select(PlayerExposureClaimRecord).where(
            PlayerExposureClaimRecord.game_id == assigned.id,
        )))
        assert len(claims) == 21
        assert all(c.state == "burnt" and c.burnt_at and c.claim_namespace == "question"
                   and c.packet_version_id == stored.version_id for c in claims)
    failed = await games.progress_due(assigned.id, now=assigned.join_deadline)
    assert failed.snapshot.status == "failed_to_start"
    assert failed.events[0]["payload"]["claims_burnt"] is True
    async with database.sessions() as session:
        assert set(await session.scalars(select(PlayerExposureClaimRecord.state).where(
            PlayerExposureClaimRecord.game_id == assigned.id,
        ))) == {"burnt"}
        assert not list(await session.scalars(select(GameResultRecord).where(
            GameResultRecord.game_id == assigned.id,
        )))


@pytest.mark.parametrize("via_lobby", [False, True])
async def test_failed_assignment_rolls_back_every_execution_and_burn(
    execution, via_lobby, monkeypatch,
):
    database, fixture, stored, games, lobbies = execution
    lobby = None
    if via_lobby:
        lobby = await lobbies.create_lobby(fixture.inputs[0], tournament_id=fixture.tournament_id)
        await lobbies.select_packet(lobby.id, fixture.inputs[0].telegram_user_id, stored.logical_id)
        await lobbies.set_ready(lobby.id, fixture.inputs[0].telegram_user_id)
    original = PersistentGameService._event

    async def fail(session, game_id, kind, payload):
        if kind == "game_created":
            raise RuntimeError("deliberate assignment failure")
        return await original(session, game_id, kind, payload)

    monkeypatch.setattr(PersistentGameService, "_event", staticmethod(fail))
    with pytest.raises(RuntimeError, match="deliberate"):
        if via_lobby:
            await lobbies.start(lobby.id, fixture.inputs[0].telegram_user_id)
        else:
            await games.create_game(stored.version_id, list(fixture.inputs),
                                    tournament_id=fixture.tournament_id)
    async with database.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(GameRecord).where(
            GameRecord.tournament_id == fixture.tournament_id,
        )) == 0
        assert await session.scalar(select(func.count()).select_from(
            PlayerExposureClaimRecord,
        ).where(PlayerExposureClaimRecord.player_id.in_([p.id for p in fixture.players]))) == 0
    monkeypatch.setattr(PersistentGameService, "_event", staticmethod(original))
    if via_lobby:
        assert (await lobbies.start(lobby.id, fixture.inputs[0].telegram_user_id)).game
    else:
        assert await games.create_game(stored.version_id, list(fixture.inputs),
                                       tournament_id=fixture.tournament_id)


async def test_bananza_continuation_recovery_official_results_and_separate_ratings(execution):
    database, fixture, stored, games, _ = execution
    async with database.transaction() as session:
        session.add(RulesetRatingRecord(ruleset_key="si", player_id=fixture.players[0].id,
                                       rating=1234))
    snapshot = await games.create_game(stored.version_id, list(fixture.inputs),
                                       tournament_id=fixture.tournament_id)
    game_id = snapshot.id
    first, second, third = [p.telegram_user_id for p in fixture.inputs]
    for player in (first, second, third):
        await games.join(game_id, player)
    await games.advance(game_id)  # Countdown -> first question, without SI themes.
    snapshot = (await games.advance(game_id)).snapshot
    assert snapshot.question.sequence == 1 and snapshot.question.value is None
    await games.buzz(game_id, first)
    snapshot = (await games.answer(game_id, first, "Answer 0")).snapshot
    assert snapshot.participants[0].score == {"correct": 1, "incorrect": 0}
    await games.advance(game_id)
    await games.buzz(game_id, first)
    snapshot = (await games.answer(game_id, first, "Answer 1")).snapshot
    assert snapshot.participants[0].outcome == "won"
    winning_order = snapshot.participants[0].winning_order
    snapshot = (await games.advance(game_id)).snapshot
    assert first not in snapshot.question.eligible_player_ids
    assert snapshot.participants[0].active  # A competitor/spectator, never an observer.
    with pytest.raises(ValueError, match="eligible"):
        await games.buzz(game_id, first)
    await games.buzz(game_id, second)
    snapshot = (await games.answer(game_id, second, "wrong")).snapshot
    assert snapshot.participants[1].outcome == "lost"
    snapshot = (await games.buzz(game_id, third)).snapshot
    snapshot = (await games.progress_due(game_id, now=snapshot.answer_deadline)).snapshot
    assert snapshot.participants[2].score == {"correct": 0, "incorrect": 1}
    assert snapshot.phase == "intermission" and not snapshot.bananza
    assert snapshot.buzz_deadline is None
    games = PersistentGameService(database, rulesets=RULESETS, content_adapters=ADAPTERS)
    recovered = await games.recover(game_id)
    assert recovered.participants[0].winning_order == winning_order
    assert not recovered.bananza
    assert not (await games.progress_due(
        game_id, now=recovered.progression_deadline - timedelta(microseconds=1),
    )).accepted
    started = await games.progress_due(game_id, now=recovered.progression_deadline)
    assert started.snapshot.bananza
    assert started.snapshot.question.sequence == 4
    assert set(started.snapshot.question.eligible_player_ids) == {first, second, third}
    await games.abandon_player(game_id, first)
    reconnected = (await games.join(game_id, first)).snapshot
    assert reconnected.participants[0].outcome == "won"
    assert first in reconnected.question.eligible_player_ids
    await games.buzz(game_id, first)
    practice = await games.answer(game_id, first, "Answer 3")
    assert [e["kind"] for e in practice.events] == ["answer_judged", "question_completed"]
    assert practice.events[0]["payload"]["competitive"] is False
    assert practice.snapshot.participants[0].score == {"correct": 2, "incorrect": 0}
    assert practice.snapshot.question.attempts[-1].competitive is False
    seen = {3, 4}
    for _ in range(20):
        snapshot = await games.recover(game_id)
        if snapshot.status == "finalized":
            break
        deadline = snapshot.progression_deadline or snapshot.buzz_deadline
        assert deadline is not None
        snapshot = (await games.progress_due(game_id, now=deadline)).snapshot
        if snapshot.question:
            seen.add(snapshot.question.sequence)
        if snapshot.phase == "question":
            assert set(snapshot.question.eligible_player_ids) == {first, second, third}
            assert snapshot.buzz_deadline is not None
    assert snapshot.status == "finalized" and seen == {3, 4, 5, 6, 7}
    assert [p.place for p in snapshot.participants] == [Decimal(1), Decimal("2.5"), Decimal("2.5")]
    async with database.sessions() as session:
        results = list(await session.scalars(select(GameResultRecord).where(
            GameResultRecord.game_id == game_id,
        )))
        assert {(r.correct_count, r.incorrect_count) for r in results} == {(2, 0), (0, 1)}
        assert all(r.score == 0 for r in results)
        si_rating = await session.get(RulesetRatingRecord, ("si", fixture.players[0].id))
        assert si_rating.rating == 1234
        assert set(await session.scalars(select(RulesetRatingLedgerRecord.ruleset_key).where(
            RulesetRatingLedgerRecord.game_id == game_id,
        ))) == {"7o3x"}
        assert await session.scalar(select(func.count()).select_from(GameObserverRecord).where(
            GameObserverRecord.game_id == game_id,
        )) == 0
        attempts = list(await session.scalars(select(AnswerAttemptRecord).join(
            QuestionRoundRecord, QuestionRoundRecord.id == AnswerAttemptRecord.round_id,
        ).where(QuestionRoundRecord.game_id == game_id)))
        assert any(a.timed_out for a in attempts)
        assert all(a.answer_event_sequence for a in attempts)
        assert len([a for a in attempts if not a.competitive]) == 1
        practice_ledger = list(await session.scalars(select(ScoreLedgerRecord).join(
            AnswerAttemptRecord, AnswerAttemptRecord.id == ScoreLedgerRecord.attempt_id,
        ).where(ScoreLedgerRecord.game_id == game_id,
                AnswerAttemptRecord.competitive.is_(False))))
        assert all(row.correct_delta == row.incorrect_delta == row.delta == 0
                   for row in practice_ledger)
        assert await session.scalar(select(func.count()).select_from(GameEventRecord).where(
            GameEventRecord.game_id == game_id, GameEventRecord.kind == "bananza_activated",
        )) == 1
        statistics = await PacketLibraryService(
            database, rulesets=RULESETS, content_adapters=ADAPTERS,
        )._question_statistics(session, stored.version_id)
        assert sum(s["attempts"] for s in statistics.values()) == len(attempts)
    # Reads/retried deadline jobs never reopen a completed historical game.
    assert (await games.recover(game_id)).status == "finalized"
    assert not (await games.progress_due(game_id)).accepted


async def test_accepted_incorrect_neutralizes_reinstates_and_updates_library(execution):
    database, fixture, stored, games, _ = execution
    first, second, third = [p.telegram_user_id for p in fixture.inputs]
    snapshot = await games.create_game(stored.version_id, list(fixture.inputs),
                                       tournament_id=fixture.tournament_id)
    game_id = snapshot.id
    for player in (first, second, third):
        await games.join(game_id, player)
    await games.advance(game_id)
    await games.advance(game_id)
    await games.buzz(game_id, first)
    await games.answer(game_id, first, "wrong")
    await games.buzz(game_id, second)
    snapshot = (await games.answer(game_id, second, "Answer 0")).snapshot
    assert snapshot.participants[0].outcome == "lost"
    target = snapshot.question.attempts[0]
    snapshot = (await games.submit_appeal(game_id, first, {first, second, third},
                                        target_attempt_id=target.id)).snapshot
    for voter in (first, second):
        transition = await games.vote_appeal(game_id, snapshot.appeal.id, voter, approve=True)
    snapshot = transition.snapshot
    assert snapshot.participants[0].score == {"correct": 1, "incorrect": 0}
    assert snapshot.participants[0].outcome is None
    assert snapshot.participants[1].score == {"correct": 0, "incorrect": 0}
    assert snapshot.question.attempts[1].neutralized
    await games.advance(game_id)
    snapshot = await games.recover(game_id)
    assert first in snapshot.question.eligible_player_ids
    assert second in snapshot.question.eligible_player_ids
    await games.buzz(game_id, first)
    snapshot = (await games.answer(game_id, first, "Answer 1")).snapshot
    assert snapshot.participants[0].outcome == "won"
    for _ in range(20):
        if snapshot.status == "finalized":
            break
        snapshot = (await games.progress_due(
            game_id, now=snapshot.progression_deadline or snapshot.buzz_deadline,
        )).snapshot
    assert snapshot.status == "finalized"
    async with database.sessions() as session:
        deltas = (await session.execute(select(
            ScoreLedgerRecord.correct_delta, ScoreLedgerRecord.incorrect_delta,
        ).where(ScoreLedgerRecord.appeal_id.is_not(None),
                ScoreLedgerRecord.game_id == game_id))).all()
        assert set(deltas) == {(1, -1), (-1, 0)}
        statistics = await PacketLibraryService(
            database, rulesets=RULESETS, content_adapters=ADAPTERS,
        )._question_statistics(session, stored.version_id)
        first_stats = next(s for s in statistics.values() if s["attempts"])
        assert first_stats["attempts"] == first_stats["correct"] == 1
        assert first_stats["incorrect"] == 0
        assert await session.scalar(select(func.count()).select_from(GameParticipantRecord).where(
            GameParticipantRecord.game_id == game_id,
        )) == 3


async def test_bananza_appeals_never_promote_practice_and_do_not_unlatch(execution):
    database, fixture, stored, games, _ = execution
    async with database.transaction() as session:
        policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
            TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
        ))
        policy.default_parameters = {**policy.default_parameters,
                                     "correct_target": 1, "incorrect_target": 2}
        policy.policies = {**policy.policies, "appeal_escalation_enabled": True}
    first, second, third = [p.telegram_user_id for p in fixture.inputs]
    snapshot = await games.create_game(stored.version_id, list(fixture.inputs),
                                       tournament_id=fixture.tournament_id)
    game_id = snapshot.id
    for player in (first, second, third):
        await games.join(game_id, player)
    await games.advance(game_id)
    await games.advance(game_id)
    await games.buzz(game_id, first)
    snapshot = (await games.answer(game_id, first, "Answer 0")).snapshot
    snapshot = (await games.submit_appeal(game_id, second, {first, second, third})).snapshot
    official_appeal = snapshot.appeal.id
    for voter in (first, second):
        await games.vote_appeal(game_id, official_appeal, voter, approve=False)
    await games.choose_appeal_escalation(game_id, official_appeal, second, escalate=True)
    await games.submit_appeal_commentary(game_id, official_appeal, second, "Review")
    for number, player in ((1, second), (2, third)):
        await games.advance(game_id)
        await games.buzz(game_id, player)
        transition = await games.answer(game_id, player, f"Answer {number}")
        assert not transition.snapshot.bananza
    assert [e["kind"] for e in transition.events] == [
        "answer_judged", "answer_counts_updated", "question_completed", "scoreboard",
    ]
    official_order = [p.winning_order for p in transition.snapshot.participants]
    assert (await games.advance(game_id)).snapshot.bananza
    await games.buzz(game_id, first)
    await games.answer(game_id, first, "wrong practice")
    await games.buzz(game_id, second)
    snapshot = (await games.answer(game_id, second, "Answer 3")).snapshot
    target = snapshot.question.attempts[0]
    assert not target.competitive
    snapshot = (await games.submit_appeal(
        game_id, first, {first, second, third}, target_attempt_id=target.id,
    )).snapshot
    practice_appeal = snapshot.appeal.id
    for voter in (first, second):
        snapshot = (await games.vote_appeal(
            game_id, practice_appeal, voter, approve=True,
        )).snapshot
    assert [p.winning_order for p in snapshot.participants] == official_order
    assert snapshot.question.attempts[1].neutralized
    await games.advance(game_id)
    games = PersistentGameService(database, rulesets=RULESETS, content_adapters=ADAPTERS)
    snapshot = (await games.decide_escalated_appeal(
        official_appeal, fixture.manager.id, approve=True,
    )).snapshot
    assert snapshot.bananza  # Official appeals still recalculate, never replay/reclassify.
    assert snapshot.participants[0].outcome is None
    assert snapshot.participants[0].score == {"correct": 0, "incorrect": 1}
    assert set(snapshot.question.eligible_player_ids) == {first, second, third}
    await games.buzz(game_id, first)
    snapshot = (await games.answer(game_id, first, "Answer 4")).snapshot
    assert snapshot.participants[0].score == {"correct": 0, "incorrect": 1}
    assert snapshot.participants[0].winning_order is None
    assert snapshot.participants[1].winning_order == official_order[1]
    for _ in range(10):
        if snapshot.status == "finalized":
            break
        snapshot = (await games.progress_due(
            game_id, now=snapshot.progression_deadline or snapshot.buzz_deadline,
        )).snapshot
    assert snapshot.status == "finalized"
    assert [p.place for p in snapshot.participants] == [3, 1, 2]
    async with database.sessions() as session:
        result = await session.get(GameResultRecord, (game_id, fixture.players[0].id))
        assert (result.correct_count, result.incorrect_count, result.outcome) == (0, 1, None)
        deltas = list(await session.scalars(select(ScoreLedgerRecord).where(
            ScoreLedgerRecord.appeal_id == practice_appeal,
        )))
        assert len(deltas) == 2
        assert all(r.correct_delta == r.incorrect_delta == r.delta == 0 for r in deltas)
        assert await session.scalar(select(func.count()).select_from(GameEventRecord).where(
            GameEventRecord.game_id == game_id, GameEventRecord.kind == "bananza_activated",
        )) == 1


@pytest.mark.parametrize("all_terminal", [False, True])
async def test_bananza_uses_all_actual_players_not_only_connected_players(execution, all_terminal):
    database, fixture, stored, games, _ = execution
    first, second, third = [p.telegram_user_id for p in fixture.inputs]
    snapshot = await games.create_game(stored.version_id, list(fixture.inputs),
                                       tournament_id=fixture.tournament_id)
    game_id = snapshot.id
    for player in (first, second, third):
        await games.join(game_id, player)
    await games.advance(game_id)
    await games.advance(game_id)
    if all_terminal:
        await games.buzz(game_id, third)
        await games.answer(game_id, third, "wrong")
    await games.abandon_player(game_id, third)
    for player in (first, second):
        await games.buzz(game_id, player)
        transition = await games.answer(game_id, player, "wrong")
    assert not transition.snapshot.bananza
    if not all_terminal:
        restored = (await games.join(game_id, third)).snapshot
        assert third in restored.question.eligible_player_ids
        await games.buzz(game_id, third)
        transition = await games.answer(game_id, third, "wrong")
        assert not transition.snapshot.bananza
    assert transition.snapshot.phase == "intermission"
    assert transition.snapshot.buzz_deadline is None
    assert [event["kind"] for event in transition.events][-2:] == [
        "question_completed", "scoreboard",
    ]
    next_question = await games.progress_due(game_id, now=transition.snapshot.progression_deadline)
    assert next_question.snapshot.status == "active"
    assert next_question.snapshot.bananza
    assert next_question.snapshot.question.sequence == 2
    active = {first, second} if all_terminal else {first, second, third}
    assert set(next_question.snapshot.question.eligible_player_ids) == active


@pytest.mark.parametrize("last_question", [False, True])
async def test_appeal_can_qualify_players_for_bananza_when_questions_remain(
    execution, last_question,
):
    database, fixture, stored, games, _ = execution
    async with database.transaction() as session:
        policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
            TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
        ))
        policy.default_parameters = {**policy.default_parameters,
                                     "correct_target": 1, "incorrect_target": 2}
    first, second, third = [p.telegram_user_id for p in fixture.inputs]
    snapshot = await games.create_game(stored.version_id, list(fixture.inputs),
                                       tournament_id=fixture.tournament_id)
    game_id = snapshot.id
    for player in (first, second, third):
        await games.join(game_id, player)
    await games.advance(game_id)
    for number, player in enumerate((first, second)):
        await games.advance(game_id)
        await games.buzz(game_id, player)
        await games.answer(game_id, player, f"Answer {number}")
    snapshot = (await games.advance(game_id)).snapshot
    if last_question:
        while snapshot.question.sequence < 7:
            closed = await games.progress_due(game_id, now=snapshot.buzz_deadline)
            snapshot = (await games.progress_due(
                game_id, now=closed.snapshot.progression_deadline,
            )).snapshot
    await games.buzz(game_id, third)
    snapshot = (await games.answer(game_id, third, "wrong")).snapshot
    assert not snapshot.bananza
    assert snapshot.phase == "intermission"
    snapshot = (await games.submit_appeal(game_id, third, {first, second, third})).snapshot
    for voter in (first, second):
        transition = await games.vote_appeal(game_id, snapshot.appeal.id, voter, approve=True)
    assert not transition.snapshot.bananza
    assert transition.events[-1]["kind"] == "appeal_score_corrected"
    snapshot = (await games.advance(game_id)).snapshot
    if last_question:
        assert snapshot.status == "finalized" and not snapshot.bananza
    else:
        assert snapshot.status == "active" and snapshot.bananza
        assert set(snapshot.question.eligible_player_ids) == {first, second, third}


async def test_appeal_overturns_decisive_win_before_bananza(execution):
    database, fixture, stored, games, _ = execution
    async with database.transaction() as session:
        policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
            TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
        ))
        policy.default_parameters = {**policy.default_parameters, "incorrect_target": 2}
    players = fixture.inputs[:2]
    first, second = [player.telegram_user_id for player in players]
    snapshot = await games.create_game(stored.version_id, list(players),
                                       tournament_id=fixture.tournament_id)
    game_id = snapshot.id
    for player in (first, second):
        await games.join(game_id, player)
    await games.advance(game_id)
    await games.advance(game_id)
    await games.buzz(game_id, first)
    await games.answer(game_id, first, "wrong")
    await games.buzz(game_id, second)
    await games.answer(game_id, second, "Answer 0")
    await games.advance(game_id)
    await games.buzz(game_id, first)
    await games.answer(game_id, first, "wrong")
    await games.buzz(game_id, second)
    snapshot = (await games.answer(game_id, second, "Answer 1")).snapshot
    assert [player.outcome for player in snapshot.participants] == ["lost", "won"]
    assert not snapshot.bananza
    appeal = (await games.submit_appeal(
        game_id, first, {first, second}, target_attempt_id=snapshot.question.attempts[-1].id,
    )).snapshot.appeal
    assert not (await games.progress_due(game_id, now=snapshot.progression_deadline)).accepted
    for voter in (first, second):
        transition = await games.vote_appeal(game_id, appeal.id, voter, approve=True)
    second_result = transition.snapshot.participants[1]
    assert second_result.outcome is None and second_result.winning_order is None
    assert second_result.score == {"correct": 1, "incorrect": 1}
    started = await games.progress_due(game_id, now=transition.snapshot.progression_deadline)
    assert not started.snapshot.bananza
    assert started.snapshot.question.sequence == 3
    assert started.snapshot.question.eligible_player_ids == (second,)


async def test_solo_bananza_and_old_completed_game_do_not_reopen_on_read(execution, monkeypatch):
    database, fixture, stored, games, _ = execution
    first = fixture.inputs[0].telegram_user_id
    snapshot = await games.create_game(stored.version_id, [fixture.inputs[0]],
                                       tournament_id=fixture.tournament_id)
    game_id = snapshot.id
    await games.join(game_id, first)
    await games.advance(game_id)
    await games.advance(game_id)
    await games.buzz(game_id, first)
    answered = await games.answer(game_id, first, "wrong")
    assert not answered.snapshot.bananza
    original = games._event

    async def fail_activation(session, game_id, kind, payload):
        if kind == "bananza_activated":
            raise RuntimeError("activation rollback")
        return await original(session, game_id, kind, payload)

    monkeypatch.setattr(games, "_event", fail_activation)
    with pytest.raises(RuntimeError, match="activation rollback"):
        await games.advance(game_id)
    recovered = await games.recover(game_id)
    assert not recovered.bananza
    assert recovered.participants[0].incorrect_count == 1
    assert recovered.question.sequence == 1
    monkeypatch.setattr(games, "_event", original)
    transition = await games.advance(game_id)
    assert transition.snapshot.bananza
    async with database.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(GameEventRecord).where(
            GameEventRecord.game_id == game_id, GameEventRecord.kind == "bananza_activated",
        )) == 1
    for _ in range(20):
        snapshot = await games.recover(game_id)
        if snapshot.status == "finalized":
            break
        await games.progress_due(game_id, now=snapshot.progression_deadline
                                 or snapshot.buzz_deadline)
    assert snapshot.status == "finalized"
    # Model a historical terminal game migrated with the conservative false default.
    async with database.transaction() as session:
        game = await session.get(GameRecord, game_id)
        game.bananza = False
    assert not (await games.recover(game_id)).bananza
    assert not (await games.progress_due(game_id)).accepted
    assert (await games.recover(game_id)).status == "finalized"


async def test_packet_block_prevents_direct_assignment_without_partial_fallback(execution):
    database, fixture, stored, games, _ = execution
    async with database.transaction() as session:
        session.add(PlayerPacketBlockRecord(player_id=fixture.players[0].id,
                                            packet_id=stored.logical_id))
    with pytest.raises(ValueError, match="insufficient_fresh_content"):
        await games.create_game(stored.version_id, list(fixture.inputs),
                                tournament_id=fixture.tournament_id)


@pytest.mark.parametrize("existing_reservation", [False, True])
async def test_consented_lobby_observer_burns_at_assignment_and_keeps_burn_after_cancel(
    execution, existing_reservation,
):
    database, fixture, stored, games, lobbies = execution
    first, second, third = fixture.inputs
    lobby = await lobbies.create_lobby(first, tournament_id=fixture.tournament_id)
    await lobbies.join(lobby.invitation_code, second)
    await lobbies.join(lobby.invitation_code, third, role="observer")
    await lobbies.select_packet(lobby.id, first.telegram_user_id, stored.logical_id)
    for player in (first, second):
        await lobbies.set_ready(lobby.id, player.telegram_user_id)
    with pytest.raises(ValueError, match="observer_confirmation_required"):
        await lobbies.start(lobby.id, first.telegram_user_id)
    async with database.sessions() as session:
        assert not list(await session.scalars(select(PlayerExposureClaimRecord).where(
            PlayerExposureClaimRecord.player_id.in_([p.id for p in fixture.players]),
        )))
    if existing_reservation:
        async with database.transaction() as session:
            units = await ADAPTERS.get("7o3x", 1).available_play_units(
                session, [PacketSelection(stored.version_id, 1)], [fixture.players[0].id],
            )
            claim = units[0].claims[-1]
            session.add(PlayerExposureClaimRecord(
                player_id=fixture.players[2].id, packet_version_id=stored.version_id,
                claim_namespace=claim.namespace, claim_id=claim.identity, state="reserved",
            ))
    await lobbies.set_role(lobby.id, third.telegram_user_id, "observer", confirm_fresh=True)
    for player in (first, second):
        await lobbies.set_ready(lobby.id, player.telegram_user_id)
    snapshot = (await lobbies.start(lobby.id, first.telegram_user_id)).game
    game_id = snapshot.id
    assert len(snapshot.observers) == 1 and len(snapshot.participants) == 2
    async with database.sessions() as session:
        assert len(list(await session.scalars(select(PlayerExposureClaimRecord).where(
            PlayerExposureClaimRecord.game_id == game_id,
            PlayerExposureClaimRecord.state == "burnt",
        )))) == (20 if existing_reservation else 21)
    cancelled = await games.abandon_player(game_id, first.telegram_user_id)
    assert cancelled.snapshot.status == "cancelled"
    assert cancelled.events[0]["payload"]["claims_burnt"] is True
    assert not cancelled.snapshot.observers[0].active
    async with database.sessions() as session:
        assert set(await session.scalars(select(PlayerExposureClaimRecord.state).where(
            PlayerExposureClaimRecord.player_id.in_([p.id for p in fixture.players]),
        ))) == {"burnt"}


async def test_post_assignment_observer_burn_is_immediate_and_permanent(execution):
    database, fixture, stored, games, _ = execution
    first, _, third = fixture.inputs
    snapshot = await games.create_game(stored.version_id, [first],
                                       tournament_id=fixture.tournament_id)
    assert (await games.observe(snapshot.id, third.telegram_user_id)).confirmation_required
    observation = await games.observe(snapshot.id, third.telegram_user_id, confirm_fresh=True)
    assert observation.joined and observation.fresh_content_count == 7
    await games.stop_observing(snapshot.id, third.telegram_user_id)
    async with database.sessions() as session:
        claims = list(await session.scalars(select(PlayerExposureClaimRecord).where(
            PlayerExposureClaimRecord.game_id == snapshot.id,
            PlayerExposureClaimRecord.player_id == fixture.players[2].id,
        )))
        assert len(claims) == 7 and all(c.state == "burnt" for c in claims)


@pytest.mark.parametrize("completed", [False, True])
async def test_late_overturn_restores_eligibility_winning_order_and_completed_results(
    execution, completed,
):
    database, fixture, stored, games, _ = execution
    async with database.transaction() as session:
        policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
            TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
        ))
        policy.default_parameters = {**policy.default_parameters,
                                     "correct_target": 1, "incorrect_target": 2}
        policy.policies = {**policy.policies, "appeal_escalation_enabled": True}
    first, second, third = [p.telegram_user_id for p in fixture.inputs]
    snapshot = await games.create_game(stored.version_id, list(fixture.inputs),
                                       tournament_id=fixture.tournament_id)
    game_id = snapshot.id
    for player in (first, second, third):
        await games.join(game_id, player)
    await games.advance(game_id)
    await games.advance(game_id)
    await games.buzz(game_id, first)
    snapshot = (await games.answer(game_id, first, "Answer 0")).snapshot
    first_win = snapshot.participants[0].winning_order
    snapshot = (await games.submit_appeal(game_id, second, {first, second, third})).snapshot
    appeal_id = snapshot.appeal.id
    # The terminal winner remains in the policy-defined electorate.
    for voter in (first, second):
        await games.vote_appeal(game_id, appeal_id, voter, approve=False)
    await games.choose_appeal_escalation(game_id, appeal_id, second, escalate=True)
    await games.submit_appeal_commentary(game_id, appeal_id, second, "Please review")
    await games.advance(game_id)
    await games.buzz(game_id, second)
    snapshot = (await games.answer(game_id, second, "Answer 1")).snapshot
    second_win = snapshot.participants[1].winning_order
    assert first_win < second_win
    await games.advance(game_id)
    games = PersistentGameService(database, rulesets=RULESETS, content_adapters=ADAPTERS)
    if completed:
        for _ in range(20):
            snapshot = await games.recover(game_id)
            if snapshot.status == "completed":
                break
            await games.progress_due(game_id, now=snapshot.progression_deadline
                                     or snapshot.buzz_deadline)
        assert snapshot.status == "completed" and snapshot.rating_pending
        async with database.sessions() as session:
            assert not list(await session.scalars(select(RulesetRatingLedgerRecord).where(
                RulesetRatingLedgerRecord.game_id == game_id,
            )))
    snapshot = (await games.decide_escalated_appeal(
        appeal_id, fixture.manager.id, approve=True,
    )).snapshot
    assert snapshot.participants[0].score == {"correct": 0, "incorrect": 1}
    assert snapshot.participants[0].outcome is None
    assert snapshot.participants[0].winning_order is None
    assert snapshot.participants[1].winning_order == second_win
    if not completed:
        assert first in snapshot.question.eligible_player_ids
        assert second not in snapshot.question.eligible_player_ids
        await games.buzz(game_id, first)
        snapshot = (await games.answer(game_id, first, "Answer 2")).snapshot
        assert snapshot.participants[0].winning_order > second_win
        for _ in range(20):
            if snapshot.status == "finalized":
                break
            snapshot = (await games.progress_due(
                game_id, now=snapshot.progression_deadline or snapshot.buzz_deadline,
            )).snapshot
    assert snapshot.status == "finalized"
    assert snapshot.participants[1].place == 1
    assert snapshot.participants[0].place == (3 if completed else 2)
    async with database.sessions() as session:
        result = await session.get(GameResultRecord, (game_id, fixture.players[0].id))
        assert result.correct_count == (0 if completed else 1)
        assert result.incorrect_count == 1
        assert result.winning_order == snapshot.participants[0].winning_order


async def test_flat_reveal_buzz_arbitration_persisted_deadlines_and_scheduler(execution):
    database, fixture, stored, games, _ = execution
    async with database.transaction() as session:
        policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
            TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
        ))
        policy.default_parameters = {**policy.default_parameters, "ready_delay": 2,
                                     "message_delay": 1, "question_token_delay": 1,
                                     "question_token_target_chars": 8,
                                     "buzz_timer_countdown_delay": 2}
    snapshot = await games.create_game(stored.version_id, list(fixture.inputs),
                                       tournament_id=fixture.tournament_id)
    game_id = snapshot.id
    for player in fixture.inputs:
        snapshot = (await games.join(game_id, player.telegram_user_id)).snapshot
    deadline = snapshot.progression_deadline
    assert not (await games.progress_due(
        game_id, now=deadline - timedelta(microseconds=1),
    )).accepted
    games = PersistentGameService(database, rulesets=RULESETS, content_adapters=ADAPTERS)
    assert (await games.recover(game_id)).progression_deadline == deadline
    snapshot = (await games.progress_due(game_id, now=deadline)).snapshot
    started = await games.progress_due(game_id, now=snapshot.progression_deadline)
    # The numbered question header is its own message: with a configured message
    # delay the reveal routine (and therefore buzz/answer deadlines) waits for it.
    assert [event["kind"] for event in started.events] == ["question_started"]
    assert started.events[0]["payload"]["sequence"] == 1
    assert started.snapshot.progression_stage == "question_reveal_start"
    assert started.snapshot.question.revealed_token_count == 0
    assert started.snapshot.buzz_deadline is None
    assert started.snapshot.answer_deadline is None
    assert not (await games.progress_due(
        game_id, now=started.snapshot.progression_deadline - timedelta(microseconds=1),
    )).accepted
    snapshot = (await games.progress_due(
        game_id, now=started.snapshot.progression_deadline
    )).snapshot
    assert snapshot.question.revealed_token_count == 1
    assert not snapshot.question.fully_announced
    assert snapshot.question.source_packet_version_id == stored.version_id
    assert snapshot.question.source_position == 1
    transitions = await asyncio.gather(*(
        games.buzz(game_id, player.telegram_user_id) for player in fixture.inputs[:2]
    ))
    assert sum(t.accepted for t in transitions) == 1
    snapshot = await games.recover(game_id)
    assert snapshot.answer_deadline and not snapshot.progression_deadline
    snapshot = (await games.progress_due(game_id, now=snapshot.answer_deadline)).snapshot
    assert sum(p.incorrect_count for p in snapshot.participants) == 1
    assert snapshot.question.sequence == 1 and snapshot.phase == "question"
    snapshot = (await games.progress_due(game_id, now=snapshot.progression_deadline)).snapshot
    assert snapshot.question.fully_announced and snapshot.progression_stage == "buzz_timer_start"
    assert snapshot.buzz_deadline is None
    await AutomaticJobScheduler(database, DurableJobQueue(database)).reconcile()
    async with database.sessions() as session:
        job = await session.scalar(select(DurableJobRecord).where(
            DurableJobRecord.kind == "game.deadline",
            DurableJobRecord.deduplication_key == AutomaticJobScheduler._key(
                "game", game_id, snapshot.progression_deadline,
            ),
        ))
        assert job is not None and job.scheduled_at == snapshot.progression_deadline
    snapshot = (await games.progress_due(game_id, now=snapshot.progression_deadline)).snapshot
    assert snapshot.buzz_deadline and snapshot.progression_deadline is None
    snapshot = (await games.progress_due(game_id, now=snapshot.buzz_deadline)).snapshot
    assert snapshot.phase == "intermission" and snapshot.question.sequence == 1
    assert snapshot.progression_stage == "next_question"
    assert not (await games.progress_due(
        game_id, now=snapshot.progression_deadline - timedelta(microseconds=1),
    )).accepted


@pytest.mark.parametrize("message_delay", [0, 2])
async def test_flat_question_number_headers_are_spaced_by_message_delay(
    execution, message_delay
):
    """Each numbered question header precedes its reveal routine by message_delay."""
    database, fixture, stored, games, _ = execution
    async with database.transaction() as session:
        policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
            TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
        ))
        policy.default_parameters = {**policy.default_parameters, "ready_delay": 0,
                                     "message_delay": message_delay,
                                     "question_token_delay": 1,
                                     "question_token_target_chars": 8,
                                     "between_questions_delay": 0}
    first = fixture.inputs[0]
    snapshot = await games.create_game(stored.version_id, list(fixture.inputs),
                                       tournament_id=fixture.tournament_id)
    game_id = snapshot.id
    for player in fixture.inputs:
        snapshot = (await games.join(game_id, player.telegram_user_id)).snapshot
    started = await games.progress_due(game_id, now=snapshot.progression_deadline)
    assert [event["kind"] for event in started.events] == ["game_started"]
    header = await games.progress_due(game_id, now=started.snapshot.progression_deadline)
    kinds = [event["kind"] for event in header.events]
    assert kinds[0] == "question_started"
    assert header.events[0]["payload"]["sequence"] == 1
    if message_delay:
        assert kinds == ["question_started"]
        assert header.snapshot.question.revealed_token_count == 0
        # Nobody can buzz into an unrevealed question while the header is pending.
        with pytest.raises(ValueError):
            await games.buzz(game_id, first.telegram_user_id)
        assert not (await games.progress_due(
            game_id,
            now=header.snapshot.progression_deadline - timedelta(microseconds=1),
        )).accepted
        snapshot = (await games.progress_due(
            game_id, now=header.snapshot.progression_deadline
        )).snapshot
    else:
        assert "question_token_revealed" in kinds
        snapshot = header.snapshot
    assert snapshot.question.revealed_token_count == 1
    assert (await games.buzz(game_id, first.telegram_user_id)).accepted
    closed = (await games.answer(game_id, first.telegram_user_id, "Answer 0")).snapshot
    assert closed.phase == "intermission"
    second = await games.progress_due(game_id, now=closed.progression_deadline)
    kinds = [event["kind"] for event in second.events]
    assert next(
        event for event in second.events if event["kind"] == "question_started"
    )["payload"]["sequence"] == 2
    if message_delay:
        assert kinds == ["question_started"]
        assert second.snapshot.question.revealed_token_count == 0
        assert (await games.progress_due(
            game_id, now=second.snapshot.progression_deadline
        )).snapshot.question.revealed_token_count == 1
    else:
        assert "question_token_revealed" in kinds
        assert second.snapshot.question.revealed_token_count == 1


@pytest.mark.parametrize("state", ["reserved", "burnt"])
async def test_question_conflict_for_one_player_leaves_other_questions_fresh(execution, state):
    database, fixture, stored, games, lobbies = execution
    async with database.transaction() as session:
        units = await ADAPTERS.get("7o3x", 1).available_play_units(
            session, [PacketSelection(stored.version_id, 1)], [p.id for p in fixture.players],
        )
        claim = units[0].claims[-1]
        session.add(PlayerExposureClaimRecord(
            player_id=fixture.players[1].id, packet_version_id=stored.version_id,
            claim_namespace=claim.namespace, claim_id=claim.identity, state=state,
        ))
        policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
            TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
        ))
        policy.default_parameters = {**policy.default_parameters, "question_count": 7}
    with pytest.raises(ValueError, match="insufficient_fresh_content"):
        await games.create_game(stored.version_id, list(fixture.inputs),
                                tournament_id=fixture.tournament_id)
    first, second, _ = fixture.inputs
    lobby = await lobbies.create_lobby(first, tournament_id=fixture.tournament_id)
    await lobbies.join(lobby.invitation_code, second)
    lobby = await lobbies.select_packet(lobby.id, first.telegram_user_id, stored.logical_id)
    assert {
        "code": "insufficient_fresh_content",
        "details": {"required": 7, "available": 6, "unit": "question"},
    } in lobby.validation_violations


@pytest.mark.parametrize("policy_value", ["one", "any"])
async def test_lobby_assigns_configured_questions_across_policy_allowed_packets(
    execution, policy_value,
):
    database, fixture, stored, _, lobbies = execution
    content = FlatPacket("Second packet", tuple(
        Question(f"Different question {i}", f"Different answer {i}", "") for i in range(3)
    ))
    packets = PacketAdminService(database, rulesets=RULESETS)
    other, assignment = await publish_flat(database, fixture, packets, content)
    async with database.transaction() as session:
        policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
            TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
        ))
        policy.default_parameters = {**policy.default_parameters, "question_count": 8}
        policy.policies = {**policy.policies, "packets_per_lobby": policy_value}
        row = await session.get(TournamentPacketAssignmentRecord, assignment.id)
        row.playable_by_members = True
    creator = fixture.inputs[0]
    lobby = await lobbies.create_lobby(creator, tournament_id=fixture.tournament_id)
    await lobbies.select_packet(lobby.id, creator.telegram_user_id, stored.logical_id)
    lobby = await lobbies.select_packet(lobby.id, creator.telegram_user_id, other.logical_id)
    if policy_value == "one":
        assert any(v["code"] == "tournament_packet_limit_exceeded"
                   for v in lobby.validation_violations)
        with pytest.raises(ValueError, match="tournament_packet_limit_exceeded"):
            await lobbies.start(lobby.id, creator.telegram_user_id)
        return
    await lobbies.set_ready(lobby.id, creator.telegram_user_id)
    game = (await lobbies.start(lobby.id, creator.telegram_user_id)).game
    async with database.sessions() as session:
        rounds = list(await session.scalars(select(QuestionRoundRecord).where(
            QuestionRoundRecord.game_id == game.id,
        ).order_by(QuestionRoundRecord.sequence)))
        assert len(rounds) == 8
        assert {row.source_packet_version_id for row in rounds} == {
            stored.version_id, other.version_id,
        }
        claim_count = await session.scalar(
            select(func.count()).select_from(PlayerExposureClaimRecord).where(
                PlayerExposureClaimRecord.game_id == game.id,
            )
        )
        assert claim_count == 8


async def test_flat_execution_enforces_parameter_capacity_and_ladder_only(execution):
    database, fixture, stored, games, _ = execution
    async with database.transaction() as session:
        policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
            TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
        ))
        policy.default_parameters = {**policy.default_parameters, "maximum_players": 2}
    with pytest.raises(ValueError, match="ruleset_player_limit_exceeded"):
        await games.create_game(stored.version_id, list(fixture.inputs),
                                tournament_id=fixture.tournament_id)
    async with database.transaction() as session:
        tournament = await session.get(TournamentRecord, fixture.tournament_id)
        ladder_version_id = tournament.type_version_id
        tournament.type_version_id = await session.scalar(select(TournamentTypeVersionRecord.id)
                                                         .where(TournamentTypeVersionRecord.key
                                                                == "classic",
                                                                TournamentTypeVersionRecord.version
                                                                == 1))
    try:
        async with database.sessions() as session:
            with pytest.raises(ValueError, match="Ladder tournaments only"):
                await TournamentService(database, rulesets=RULESETS).context(
                    session, fixture.tournament_id,
                )
    finally:
        # Never leave an impossible classic+7o3x pin in the shared database: the
        # durable notification reconciliation parses every active tournament.
        async with database.transaction() as session:
            tournament = await session.get(TournamentRecord, fixture.tournament_id)
            tournament.type_version_id = ladder_version_id


async def test_late_acceptance_neutralizes_earlier_win_and_restores_current_opportunity(execution):
    database, fixture, stored, games, _ = execution
    async with database.transaction() as session:
        policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
            TournamentPolicyVersionRecord.tournament_id == fixture.tournament_id,
        ))
        policy.policies = {**policy.policies, "appeal_escalation_enabled": True}
    first, second, third = [p.telegram_user_id for p in fixture.inputs]
    snapshot = await games.create_game(stored.version_id, list(fixture.inputs),
                                       tournament_id=fixture.tournament_id)
    game_id = snapshot.id
    for player in (first, second, third):
        await games.join(game_id, player)
    await games.advance(game_id)
    await games.advance(game_id)
    await games.buzz(game_id, first)
    await games.answer(game_id, first, "wrong")
    await games.buzz(game_id, second)
    snapshot = (await games.answer(game_id, second, "Answer 0")).snapshot
    snapshot = (await games.submit_appeal(
        game_id, first, {first, second, third}, target_attempt_id=snapshot.question.attempts[0].id,
    )).snapshot
    appeal_id = snapshot.appeal.id
    for voter in (first, second):
        await games.vote_appeal(game_id, appeal_id, voter, approve=False)
    await games.choose_appeal_escalation(game_id, appeal_id, first, escalate=True)
    await games.submit_appeal_commentary(game_id, appeal_id, first, "Please review")
    await games.advance(game_id)
    await games.buzz(game_id, second)
    snapshot = (await games.answer(game_id, second, "Answer 1")).snapshot
    assert snapshot.participants[0].outcome == "lost"
    assert snapshot.participants[1].outcome == "won"
    await games.advance(game_id)
    snapshot = (await games.decide_escalated_appeal(
        appeal_id, fixture.manager.id, approve=True,
    )).snapshot
    assert snapshot.question.sequence == 3  # No replay or fabricated answers.
    assert set(snapshot.question.eligible_player_ids) == {first, second, third}
    assert all(p.outcome is None for p in snapshot.participants)
    assert [p.correct_count for p in snapshot.participants] == [1, 1, 0]
    assert all(p.incorrect_count == 0 and p.winning_order is None for p in snapshot.participants)
    async with database.sessions() as session:
        attempts = list(await session.scalars(select(AnswerAttemptRecord).join(
            QuestionRoundRecord, QuestionRoundRecord.id == AnswerAttemptRecord.round_id,
        ).where(QuestionRoundRecord.game_id == game_id)))
        assert len(attempts) == 3 and sum(a.neutralized for a in attempts) == 1
    await games.buzz(game_id, second)
    snapshot = (await games.answer(game_id, second, "Answer 2")).snapshot
    assert snapshot.participants[1].outcome == "won"


async def test_assigned_flat_game_retains_revision_after_published_correction(execution):
    database, fixture, stored, games, _ = execution
    first = fixture.inputs[0].telegram_user_id
    snapshot = await games.create_game(stored.version_id, list(fixture.inputs),
                                       tournament_id=fixture.tournament_id)
    game_id = snapshot.id
    async with database.sessions() as session:
        assignment = await session.scalar(select(TournamentPacketAssignmentRecord).where(
            TournamentPacketAssignmentRecord.tournament_id == fixture.tournament_id,
            TournamentPacketAssignmentRecord.packet_id == stored.logical_id,
        ))
    packets = PacketAdminService(database, rulesets=RULESETS)
    editor = await edit(packets, fixture, assignment)
    editor["packet"]["questions"][0]["answer"] = "Corrected official answer"
    await save(packets, fixture, assignment, editor, {"questions.0.answer": "correction"})
    for player in fixture.inputs:
        await games.join(game_id, player.telegram_user_id)
    await games.advance(game_id)
    await games.advance(game_id)
    await games.buzz(game_id, first)
    snapshot = (await games.answer(game_id, first, "Answer 0")).snapshot
    assert snapshot.question.revealed_answer == "Answer 0"
    assert snapshot.question.source_packet_version_id == stored.version_id
    assert snapshot.participants[0].score == {"correct": 1, "incorrect": 0}
