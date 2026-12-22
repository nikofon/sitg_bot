"""Exercise real delivery receipts and gameplay deadlines with a controlled clock."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import select
from test_telegram_gameplay_integration import act, assigned_game
from test_telegram_gameplay_integration import database_url as database_url

from sitg_bot.bot.game_delivery import GameDelivery
from sitg_bot.bot.i18n import LocalizationService
from sitg_bot.services.persistent_game import PersistentGameService
from sitg_bot.services.telegram_game import TelegramGameService
from sitg_bot.storage.database import Database
from sitg_bot.storage.models import GameRecord, OutboxEventRecord, TelegramGameViewRecord

pytestmark = pytest.mark.integration


async def reading_game(database, monkeypatch, *, instantaneous=False):
    fixture, game_id = await assigned_game(database, 2)
    async with database.transaction() as session:
        game = await session.get(GameRecord, game_id)
        game.assignment_plan = {**game.assignment_plan, "parameters": {
            **game.assignment_plan["parameters"],
            "ready_delay": 0, "game_start_to_first_theme_delay": 0,
            "theme_to_first_question_delay": 0, "question_cost_announcement_delay": 1,
            "question_token_target_chars": 5,
            "question_token_delay": 0 if instantaneous else 0.6,
            "buzz_timer_countdown_delay": 0.4, "buzz_timeout": 2, "answer_timeout": 3,
        }}
    service = TelegramGameService(database)
    games = PersistentGameService(database)
    for player in fixture.inputs:
        await act(service, player, game_id, "join")

    class Clock(datetime):
        current = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            value = cls.fromtimestamp(cls.current.timestamp(), UTC)
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

        @classmethod
        def advance(cls, seconds):
            cls.current += timedelta(seconds=seconds)

    monkeypatch.setattr("sitg_bot.services.persistent_game.datetime", Clock)
    monkeypatch.setattr("sitg_bot.services.telegram_game.datetime", Clock)
    monkeypatch.setattr("sitg_bot.bot.game_delivery.time", SimpleNamespace(
        time=lambda: Clock.current.timestamp(),
    ))
    for _ in range(10):
        view = await service.view(fixture.inputs[0].telegram_user_id, game_id)
        if view["phase"] == "question":
            break
        await games.progress_due(game_id)
    assert view["phase"] == "question"

    async def request(method, **params):
        chat = params.pop("telegram_user_id")
        target = UUID(params.pop("game_id"))
        if method == "telegram.game.delivery":
            return await service.delivery(chat, target)
        if method == "telegram.game.record":
            return await service.record_delivery(chat, target, **params)
        raise AssertionError(method)

    next_id = 100

    async def send(*args, **kwargs):
        nonlocal next_id
        next_id += 1
        return SimpleNamespace(message_id=next_id)

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send), edit_message_text=AsyncMock())
    delivery = GameDelivery(
        bot, LocalizationService(), SimpleNamespace(request=request), None,
    )

    async def deliver(sequence, player_index):
        await delivery({
            "recipient_telegram_user_id": fixture.inputs[player_index].telegram_user_id,
            "game_id": str(game_id), "sequence": sequence,
        })

    async def latest(kind):
        events = await games.events(game_id)
        return next(e["sequence"] for e in reversed(events) if e["kind"] == kind)

    for player in fixture.inputs:
        await service.record_delivery(
            player.telegram_user_id, game_id,
            key="_delivery_timing", value={"enabled": True},
        )
    cost = await latest("question_cost_announced")
    await deliver(cost, 0)
    Clock.advance(0.3)
    await deliver(cost, 1)
    Clock.advance(0.99)
    assert not (await games.progress_due(game_id)).accepted
    Clock.advance(0.01)
    assert (await games.progress_due(game_id)).accepted
    first = await latest("question_token_revealed")
    Clock.advance(10)
    assert not (await games.progress_due(game_id)).accepted
    await deliver(first, 0)
    assert bot.send_message.await_args.args[1] == (
        "Question 10 ✅" if instantaneous else "Question"
    )
    return SimpleNamespace(
        fixture=fixture, game_id=game_id, service=service, games=games, clock=Clock,
        bot=bot, delivery=delivery, deliver=deliver, latest=latest, first=first,
    )


@pytest.mark.parametrize("outcome", ["buzz_timeout", "answer_in_time", "answer_timeout"])
async def test_delayed_reveal_preserves_full_buzz_and_answer_windows(
    database_url, monkeypatch, outcome,
):
    database = Database(database_url)
    try:
        state = await reading_game(database, monkeypatch)
        clock, games, game_id = state.clock, state.games, state.game_id
        clock.advance(0.2)
        assert not (await games.progress_due(game_id)).accepted
        await state.deliver(state.first, 1)
        clock.advance(0.59)
        assert not (await games.progress_due(game_id)).accepted
        clock.advance(0.01)
        assert (await games.progress_due(game_id)).accepted
        final = await state.latest("question_token_revealed")
        clock.advance(20)
        assert not (await games.progress_due(game_id)).accepted
        assert not (await games.expire(game_id)).accepted
        await state.deliver(final, 0)
        await state.deliver(final, 1)
        assert state.bot.edit_message_text.await_args.args[0] == "Question 10 ✅"
        games = PersistentGameService(database)  # A restarted worker uses the durable receipts.
        clock.advance(0.39)
        assert not (await games.progress_due(game_id)).accepted
        clock.advance(0.01)
        assert (await games.progress_due(game_id)).accepted
        view = await state.service.view(state.fixture.inputs[0].telegram_user_id, game_id)
        deadline = view["buzz_deadline"]
        assert deadline == clock.current + timedelta(seconds=2)
        # Replayed receipts must not restart a window.
        clock.advance(0.1)
        await state.service.record_delivery(
            state.fixture.inputs[0].telegram_user_id, game_id, sequence=final,
        )
        assert (await state.service.view(
            state.fixture.inputs[0].telegram_user_id, game_id,
        ))["buzz_deadline"] == deadline
        clock.advance(1.89)
        assert not (await games.progress_due(game_id)).accepted
        if outcome == "buzz_timeout":
            clock.advance(0.02)
            result = await games.buzz(game_id, state.fixture.inputs[0].telegram_user_id)
            assert not result.accepted
            assert result.snapshot.phase == "intermission"
            return
        assert (await games.buzz(game_id, state.fixture.inputs[0].telegram_user_id)).accepted
        buzz = await state.latest("player_buzzed")
        clock.advance(20)
        assert not (await games.progress_due(game_id)).accepted
        assert not (await games.expire(game_id)).accepted
        await state.deliver(buzz, 0)
        view = await state.service.view(state.fixture.inputs[0].telegram_user_id, game_id)
        assert view["answer_deadline"] == clock.current + timedelta(seconds=3)
        clock.advance(2.99 if outcome == "answer_in_time" else 3.01)
        result = await games.answer(game_id, state.fixture.inputs[0].telegram_user_id, "answer 10")
        assert result.accepted is (outcome == "answer_in_time")
    finally:
        await database.close()


async def test_buzz_during_reading_and_wrong_answer_resume_one_chunk_at_a_time(
    database_url, monkeypatch,
):
    database = Database(database_url)
    try:
        state = await reading_game(database, monkeypatch)
        games, game_id, clock = state.games, state.game_id, state.clock
        assert (await games.buzz(game_id, state.fixture.inputs[0].telegram_user_id)).accepted
        buzz = await state.latest("player_buzzed")
        await state.deliver(buzz, 0)
        result = await games.answer(game_id, state.fixture.inputs[0].telegram_user_id, "wrong")
        assert result.accepted
        verdict = await state.latest("answer_judged")
        clock.advance(20)
        assert not (await games.progress_due(game_id)).accepted
        await state.deliver(verdict, 0)
        await state.deliver(verdict, 1)
        clock.advance(0.59)
        assert not (await games.progress_due(game_id)).accepted
        clock.advance(0.01)
        assert (await games.progress_due(game_id)).accepted
        final = await state.latest("question_token_revealed")
        assert final > verdict
        await state.deliver(final, 0)
        assert state.bot.edit_message_text.await_args.args[0] == "Question 10 ✅"
    finally:
        await database.close()


async def test_terminal_delivery_failure_does_not_freeze_reading(database_url, monkeypatch):
    database = Database(database_url)
    try:
        state = await reading_game(database, monkeypatch)
        async with database.transaction() as session:
            failed = await session.scalar(select(OutboxEventRecord).where(
                OutboxEventRecord.aggregate_id == state.game_id,
                OutboxEventRecord.aggregate_sequence == state.first,
                OutboxEventRecord.partition_key
                == f"telegram:chat:{state.fixture.inputs[1].telegram_user_id}",
            ))
            failed.status = "failed"
            failed.failed_at = state.clock.current
        state.clock.advance(0.6)
        assert (await state.games.progress_due(state.game_id)).accepted
    finally:
        await database.close()


async def test_instantaneous_setting_keeps_one_frame_and_preserves_buzz_window(
    database_url, monkeypatch,
):
    database = Database(database_url)
    try:
        state = await reading_game(database, monkeypatch, instantaneous=True)
        events = await state.games.events(state.game_id)
        assert sum(e["kind"] == "question_token_revealed" for e in events) == 1
        await state.deliver(state.first, 1)
        state.clock.advance(0.4)
        result = await state.games.progress_due(state.game_id)
        assert result.accepted
        assert result.snapshot.buzz_deadline == state.clock.current + timedelta(seconds=2)
    finally:
        await database.close()


async def test_observer_backlog_does_not_delay_players(database_url, monkeypatch):
    database = Database(database_url)
    try:
        state = await reading_game(database, monkeypatch)
        await state.service.observe(
            state.fixture.manager.telegram_user_id, state.game_id, confirm_fresh=True,
        )
        async with database.transaction() as session:
            observer = await session.get(
                TelegramGameViewRecord, (state.game_id, state.fixture.manager.id),
            )
            observer.connected = True
            observer.messages = {"_delivery_timing": {"enabled": True}}
        await state.deliver(state.first, 1)
        state.clock.advance(0.6)
        assert (await state.games.progress_due(state.game_id)).accepted
        final = await state.latest("question_token_revealed")
        await state.deliver(final, 0)
        await state.deliver(final, 1)
        state.clock.advance(0.4)
        result = await state.games.progress_due(state.game_id)
        assert result.accepted
        assert result.snapshot.buzz_deadline == state.clock.current + timedelta(seconds=2)
    finally:
        await database.close()
