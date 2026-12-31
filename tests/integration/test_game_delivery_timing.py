"""Exercise real delivery receipts and gameplay deadlines with a controlled clock."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import select
from test_telegram_gameplay_integration import act, assigned_game, flat_assigned_game
from test_telegram_gameplay_integration import database_url as database_url

from sitg_bot.application.protocol import ApplicationProtocolClient
from sitg_bot.bot.game_delivery import GameDelivery
from sitg_bot.bot.i18n import LocalizationService
from sitg_bot.server import ConsoleApplicationServer
from sitg_bot.services.persistent_game import PersistentGameService
from sitg_bot.services.telegram_game import TelegramGameService
from sitg_bot.storage.database import Database
from sitg_bot.storage.models import GameRecord, OutboxEventRecord, TelegramGameViewRecord

pytestmark = pytest.mark.integration


async def reading_game(
    database, monkeypatch, *, instantaneous=False, token_delay=0.6, target_chars=5, flat=False,
    incorrect_target=3,
):
    if flat:
        fixture, games, game_id = await flat_assigned_game(
            database, player_count=2, incorrect_target=incorrect_target,
        )
        opening_settings = {"message_delay": 1, "between_questions_delay": 3}
    else:
        fixture, game_id = await assigned_game(database, 2)
        games = PersistentGameService(database)
        opening_settings = {
            "game_start_to_first_theme_delay": 0, "theme_to_first_question_delay": 0,
            "question_cost_announcement_delay": 1,
        }
    async with database.transaction() as session:
        game = await session.get(GameRecord, game_id)
        game.assignment_plan = {**game.assignment_plan, "parameters": {
            **game.assignment_plan["parameters"], **opening_settings, "ready_delay": 0,
            "question_token_target_chars": 10 if flat else target_chars,
            "question_token_delay": 0 if instantaneous else token_delay,
            "buzz_timer_countdown_delay": 0.4, "buzz_timeout": 2, "answer_timeout": 3,
        }}
    service = TelegramGameService(database)
    if not flat:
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
    if flat:
        assert (await games.progress_due(game_id)).accepted
        start = await latest("game_started")
        for index in range(2):
            await deliver(start, index)
        Clock.advance(1)
        assert (await games.progress_due(game_id)).accepted
        opening = await latest("question_started")
        Clock.advance(10)
        waiting = await games.progress_due(game_id)
        assert not waiting.accepted
        assert waiting.snapshot.progression_deadline > Clock.current
    else:
        for _ in range(10):
            view = await service.view(fixture.inputs[0].telegram_user_id, game_id)
            if view["phase"] == "question":
                break
            await games.progress_due(game_id)
        opening = await latest("question_cost_announced")
    await deliver(opening, 0)
    Clock.advance(0.3)
    await deliver(opening, 1)
    Clock.advance(0.99)
    assert not (await games.progress_due(game_id)).accepted
    Clock.advance(0.01)
    assert (await games.progress_due(game_id)).accepted
    first = await latest("question_token_revealed")
    Clock.advance(10)
    assert not (await games.progress_due(game_id)).accepted
    await deliver(first, 0)
    expected_text = "Delivery" if flat else "Question"
    if instantaneous:
        expected_text = "Delivery question 0 ✅" if flat else "Question 10 ✅"
    assert bot.send_message.await_args.args[1] == expected_text
    return SimpleNamespace(
        fixture=fixture, game_id=game_id, service=service, games=games, clock=Clock,
        bot=bot, delivery=delivery, deliver=deliver, latest=latest, first=first,
    )


async def test_delivery_receipt_schedules_50ms_chunk_without_polling_game_jobs(
    database_url, monkeypatch,
):
    database = Database(database_url)
    credential = "fast-reveal-test-credential-32chars"
    server = ConsoleApplicationServer(database, application_client_token=credential)
    client = None
    try:
        state = await reading_game(database, monkeypatch, token_delay=0.05, target_chars=1)
        monkeypatch.setattr("sitg_bot.server.datetime", state.clock)
        # Serve the real adapter protocol with no durable-job polling running.
        server._server = await asyncio.start_server(server._handle_client, "127.0.0.1", 0)
        client = ApplicationProtocolClient(
            "127.0.0.1", server.bound_port, client_name="timing-test",
            channel="telegram_bot", credential=credential, bot_id=1, environment="test",
        )
        await client.connect()
        scheduled = asyncio.get_running_loop().create_future()
        original_schedule = server._schedule_reveal

        def capture_schedule(game_id, reveal_at):
            original_schedule(game_id, reveal_at)
            if not scheduled.done():
                scheduled.set_result(reveal_at)

        monkeypatch.setattr(server, "_schedule_reveal", capture_schedule)
        delivery = GameDelivery(state.bot, LocalizationService(), client, None)
        async with asyncio.timeout(5):
            await delivery({
                "recipient_telegram_user_id": state.fixture.inputs[1].telegram_user_id,
                "game_id": str(state.game_id), "sequence": state.first,
            })
            reveal_at = await scheduled
            assert reveal_at == state.clock.current + timedelta(milliseconds=50)
            state.bot.edit_message_text.assert_not_awaited()
            state.clock.advance(0.051)
            await client.outbox_ready.wait()
        final = await state.latest("question_token_revealed")
        assert final > state.first
        for player_index in range(2):
            await state.deliver(final, player_index)
        assert [edit.args[0] for edit in state.bot.edit_message_text.await_args_list] == [
            "Question 10 ✅", "Question 10 ✅",
        ]
    finally:
        if client is not None:
            await client.close()
        await server.close()
        await database.close()


@pytest.mark.parametrize("outcome", ["buzz_timeout", "answer_in_time", "answer_timeout"])
@pytest.mark.parametrize("flat", [False, True], ids=["SI", "7o3x"])
async def test_delayed_reveal_preserves_full_buzz_and_answer_windows(
    database_url, monkeypatch, outcome, flat,
):
    database = Database(database_url)
    try:
        state = await reading_game(database, monkeypatch, flat=flat)
        clock, games, game_id = state.clock, state.games, state.game_id
        clock.advance(0.2)
        assert not (await games.progress_due(game_id)).accepted
        await state.deliver(state.first, 1)
        reveal_at = clock.current + timedelta(seconds=0.6)
        clock.advance(0.59)
        assert not (await games.progress_due(game_id)).accepted
        clock.advance(0.01)
        assert (await games.progress_due(game_id, expected_reveal_at=reveal_at)).accepted
        final = await state.latest("question_token_revealed")
        clock.advance(20)
        assert not (await games.progress_due(game_id)).accepted
        assert not (await games.expire(game_id)).accepted
        await state.deliver(final, 0)
        await state.deliver(final, 1)
        assert state.bot.edit_message_text.await_args.args[0] == (
            "Delivery question 0 ✅" if flat else "Question 10 ✅"
        )
        games = PersistentGameService(database)  # A restarted worker uses the durable receipts.
        clock.advance(0.39)
        assert not (await games.progress_due(game_id)).accepted
        clock.advance(0.01)
        assert not (await games.progress_due(game_id, expected_reveal_at=reveal_at)).accepted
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
        answer = "Delivery answer 0" if flat else "answer 10"
        result = await games.answer(game_id, state.fixture.inputs[0].telegram_user_id, answer)
        assert result.accepted is (outcome == "answer_in_time")
        if flat and result.accepted:
            completed = await state.latest("question_completed")
            clock.advance(10)
            assert not (await games.progress_due(game_id)).accepted
            for index in range(2):
                await state.deliver(completed, index)
            clock.advance(2.99)
            assert not (await games.progress_due(game_id)).accepted
            clock.advance(0.01)
            assert (await games.progress_due(game_id)).accepted
    finally:
        await database.close()


@pytest.mark.parametrize("second_delivery_fails", [False, True])
@pytest.mark.parametrize("flat", [False, True], ids=["SI", "7o3x"])
async def test_two_wrong_answers_leave_full_appeal_window_after_delivery(
    database_url, monkeypatch, second_delivery_fails, flat,
):
    database = Database(database_url)
    try:
        state = await reading_game(database, monkeypatch, flat=flat)
        game_id, clock, service = state.game_id, state.clock, state.service
        first, second = state.fixture.inputs
        initial = await service.view(first.telegram_user_id, game_id)
        round_id = initial["question"]["round_id"]
        assert not initial["question"]["fully_announced"]
        assert (await act(service, first, game_id, "buzz", round_id=round_id))["accepted"]
        await state.deliver(await state.latest("player_buzzed"), 0)
        assert (await act(
            service, first, game_id, "answer", round_id=round_id, text="wrong",
        ))["accepted"]
        verdict = await state.latest("answer_judged")
        for index in range(2):
            await state.deliver(verdict, index)
        clock.advance(0.6)
        assert (await state.games.progress_due(game_id)).accepted
        final = await state.latest("question_token_revealed")
        for index in range(2):
            await state.deliver(final, index)
        clock.advance(0.4)
        assert (await state.games.progress_due(game_id)).snapshot.buzz_deadline is not None
        assert (await act(service, second, game_id, "buzz", round_id=round_id))["accepted"]
        await state.deliver(await state.latest("player_buzzed"), 1)
        assert (await act(
            service, second, game_id, "answer", round_id=round_id, text="also wrong",
        ))["accepted"]

        completed = await state.latest("question_completed")
        clock.advance(4)  # The configured 3-second window would have expired before delivery.
        games = PersistentGameService(database)
        waiting = await games.progress_due(game_id)
        assert not waiting.accepted
        assert waiting.snapshot.progression_deadline > clock.current  # Durable worker will recheck.
        await state.deliver(completed, 0)
        expected_answer = "Delivery answer 0" if flat else "answer 10"
        assert expected_answer in state.bot.send_message.await_args.args[1]
        clock.advance(1)
        if second_delivery_fails:
            async with database.transaction() as session:
                failed = await session.scalar(select(OutboxEventRecord).where(
                    OutboxEventRecord.aggregate_id == game_id,
                    OutboxEventRecord.aggregate_sequence == completed,
                    OutboxEventRecord.partition_key
                    == f"telegram:chat:{second.telegram_user_id}",
                ))
                failed.status = "failed"
                failed.failed_at = clock.current
            expected_deadline = clock.current + timedelta(seconds=2)
        else:
            await state.deliver(completed, 1)
            expected_deadline = clock.current + timedelta(seconds=3)
        assert not (await games.progress_due(game_id)).accepted
        view = await service.view(first.telegram_user_id, game_id)
        assert view["progression_deadline"] == expected_deadline
        clock.advance((expected_deadline - clock.current).total_seconds() - 0.01)
        assert not (await games.progress_due(game_id)).accepted
        assert len(view["appeal_targets"]) == 1
        target = view["appeal_targets"][0]
        assert target["submitted_answer"] == "wrong"
        assert (await act(
            service, first, game_id, "appeal", round_id=round_id, target_id=target["id"],
        ))["accepted"]
    finally:
        await database.close()


async def test_bananza_notice_waits_for_answer_and_delays_next_question(
    database_url, monkeypatch,
):
    database = Database(database_url)
    try:
        state = await reading_game(
            database, monkeypatch, flat=True, instantaneous=True, incorrect_target=1,
        )
        games, game_id, clock = state.games, state.game_id, state.clock
        await state.deliver(state.first, 1)
        clock.advance(0.4)
        assert (await games.progress_due(game_id)).accepted
        for index, player in enumerate(state.fixture.inputs):
            assert (await games.buzz(game_id, player.telegram_user_id)).accepted
            await state.deliver(await state.latest("player_buzzed"), index)
            answered = await games.answer(game_id, player.telegram_user_id, "wrong")
            assert answered.accepted and not answered.snapshot.bananza
        completed = await state.latest("question_completed")
        clock.advance(5)
        assert not (await games.progress_due(game_id)).accepted
        for index in range(2):
            await state.deliver(completed, index)
            assert "Delivery answer 0" in state.bot.send_message.await_args.args[1]
        clock.advance(2.99)
        assert not (await games.progress_due(game_id)).accepted
        clock.advance(0.01)
        activation = await games.progress_due(game_id)
        assert [event["kind"] for event in activation.events] == ["bananza_activated"]
        assert activation.snapshot.question.sequence == 1
        notice = activation.events[0]["sequence"]

        clock.advance(2)
        games = PersistentGameService(database)
        assert not (await games.progress_due(game_id)).accepted
        await state.deliver(notice, 0)
        clock.advance(0.5)
        await state.deliver(notice, 1)
        view = await state.service.view(state.fixture.inputs[1].telegram_user_id, game_id)
        assert state.bot.send_message.await_args.args[1] == LocalizationService().text(
            "flow.bananza_activated", view["locale"],
        )
        clock.advance(0.99)
        assert not (await games.progress_due(game_id)).accepted
        clock.advance(0.01)
        header = await games.progress_due(game_id)
        assert [event["kind"] for event in header.events] == ["question_started"]
        assert header.snapshot.question.sequence == 2
        await state.deliver(header.events[0]["sequence"], 1)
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
