"""Authored regression tests; run explicitly (see docs/telegram-gameplay-validation.md)."""

import asyncio
import copy
import html
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import ForceReply, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove

from sitg_bot.application.contracts import ActionCode, GameActOperation
from sitg_bot.application.gateway import ACTION_POLICIES
from sitg_bot.application.protocol import RetryableDeliveryError
from sitg_bot.bot.app import configure_bot_commands
from sitg_bot.bot.game_delivery import GameDelivery
from sitg_bot.bot.handlers.game import (
    handle_game_appeal_pick,
    handle_game_command,
    handle_game_input,
    handle_game_keyboard,
    perform,
    report_command,
    request_appeal,
)
from sitg_bot.bot.i18n import LocalizationService
from sitg_bot.bot.presenters.game import (
    flat_questions_message,
    game_keyboard,
    join_message,
    plain_chunks,
    rating_message,
    score_text,
    start_message,
)
from sitg_bot.bot.presenters.render import telegram_keyboard
from sitg_bot.domain.game_settings import GameSettings

GAME = str(UUID(int=1))
ROUND = str(UUID(int=5))


async def test_exit_waits_for_inflight_delivery_and_stops_following_messages():
    bot, protocol, delivery = fixture()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delayed_send(*args, **kwargs):
        entered.set()
        await release.wait()
        return SimpleNamespace(message_id=101)

    bot.send_message.side_effect = delayed_send
    protocol.events = [event(1, "game_paused")]
    sending = asyncio.create_task(delivery.sync(42, GAME))
    await entered.wait()

    async def dismiss(*args, **kwargs):
        protocol.dismissed = True
        return {"accepted": True}

    backend = SimpleNamespace(game_delivery=delivery, game_action=AsyncMock(side_effect=dismiss))
    message = SimpleNamespace(chat=SimpleNamespace(id=42), message_id=123)
    leaving = asyncio.create_task(
        perform(message, backend, object(), view(), LocalizationService(), "en", "quit")
    )
    await asyncio.sleep(0)
    backend.game_action.assert_not_awaited()
    release.set()
    await sending
    assert await leaving
    protocol.events.append(event(2, "game_resumed"))
    await delivery.sync(42, GAME)
    assert bot.send_message.await_count == 1


async def test_report_requires_reviewable_confirmation_and_returns_receipt():
    snapshot = view(status="finalized", actions=["report"])
    backend, message, _ = handler_fixture(snapshot)
    backend.game_action.return_value = {"accepted": True, "receipt": {"report_id": "receipt-1"}}
    data = {}

    async def save(values):
        data.update(values)

    state = SimpleNamespace(
        set_state=AsyncMock(),
        set_data=AsyncMock(side_effect=save),
        get_data=AsyncMock(side_effect=lambda: dict(data)),
        clear=AsyncMock(),
    )
    await report_command(
        message,
        backend,
        object(),
        snapshot,
        LocalizationService(),
        "ru",
        state,
        "2 toxicity Details",
    )
    backend.game_action.assert_not_awaited()
    confirmation = backend.game_delivery.send.await_args.args[3]
    assert "Other &lt;b&gt;" in confirmation.text
    assert "Details" in confirmation.text and "/report confirm" in confirmation.text
    await report_command(
        message, backend, object(), snapshot, LocalizationService(), "ru", state, "confirm"
    )
    assert backend.game_action.await_args.kwargs["target_id"] == str(UUID(int=3))
    assert backend.game_action.await_args.kwargs["text"] == "Details"
    assert "receipt-1" in backend.game_delivery.send.await_args.args[3].text
    state.clear.assert_awaited_once()


async def test_cleanup_continues_past_messages_telegram_cannot_delete():
    bot, protocol, delivery = fixture()
    protocol.messages = {"old": {"ids": [1]}, "new": {"ids": [2]}}
    bot.delete_message.side_effect = [
        TelegramBadRequest(
            method=SendMessage(chat_id=42, text="x"), message="message can't be deleted"
        ),
        True,
    ]
    await delivery.cleanup(
        {"recipient_telegram_user_id": 42, "game_id": GAME, "message_ids": [1, 2]}
    )
    assert protocol.messages["_deleted"]["ids"] == [1, 2]


async def test_cleanup_uses_exit_snapshot_after_reconnection():
    bot, protocol, delivery = fixture()
    protocol.dismissed = False
    protocol.messages = {"question": {"ids": [200]}}
    await delivery.cleanup(
        {"recipient_telegram_user_id": 42, "game_id": GAME, "message_ids": [100, 101]}
    )
    assert [call.args[1] for call in bot.delete_message.await_args_list] == [100, 101]
    assert protocol.messages["question"]["ids"] == [200]


def view(**changes):
    return {
        "id": GAME,
        "viewer_id": str(UUID(int=2)),
        "status": "active",
        "phase": "question",
        "locale": "ru",
        "paused": False,
        "message_delay": 3.0,
        "actions": ["buzz", "pause", "appeal"],
        "dismissed": False,
        "messages": {},
        "participants": [
            {
                "id": str(UUID(int=2)),
                "name": "Me",
                "self": True,
                "score": 10,
                "place": None,
                "correct_points": 20,
            },
            {
                "id": str(UUID(int=3)),
                "name": "Other <b>",
                "self": False,
                "score": 10,
                "place": None,
                "correct_points": 10,
                "vote_reason": None,
            },
            {
                "id": str(UUID(int=4)),
                "name": "Third",
                "self": False,
                "score": 0,
                "place": None,
                "correct_points": 0,
                "vote_reason": "cooldown",
            },
        ],
        "question": {"round_id": ROUND, "text": "Visible <text>", "form": None},
        "appeal": None,
    } | changes


def event(sequence, kind, **parameters):
    return {"sequence": sequence, "kind": kind, "parameters": parameters}


class PresentationProtocol:
    def __init__(self, snapshot=None):
        self.view = snapshot or view()
        self.messages = {}
        self.sequence = 0
        self.events = []
        self.dismissed = False

    async def request(self, method, **values):
        if method == "telegram.game.delivery":
            return {
                "skip": self.dismissed,
                "view": copy.deepcopy(self.view),
                "messages": copy.deepcopy(self.messages),
                "events": [e for e in self.events if e["sequence"] > self.sequence][:100],
                "sequence": self.sequence,
            }
        if method == "telegram.game.presentation":
            return {"messages": copy.deepcopy(self.messages), "dismissed": self.dismissed}
        if method == "telegram.game.record":
            if "key" in values:
                self.messages[values["key"]] = copy.deepcopy(values["value"])
            if "sequence" in values:
                self.sequence = max(self.sequence, values["sequence"])
        return {}


def fixture(snapshot=None):
    protocol = PresentationProtocol(snapshot)
    counter = 100

    async def send(*args, **kwargs):
        nonlocal counter
        counter += 1
        return SimpleNamespace(message_id=counter)

    bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=send),
        edit_message_text=AsyncMock(),
        delete_message=AsyncMock(),
    )
    delivery = GameDelivery(bot, LocalizationService(), protocol, None)
    return bot, protocol, delivery


@pytest.mark.parametrize("delay", [0, 1.25])
async def test_cost_delivery_delay_survives_backlog_restart_and_cursor_retry(monkeypatch, delay):
    now = 1000.0
    monkeypatch.setattr("sitg_bot.bot.game_delivery.time.time", lambda: now)
    bot, protocol, delivery = fixture(view(
        timing_settings={"question_cost_announcement_delay": delay},
    ))
    protocol.events = [
        event(1, "question_cost_announced", round_id=ROUND, theme="Theme", value=10),
        event(2, "question_token_revealed", round_id=ROUND, text="Question text"),
    ]
    if delay:
        with pytest.raises(RetryableDeliveryError):
            await delivery.sync(42, GAME)
        assert bot.send_message.await_count == 1
        # Replay the cost event as if its cursor update failed after sending.
        protocol.sequence = 0
        now += 1
        restarted = GameDelivery(bot, LocalizationService(), protocol, None)
        with pytest.raises(RetryableDeliveryError):
            await restarted.sync(42, GAME)
        assert bot.send_message.await_count == 1
        now += 0.25
        await restarted.sync(42, GAME)
    else:
        await delivery.sync(42, GAME)
    assert protocol.sequence == 2
    assert bot.send_message.await_count == 2


async def test_failed_delay_and_cursor_write_reuses_original_delivery_time(monkeypatch):
    now = 1000.0
    monkeypatch.setattr("sitg_bot.bot.game_delivery.time.time", lambda: now)
    bot, protocol, delivery = fixture(view(timing_settings={"question_token_delay": 0.6}))
    protocol.events = [
        event(1, "question_token_revealed", round_id=ROUND, text="First"),
        event(2, "question_token_revealed", round_id=ROUND, text="First second"),
    ]
    request = protocol.request

    async def fail_once(method, **params):
        if method == "telegram.game.record" and params.get("key") == "_flow_delays":
            assert params["sequence"] == 1
            raise ConnectionError("Cursor write failed")
        return await request(method, **params)

    monkeypatch.setattr(protocol, "request", fail_once)
    with pytest.raises(ConnectionError, match="Cursor write failed"):
        await delivery.sync(42, GAME)
    assert protocol.sequence == 0
    assert "_flow_delays" not in protocol.messages
    bot.send_message.assert_awaited_once()

    monkeypatch.setattr(protocol, "request", request)
    restarted = GameDelivery(bot, LocalizationService(), protocol, None)
    now += 0.2
    with pytest.raises(RetryableDeliveryError) as error:
        await restarted.sync(42, GAME)
    assert error.value.retry_after_seconds == pytest.approx(0.4)
    assert protocol.sequence == 1
    bot.send_message.assert_awaited_once()
    bot.edit_message_text.assert_not_awaited()

    now += 0.4
    await restarted.sync(42, GAME)
    assert protocol.sequence == 2
    bot.edit_message_text.assert_awaited_once()


@pytest.mark.parametrize(
    "source,target,setting",
    [
        ("ready_countdown", "game_started", "ready_delay"),
        ("themes_announced", "theme_started", "game_start_to_first_theme_delay"),
        ("theme_started", "theme_commentary_announced", "theme_author_to_commentary_delay"),
        ("theme_started", "question_cost_announced", "theme_to_first_question_delay"),
        ("theme_commentary_announced", "question_cost_announced",
         "theme_commentary_to_question_delay"),
        ("question_completed", "question_cost_announced", "between_questions_delay"),
        ("question_completed", "theme_completed", "last_question_to_theme_complete_delay"),
        ("theme_completed", "scoreboard", "theme_complete_to_scoreboard_delay"),
        ("scoreboard", "theme_started", "between_themes_delay"),
        ("scoreboard", "game_completed", "message_delay"),
        ("question_token_revealed", "question_token_revealed", "question_token_delay"),
    ],
)
async def test_scheduled_message_delays_start_after_delivery(monkeypatch, source, target, setting):
    now = 1000.0
    monkeypatch.setattr("sitg_bot.bot.game_delivery.time.time", lambda: now)
    bot, protocol, delivery = fixture(view(timing_settings={setting: 2.5}))
    params = dict(
        round_id=ROUND, theme="Theme", value=10, name="Theme", position=1,
        commentary="Commentary", text="Question", answer="Answer", author="Author",
        themes=[{"name": "Theme"}], players=[], reason="theme_completed",
    )
    protocol.events = [event(1, source, **params)]
    await delivery.sync(42, GAME)
    calls = bot.send_message.await_count + bot.edit_message_text.await_count
    protocol.events.append(event(2, target, **{**params, "text": "More question"}))
    with pytest.raises(RetryableDeliveryError):
        await delivery.sync(42, GAME)
    assert protocol.sequence == 1
    assert bot.send_message.await_count + bot.edit_message_text.await_count == calls
    now += 2.5
    restarted = GameDelivery(bot, LocalizationService(), protocol, None)
    await restarted.sync(42, GAME)
    assert protocol.sequence == 2


async def test_cost_delay_starts_after_slow_telegram_send(monkeypatch):
    now = 1000.0
    monkeypatch.setattr("sitg_bot.bot.game_delivery.time.time", lambda: now)
    bot, protocol, delivery = fixture(view(
        timing_settings={"question_cost_announcement_delay": 1},
    ))
    send = bot.send_message.side_effect

    async def slow_send(*args, **kwargs):
        nonlocal now
        now += 5
        return await send(*args, **kwargs)

    bot.send_message.side_effect = slow_send
    protocol.events = [
        event(1, "question_cost_announced", round_id=ROUND, theme="Theme", value=10),
        event(2, "question_token_revealed", round_id=ROUND, text="Question text"),
    ]
    with pytest.raises(RetryableDeliveryError):
        await delivery.sync(42, GAME)
    assert bot.send_message.await_count == 1
    now += 1
    await delivery.sync(42, GAME)
    assert bot.send_message.await_count == 2


async def test_outbox_preserves_each_reveal_frame_and_fractional_spacing(monkeypatch):
    now = 1000.0
    monkeypatch.setattr("sitg_bot.bot.game_delivery.time.time", lambda: now)
    bot, protocol, delivery = fixture(view(
        timing_settings={"question_cost_announcement_delay": 1, "question_token_delay": 0.6},
    ))
    protocol.events = [
        event(1, "question_cost_announced", round_id=ROUND, theme="Theme", value=10),
        event(2, "question_token_revealed", round_id=ROUND, text="First"),
        event(3, "question_token_revealed", round_id=ROUND, text="First second"),
    ]
    payload = {"recipient_telegram_user_id": 42, "game_id": GAME, "sequence": 1}
    await delivery(payload)
    assert protocol.sequence == 1
    with pytest.raises(RetryableDeliveryError):
        await delivery({**payload, "sequence": 2})
    now += 1
    await delivery({**payload, "sequence": 2})
    assert protocol.sequence == 2
    assert bot.send_message.await_args.args[1] == "First"
    with pytest.raises(RetryableDeliveryError) as error:
        await delivery({**payload, "sequence": 3})
    assert error.value.retry_after_seconds == pytest.approx(0.6)
    now += 0.6
    restarted = GameDelivery(bot, LocalizationService(), protocol, None)
    await restarted({**payload, "sequence": 3})
    assert protocol.sequence == 3
    assert bot.edit_message_text.await_args.args[0] == "First second"
    assert bot.send_message.await_count == 2


async def test_reconnect_cost_delay_survives_restart(monkeypatch):
    now = 1000.0
    monkeypatch.setattr("sitg_bot.bot.game_delivery.time.time", lambda: now)
    question = {
        "round_id": ROUND, "text": "Visible question", "value": 10,
        "accepted_buzzer_id": None, "revealed_answer": None,
    }
    bot, protocol, delivery = fixture(view(
        question=question, timing_settings={"question_cost_announcement_delay": 1},
    ))
    protocol.events = [event(1, "player_reconnected", mine=True)]
    with pytest.raises(RetryableDeliveryError):
        await delivery.sync(42, GAME)
    assert bot.send_message.await_count == 2
    now += 1
    restarted = GameDelivery(bot, LocalizationService(), protocol, None)
    await restarted.sync(42, GAME)
    assert bot.send_message.await_count == 3
    assert bot.send_message.await_args.args[1] == question["text"]


@pytest.mark.parametrize("locale", ["en", "ru"])
def test_all_timing_settings_have_bot_labels(locale):
    localization = LocalizationService()
    for name in GameSettings.__dataclass_fields__:
        if name.endswith(("_delay", "_timeout")):
            assert localization.text(f"lobby.setting.{name}", locale).strip()


@pytest.mark.parametrize("locale", ["en", "ru"])
@pytest.mark.parametrize("mine", [False, True])
@pytest.mark.parametrize("kind", ["player_abandoned", "player_quit", "game_cancelled"])
async def test_player_leave_notice_identifies_player_for_others_once(locale, mine, kind):
    bot, protocol, delivery = fixture(view(locale=locale))
    protocol.events = [event(
        1, kind, name="Player <One>", mine=mine,
        reason="player_abandoned_before_theme_reveal",
    )]
    await delivery.sync(42, GAME)
    texts = [call.args[1] for call in bot.send_message.await_args_list]
    notice = LocalizationService().text("flow.player_left", locale, name="Player <One>")
    assert (notice in texts) is not mine
    if not mine:
        assert "&lt;One&gt;" in texts[0]
    if kind == "game_cancelled":
        assert LocalizationService().text("game.notice.game_cancelled", locale) in texts
    restarted = GameDelivery(bot, LocalizationService(), protocol, None)
    await restarted.sync(42, GAME)
    assert bot.send_message.await_count == len(texts)


@pytest.mark.parametrize("kind", ["appeal_resolved", "appeal_escalated"])
@pytest.mark.parametrize(
    "next_kind", ["question_cost_announced", "theme_completed", "game_finalized"]
)
async def test_appeal_delivery_delay_survives_restart(monkeypatch, kind, next_kind):
    now = 1000.0
    monkeypatch.setattr("sitg_bot.bot.game_delivery.time.time", lambda: now)
    bot, protocol, delivery = fixture()
    protocol.events = [
        event(1, kind, appeal_id=str(UUID(int=9)), approved=True),
        event(2, next_kind, theme="Theme", value=10, name="Theme"),
    ]
    with pytest.raises(RetryableDeliveryError):
        await delivery.sync(42, GAME)
    assert protocol.sequence == 1
    assert bot.send_message.await_count == 1
    restarted = GameDelivery(bot, LocalizationService(), protocol, None)
    now += 2
    with pytest.raises(RetryableDeliveryError):
        await restarted.sync(42, GAME)
    assert bot.send_message.await_count == 1
    now += 1
    await restarted.sync(42, GAME)
    assert protocol.sequence == 2
    assert bot.send_message.await_count > 1


def test_final_scores_include_both_rating_deltas():
    snapshot = view(
        rating_changes=[
            {
                "player_id": str(UUID(int=2)), "scope": scope,
                "before": 1500, "after": 1516, "delta": 16,
            }
            for scope in ("ruleset", "tournament")
        ]
    )
    text = score_text(snapshot, LocalizationService(), "ru", final=True)
    assert "Глобальный рейтинг: 1500.00 → 1516.00 (+16.00)" in text
    assert "Рейтинг турнира: 1500.00 → 1516.00 (+16.00)" in text


@pytest.mark.parametrize("locale", ["ru", "en"])
def test_reply_keyboard_layout_and_stable_join_callback(locale):
    keyboard = telegram_keyboard(game_keyboard())
    assert isinstance(keyboard, ReplyKeyboardMarkup)
    assert [[b.text for b in row] for row in keyboard.keyboard] == [["+"], ["||", "!"]]
    assert keyboard.is_persistent
    join = join_message(view(status="lobby"), LocalizationService(), locale)
    assert len(join.keyboard.rows) == 1
    assert join.keyboard.rows[0][0].callback_data == f"gamejoin:{UUID(GAME).hex}"
    if locale == "ru":
        assert html.unescape(join.text).startswith('Ваша игра создана, нажмите "Присоединиться"')
        assert "Игроки: Me, Other <b>, Third" in html.unescape(join.text)


def test_join_message_includes_tournament_packets_and_players():
    localization = LocalizationService()
    snapshot = view(status="lobby")
    snapshot["tournament_name"] = "<Cup>"
    snapshot["packet_names"] = ["Packet A", "Packet B"]
    join = join_message(snapshot, localization, "en")
    text = html.unescape(join.text)
    assert text.startswith('Your game has been created. Press "Join".')
    assert "Tournament: <Cup>" in text
    assert "Packets: Packet A, Packet B" in text
    assert "Players: Me, Other <b>, Third" in text


def test_final_scores_and_ratings_are_separate_and_preserve_shared_places():
    snapshot = view(status="finalized")
    for p in snapshot["participants"][:2]:
        p["place"] = 1.5
    text = score_text(snapshot, LocalizationService(), "ru", final=True)
    assert text.startswith("Финальный счёт:")
    assert text.count("1.5)") == 2
    assert "Other &lt;b&gt; Счёт: 10 Без минусов: 10" in text
    assert "/quit" in text
    vote = rating_message(snapshot, 1, LocalizationService(), "ru")
    assert [b.text for b in vote.keyboard.rows[0]] == ["👍", "👎"]
    assert all(len(b.callback_data.encode()) <= 64 for b in vote.keyboard.rows[0])
    assert rating_message(snapshot, 2, LocalizationService(), "ru").keyboard is None
    snapshot["participants"][1]["vote_reason"] = "voted"
    assert rating_message(snapshot, 1, LocalizationService(), "ru").keyboard is None


def test_long_questions_are_escaped_without_losing_text():
    text = "<&😀" * 4000
    chunks = plain_chunks(text)
    assert "".join(html.unescape(c) for c in chunks) == text
    assert all(len(html.unescape(c).encode("utf-16-le")) <= 8192 for c in chunks)


async def test_commands_remove_game_and_question_and_expose_results_and_report():
    bot = SimpleNamespace(set_my_commands=AsyncMock())
    await configure_bot_commands(bot, LocalizationService())
    for call in bot.set_my_commands.await_args_list:
        names = {c.command for c in call.args[0]}
        assert {"results", "report", "escalate", "quit"} <= names
        assert not {"game", "question", "vote", "players"} & names


def test_quit_is_a_typed_idempotent_game_action():
    operation = GameActOperation(action=ActionCode.GAME_ACT, game_id=UUID(GAME), command="quit")
    assert operation.command == "quit"
    assert ACTION_POLICIES[ActionCode.GAME_ACT].idempotency_required


async def test_join_is_sent_once_across_direct_sync_and_outbox_then_start_precedes_themes():
    bot, protocol, delivery = fixture(view(status="lobby"))
    protocol.events = [event(1, "game_created"), event(2, "players_assigned")]
    await delivery.sync(42, GAME)
    await delivery({"recipient_telegram_user_id": 42, "game_id": GAME})
    assert bot.send_message.await_count == 1
    protocol.view["status"] = "active"
    protocol.events += [
        event(3, "ready_countdown"),
        event(4, "game_started"),
        event(5, "themes_announced", themes=[{"name": "Theme"}]),
        event(6, "theme_started", position=1, name="Theme", author="Author"),
        event(7, "theme_commentary_announced", name="Theme", commentary="About the theme"),
        event(8, "question_cost_announced", round_id=ROUND, theme="Theme", value=10),
        event(9, "question_token_revealed", round_id=ROUND, text="First token"),
    ]
    await delivery.sync(42, GAME)
    texts = [c.args[1] for c in bot.send_message.await_args_list]
    assert len(texts) == 7
    assert texts[1].startswith("Все игроки присоединились.")
    assert isinstance(
        bot.send_message.await_args_list[1].kwargs["reply_markup"], ReplyKeyboardMarkup
    )
    assert texts[2] == "Темы игры:\n1) Theme"
    assert texts[3].startswith("Тема 1: <b>Theme</b>\nАвтор: Author")
    assert texts[4] == "Комментарий к теме: About the theme"
    assert texts[5] == "Тема: Theme\nВопрос за 10"
    assert texts[6] == "First token"
    assert all("Между вопросами" not in text for text in texts)


async def test_join_updates_existing_prompt_with_waiting_confirmation():
    snapshot = view(status="lobby")
    bot, protocol, delivery = fixture(snapshot)
    protocol.events = [event(1, "game_created"), event(2, "players_assigned")]
    await delivery.sync(42, GAME)
    message_id = protocol.messages["join"]["ids"][0]
    protocol.view["participants"][0]["joined"] = True
    protocol.events.append(event(3, "player_joined"))
    await delivery.sync(42, GAME)
    assert bot.send_message.await_count == 1
    assert "Вы присоединились" in bot.edit_message_text.await_args.args[0]
    assert "1/3" in bot.edit_message_text.await_args.args[0]
    assert bot.edit_message_text.await_args.kwargs["message_id"] == message_id
    assert bot.edit_message_text.await_args.kwargs["reply_markup"] is None


@pytest.mark.parametrize("accepted", [[], ["Alternative <one>", "A & B"]])
@pytest.mark.parametrize("reconnect", [False, True])
async def test_completed_answer_conditionally_displays_escaped_accepted_answers(
    accepted, reconnect,
):
    question = {
        "round_id": ROUND, "text": "Question", "value": 10,
        "accepted_buzzer_id": None, "revealed_answer": "Official",
        "commentary": "Comment", "author": "Author", "accepted_answers": accepted,
    }
    bot, protocol, delivery = fixture(view(question=question if reconnect else None))
    protocol.events = [
        event(1, "player_reconnected", mine=True) if reconnect else event(
            1, "question_completed", round_id=ROUND, text="Question", answer="Official",
            commentary="Comment", author="Author", accepted_answers=accepted,
        )
    ]
    await delivery.sync(42, GAME)
    text = "\n".join(call.args[1] for call in bot.send_message.await_args_list)
    assert ("Зачёт:" in text) == bool(accepted)
    if accepted:
        assert "Alternative &lt;one&gt;; A &amp; B" in text


@pytest.mark.parametrize("enabled", [True, False])
async def test_buzz_hides_question_wrong_answer_resumes_same_message_and_completion_reveals_it(
    enabled,
):
    bot, protocol, delivery = fixture(view(question_fully_read_indication=enabled))
    protocol.events = [event(1, "question_token_revealed", round_id=ROUND, text="First")]
    await delivery.sync(42, GAME)
    question_id = protocol.messages[f"question:{ROUND}:0"]["ids"][0]
    protocol.events += [event(2, "player_buzzed", round_id=ROUND, mine=True, form="Who?")]
    await delivery.sync(42, GAME)
    assert bot.edit_message_text.await_args.args[0] == "Вопрос скрыт"
    assert bot.edit_message_text.await_args.kwargs["message_id"] == question_id
    assert "<b>Who?</b>" in bot.send_message.await_args.args[1]
    assert isinstance(bot.send_message.await_args.kwargs["reply_markup"], ForceReply)
    assert protocol.messages["event:2"]["round_id"] == ROUND
    assert protocol.messages["event:2"]["kind"] == "answer"
    protocol.events += [
        event(
            3,
            "answer_judged",
            round_id=ROUND,
            mine=False,
            name="Me",
            answer="Wrong",
            timed_out=False,
            original_correct=False,
            revealed_text="First",
        )
    ]
    await delivery.sync(42, GAME)
    assert bot.edit_message_text.await_args.args[0] == "First"
    assert bot.edit_message_text.await_args.kwargs["message_id"] == question_id
    assert [c.args[1] for c in bot.send_message.await_args_list][-2:] == [
        "Me: Wrong",
        "Неправильный ответ!",
    ]
    protocol.events += [
        event(
            4,
            "question_completed",
            round_id=ROUND,
            text="First and remaining",
            answer="Official",
            commentary="Explanation",
            author="Author",
        )
    ]
    await delivery.sync(42, GAME)
    expected = "First and remaining" + (" ✅" if enabled else "")
    assert bot.edit_message_text.await_args.args[0] == expected
    assert bot.edit_message_text.await_args.kwargs["message_id"] == question_id
    assert bot.send_message.await_args.args[1] == (
        "Ответ: Official\nКомментарий: Explanation\nАвтор: Author"
    )
    assert sum("First" in c.args[1] for c in bot.send_message.await_args_list) == 1


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("fully_announced", [True, False])
async def test_question_indicator_during_reveal_and_after_wrong_answer(enabled, fully_announced):
    bot, protocol, delivery = fixture(view(question_fully_read_indication=enabled))
    protocol.events = [event(
        1, "question_token_revealed", round_id=ROUND, text="Question <text>",
        revealed_token_count=2 if fully_announced else 1, total_token_count=2,
    )]
    expected = "Question &lt;text&gt;" + (" ✅" if enabled and fully_announced else "")
    await delivery.sync(42, GAME)
    assert bot.send_message.await_args.args[1] == expected
    protocol.events.append(event(2, "player_buzzed", round_id=ROUND, mine=True, form="Who?"))
    await delivery.sync(42, GAME)
    assert bot.edit_message_text.await_args.args[0] == "Вопрос скрыт"
    protocol.events.append(event(
        3, "answer_judged", round_id=ROUND, mine=True, answer=None,
        timed_out=True, original_correct=False, revealed_text="Question <text>",
        fully_announced=fully_announced,
    ))
    await delivery.sync(42, GAME)
    assert bot.edit_message_text.await_args.args[0] == expected


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("fully_announced", [True, False])
@pytest.mark.parametrize("hidden", [True, False])
async def test_reconnected_question_keeps_indicator_only_when_fully_visible(
    enabled, fully_announced, hidden,
):
    bot, protocol, delivery = fixture(view(
        question_fully_read_indication=enabled,
        question={
            "round_id": ROUND, "text": "Question", "value": 10,
            "accepted_buzzer_id": "player" if hidden else None,
            "revealed_answer": None, "fully_announced": fully_announced,
        },
    ))
    protocol.events = [event(1, "player_reconnected", mine=True)]
    await delivery.sync(42, GAME)
    expected = "Вопрос скрыт" if hidden else "Question" + (
        " ✅" if enabled and fully_announced else ""
    )
    assert bot.send_message.await_args.args[1] == expected


@pytest.mark.parametrize("locale", ["en", "ru"])
@pytest.mark.parametrize("enabled", [True, False])
def test_start_explains_question_indicator_only_when_enabled(locale, enabled):
    localization = LocalizationService()
    message = start_message(view(question_fully_read_indication=enabled), localization, locale)
    explanation = localization.text("flow.question_fully_read_indication", locale)
    assert (explanation in message.text) is enabled
    assert ("✅" in message.text) is enabled
    assert (
        "not part of the question text" if locale == "en" else "не является частью текста вопроса"
    ) in explanation


@pytest.mark.parametrize(
    "timed_out,correct,expected", [(True, False, "Нет ответа!"), (False, True, "Ответ верный!")]
)
async def test_answer_verdicts(timed_out, correct, expected):
    bot, protocol, delivery = fixture()
    protocol.events = [
        event(
            1,
            "answer_judged",
            round_id=ROUND,
            mine=True,
            answer=None,
            timed_out=timed_out,
            original_correct=correct,
        )
    ]
    await delivery.sync(42, GAME)
    assert bot.send_message.await_args.args[1] == expected


async def test_reveals_are_not_merged_and_restart_reuses_question():
    bot, protocol, delivery = fixture()
    protocol.events = [
        event(1, "question_token_revealed", round_id=ROUND, text="One"),
        event(2, "question_token_revealed", round_id=ROUND, text="One two"),
    ]
    await delivery.sync(42, GAME)
    assert bot.send_message.await_count == 1
    assert bot.send_message.await_args.args[1] == "One"
    assert bot.edit_message_text.await_args.args[0] == "One two"
    protocol.events += [event(3, "player_buzzed", round_id=ROUND, mine=False, name="Other <b>")]
    restarted = GameDelivery(bot, LocalizationService(), protocol, None, "test_bot")
    await restarted.sync(42, GAME)
    assert bot.send_message.await_count == 2
    assert bot.send_message.await_args.args[1] == "Other &lt;b&gt; отбился!"
    assert bot.edit_message_text.await_args.args[0] == "Вопрос скрыт"
    await restarted.sync(42, GAME)
    assert bot.edit_message_text.await_count == 2
    assert bot.send_message.await_count == 2


@pytest.mark.parametrize("flat", [False, True], ids=["SI", "7o3x"])
async def test_pending_buzz_hides_visible_question_ahead_of_delayed_reveal(monkeypatch, flat):
    monkeypatch.setattr("sitg_bot.bot.game_delivery.time.time", lambda: 1000.0)
    make_view = flat_view if flat else view
    bot, protocol, delivery = fixture(make_view(timing_settings={"question_token_delay": 0.6}))
    protocol.events = [event(1, "question_token_revealed", round_id=ROUND, text="First")]
    await delivery.sync(42, GAME)
    protocol.view["question"]["accepted_buzzer_id"] = str(UUID(int=3))
    protocol.events.extend([
        event(2, "question_token_revealed", round_id=ROUND, text="First second"),
        event(3, "question_fully_announced"),
        event(4, "buzz_timer_started", seconds=10),
        event(5, "player_buzzed", round_id=ROUND, mine=False, name="Other"),
    ])
    payload = {"recipient_telegram_user_id": 42, "game_id": GAME, "sequence": 2}
    await delivery(payload)
    assert protocol.sequence == 2
    assert [call.args[0] for call in bot.edit_message_text.await_args_list] == ["Вопрос скрыт"]
    await delivery({**payload, "sequence": 5})
    assert protocol.sequence == 5
    assert bot.send_message.await_args.args[1] == "Other отбился!"
    bot.edit_message_text.assert_awaited_once()


async def test_queued_wrong_answer_does_not_restore_text_during_a_later_buzz():
    bot, protocol, delivery = fixture()
    protocol.events = [
        event(1, "question_token_revealed", round_id=ROUND, text="First"),
        event(2, "player_buzzed", round_id=ROUND, mine=False, name="Other"),
    ]
    await delivery.sync(42, GAME)
    protocol.events.extend([
        event(
            3, "answer_judged", round_id=ROUND, mine=True, answer=None, timed_out=False,
            original_correct=False, revealed_text="First",
        ),
        event(4, "player_buzzed", round_id=ROUND, mine=False, name="Third"),
    ])
    await delivery.sync(42, GAME)
    assert protocol.sequence == 4
    assert bot.send_message.await_args.args[1] == "Third отбился!"
    bot.edit_message_text.assert_not_awaited()


@pytest.mark.parametrize("locale", ["en", "ru"])
async def test_inactivity_notice_then_normal_results_survive_delivery_restart(locale):
    snapshot = view(locale=locale, status="finalized", phase="finished", actions=[])
    snapshot["participants"][0]["score"] = -10
    snapshot["participants"][0]["place"] = 3
    bot, protocol, delivery = fixture(snapshot)
    protocol.events = [
        event(1, "game_inactivity_closed"),
        event(2, "game_completed"),
        event(3, "game_finalized"),
    ]
    await delivery.sync(42, GAME)
    texts = [call.args[1] for call in bot.send_message.await_args_list]
    assert texts[0] == LocalizationService().text("game.notice.game_inactivity_closed", locale)
    assert texts[1] == score_text(snapshot, LocalizationService(), locale, final=True)
    assert "-10" in texts[1]
    assert "results" in protocol.messages
    count = bot.send_message.await_count
    edits = bot.edit_message_text.await_count
    await GameDelivery(bot, LocalizationService(), protocol, None).sync(42, GAME)
    assert bot.send_message.await_count == count
    assert bot.edit_message_text.await_count == edits


async def test_final_results_have_no_inline_controls_and_each_opponent_gets_a_rating_message():
    bot, protocol, delivery = fixture(view(status="finalized"))
    protocol.events = [event(1, "game_completed"), event(2, "game_finalized")]
    await delivery.sync(42, GAME)
    calls = bot.send_message.await_args_list
    assert len(calls) == 4
    assert calls[0].args[1].startswith("Финальный счёт:")
    assert isinstance(calls[0].kwargs["reply_markup"], ReplyKeyboardRemove)
    assert calls[1].args[1] == "Оцените своих оппонентов"
    assert calls[2].args[1] == "Other &lt;b&gt;"
    assert len(calls[2].kwargs["reply_markup"].inline_keyboard[0]) == 2


async def test_deleted_question_message_is_recreated_and_flood_wait_does_not_acknowledge():
    bot, protocol, delivery = fixture()
    protocol.messages[f"question:{ROUND}:0"] = {"ids": [100], "digest": "old"}
    protocol.events = [event(1, "question_token_revealed", round_id=ROUND, text="Updated")]
    bot.edit_message_text.side_effect = TelegramBadRequest(
        method=EditMessageText(text="x", chat_id=42, message_id=100),
        message="message to edit not found",
    )
    bot.send_message.side_effect = TelegramRetryAfter(
        method=SendMessage(chat_id=42, text="x"), message="flood", retry_after=3
    )
    with pytest.raises(RetryableDeliveryError) as error:
        await delivery({"recipient_telegram_user_id": 42, "game_id": GAME})
    assert error.value.retry_after_seconds == 3
    assert protocol.sequence == 0
    bot.send_message.side_effect = None
    bot.send_message.return_value = SimpleNamespace(message_id=200)
    await delivery.sync(42, GAME)
    assert protocol.messages[f"question:{ROUND}:0"]["ids"] == [200]
    assert protocol.sequence == 1


async def test_cleanup_is_durable_and_best_effort_and_dismissed_delivery_stops():
    bot, protocol, delivery = fixture()
    protocol.messages = {
        "question": {"ids": [100]},
        "input:101": {"ids": [101]},
        "answer": {"ids": [102]},
    }
    protocol.dismissed = True
    bot.delete_message.side_effect = [
        True,
        TelegramRetryAfter(
            method=SendMessage(chat_id=42, text="x"), message="flood", retry_after=1
        ),
    ]
    payload = {
        "recipient_telegram_user_id": 42, "game_id": GAME, "message_ids": [100, 101, 102]
    }
    with pytest.raises(RetryableDeliveryError):
        await delivery.cleanup(payload)
    assert protocol.messages["_deleted"]["ids"] == [100]
    bot.delete_message.side_effect = None
    await GameDelivery(bot, LocalizationService(), protocol, None).cleanup(payload)
    assert protocol.messages["_deleted"]["ids"] == [100, 101, 102]
    assert [c.args[1] for c in bot.delete_message.await_args_list] == [100, 101, 101, 102]
    protocol.events = [event(1, "game_completed")]
    await delivery(payload)
    bot.send_message.assert_not_awaited()


def handler_fixture(snapshot=None):
    snapshot = snapshot or view()
    backend = SimpleNamespace(
        game_view=AsyncMock(return_value=snapshot),
        game_action=AsyncMock(return_value={"accepted": True}),
        game_delivery=SimpleNamespace(track=AsyncMock(), send=AsyncMock(), sync=AsyncMock()),
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=42),
        message_id=123,
        reply_to_message=None,
        text="answer",
        answer=AsyncMock(),
    )
    navigation = SimpleNamespace(context="game", active_game=SimpleNamespace(id=UUID(GAME)))
    return backend, message, navigation


def appeal_choice_view():
    return view(appeal_targets=[
        {"id": str(UUID(int=10)), "player_id": str(UUID(int=2)),
         "submitted_answer": "My wrong answer", "original_correct": False},
        {"id": str(UUID(int=11)), "player_id": str(UUID(int=3)),
         "submitted_answer": "Credited answer", "original_correct": True},
    ])


async def test_appeal_offers_explicit_choices_for_own_wrong_and_other_correct_answer():
    snapshot = appeal_choice_view()
    backend, message, _ = handler_fixture(snapshot)
    claim = object()

    async def send_choices(*args, **kwargs):
        backend.game_action.assert_awaited_once_with(
            claim, game_id=UUID(GAME), command="appeal", round_id=ROUND,
        )

    backend.game_delivery.send.side_effect = send_choices
    assert not await request_appeal(
        message, backend, claim, snapshot, LocalizationService(), "ru"
    )
    call = backend.game_delivery.send.await_args
    model = call.args[3]
    assert "My wrong answer" in model.text and "Credited answer" in model.text
    buttons = [row[0] for row in model.keyboard.rows]
    assert [b.text for b in buttons] == ["1) зачесть отклонённый ответ", "2) снять зачтённый ответ"]
    assert [b.callback_data for b in buttons] == [
        f"appealpick:{UUID(a['id']).hex}" for a in snapshot["appeal_targets"]
    ]
    assert call.kwargs["round_id"] == ROUND


async def test_appeal_choices_are_not_shown_when_selection_is_rejected():
    snapshot = appeal_choice_view()
    backend, message, _ = handler_fixture(snapshot)
    backend.game_action.return_value = {"accepted": False, "reason": "question_changed"}
    assert not await request_appeal(
        message, backend, object(), snapshot, LocalizationService(), "en"
    )
    call = backend.game_delivery.send.await_args
    assert call.args[3].text == LocalizationService().text("game.denied.question_changed", "en")
    assert call.kwargs.get("kind") != "appeal"


@pytest.mark.parametrize("target_index", [0, 1])
async def test_single_appeal_target_is_submitted_without_prompt(target_index):
    snapshot = appeal_choice_view()
    snapshot["appeal_targets"] = [snapshot["appeal_targets"][target_index]]
    backend, message, _ = handler_fixture(snapshot)
    assert await request_appeal(message, backend, object(), snapshot, LocalizationService(), "en")
    backend.game_delivery.send.assert_not_awaited()
    assert backend.game_action.await_args.kwargs["target_id"] == snapshot["appeal_targets"][0]["id"]


@pytest.mark.parametrize("target_index,stale", [(0, False), (1, False), (1, True)])
async def test_appeal_choice_submits_selected_target_and_rejects_old_round(target_index, stale):
    snapshot = appeal_choice_view()
    snapshot["messages"] = {"choice": {
        "ids": [123], "kind": "appeal", "round_id": ROUND,
        "targets": [a["id"] for a in snapshot["appeal_targets"]],
    }}
    if stale:
        snapshot["question"]["round_id"] = str(UUID(int=99))
    backend, _, navigation = handler_fixture(snapshot)
    message = MagicMock(spec=Message)
    message.message_id, message.chat = 123, SimpleNamespace(id=42)
    message.edit_reply_markup = AsyncMock()
    target = snapshot["appeal_targets"][target_index]
    callback = SimpleNamespace(
        message=message, data=f"appealpick:{UUID(target['id']).hex}", answer=AsyncMock()
    )
    await handle_game_appeal_pick(
        callback, backend, object(), LocalizationService(), "en", navigation
    )
    if stale:
        backend.game_action.assert_not_awaited()
        assert callback.answer.await_args.kwargs["show_alert"]
    else:
        assert backend.game_action.await_args.kwargs["target_id"] == target["id"]
        assert backend.game_action.await_args.kwargs["round_id"] == ROUND
        message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)


async def test_reply_to_unrelated_message_is_not_an_answer():
    backend, message, navigation = handler_fixture()
    message.reply_to_message = SimpleNamespace(message_id=999)
    with pytest.raises(SkipHandler):
        await handle_game_input(message, backend, object(), LocalizationService(), "en", navigation)
    backend.game_action.assert_not_awaited()


async def test_prompt_round_survives_restart_and_is_never_replaced_by_current_round():
    snapshot = view()
    snapshot["messages"] = {"prompt": {"ids": [42], "kind": "answer", "round_id": ROUND}}
    snapshot["question"]["round_id"] = str(UUID(int=6))
    backend, message, navigation = handler_fixture(snapshot)
    message.reply_to_message = SimpleNamespace(message_id=42)
    await handle_game_input(message, backend, object(), LocalizationService(), "en", navigation)
    assert backend.game_action.await_args.kwargs["round_id"] == ROUND


async def test_keyboard_buzz_is_bound_to_delivered_question_not_unseen_next_question():
    snapshot = view(messages={"screen": {"round_id": ROUND}})
    snapshot["question"]["round_id"] = str(UUID(int=6))
    backend, message, navigation = handler_fixture(snapshot)
    message.text = "+"
    await handle_game_keyboard(message, backend, object(), LocalizationService(), "en", navigation)
    assert backend.game_action.await_args.kwargs["command"] == "buzz"
    assert backend.game_action.await_args.kwargs["round_id"] == ROUND


@pytest.mark.parametrize("raced", [False, True])
async def test_rejected_buzz_explains_other_player_is_answering(raced):
    snapshot = view(actions=["buzz"] if raced else [])
    snapshot["participants"][0].update(active=True, joined=True)
    snapshot["question"]["accepted_buzzer_id"] = str(UUID(int=3))
    backend, message, navigation = handler_fixture(snapshot)
    message.text = "+"
    backend.game_action.return_value = {"accepted": False, "reason": "another_answering"}
    await handle_game_keyboard(message, backend, object(), LocalizationService(), "en", navigation)
    assert "Another player has already buzzed" in backend.game_delivery.send.await_args.args[3].text
    if not raced:
        backend.game_action.assert_not_awaited()


async def test_commands_after_exit_do_not_resolve_a_historical_game():
    backend, message, navigation = handler_fixture()
    navigation.context, navigation.active_game = "menu", None
    message.text = "/results"
    await handle_game_command(
        message, backend, object(), LocalizationService(), "en", navigation, SimpleNamespace(), None
    )
    backend.game_view.assert_not_awaited()
    backend.game_action.assert_not_awaited()


@pytest.mark.parametrize("available", [False, True])
async def test_themes_command_requires_revealed_themes(available):
    snapshot = view(actions=["themes"] if available else [])
    snapshot["themes"] = [{"name": "First <theme>"}, {"name": "Second"}]
    backend, message, navigation = handler_fixture(snapshot)
    message.text = "/themes"
    await handle_game_command(
        message, backend, object(), LocalizationService(), "en", navigation, SimpleNamespace(), None
    )
    text = backend.game_delivery.send.await_args.args[3].text
    if available:
        assert "1) First &lt;theme&gt;\n2) Second" in text
    else:
        assert "First" not in text
    backend.game_action.assert_not_awaited()


@pytest.mark.parametrize("locale", ["en", "ru"])
@pytest.mark.parametrize("status", ["lobby", "active", "finalized"])
async def test_score_command_shows_only_missing_connections(locale, status):
    snapshot = view(status=status, actions=[])
    for player in snapshot["participants"]:
        player.update(joined=True, active=True, score=0)
    missing = snapshot["participants"][1]
    missing.update(joined=status != "lobby", active=status == "lobby")
    if status != "lobby":
        missing["score"] = 50
    backend, message, navigation = handler_fixture(snapshot)
    message.text = "/score"
    localization = LocalizationService()
    await handle_game_command(
        message, backend, object(), localization, locale, navigation, SimpleNamespace(), None
    )
    text = backend.game_delivery.send.await_args.args[3].text
    connected_line = next(line for line in text.splitlines() if "Me" in line)
    assert connected_line == localization.text(
        "flow.score_line", locale, rank=1 if status == "lobby" else 2,
        name="Me", score=0, correct=20,
    )
    missing_line = next(line for line in text.splitlines() if "Other &lt;b&gt;" in line)
    if status == "lobby":
        assert missing_line == localization.text(
            "game.score_not_connected", locale, rank=2, name="Other <b>"
        )
    else:
        assert "50" in missing_line
        disconnected = localization.text("game.score_disconnected", locale)
        assert (disconnected in missing_line) == (status == "active")
    backend.game_action.assert_not_awaited()


async def test_score_command_and_scoreboard_sort_descending():
    snapshot = view()
    for player, score in zip(snapshot["participants"], [-20, 50, 10], strict=True):
        player["score"] = score
    backend, message, navigation = handler_fixture(snapshot)
    message.text = "/score"
    await handle_game_command(
        message, backend, object(), LocalizationService(), "en", navigation, SimpleNamespace(), None
    )
    text = backend.game_delivery.send.await_args.args[3].text
    names = [html.escape(p["name"]) for p in snapshot["participants"]]
    assert text.index(names[1]) < text.index(names[2]) < text.index(names[0])
    bot, protocol, delivery = fixture(snapshot)
    delivery.bot_username = "test_bot"
    protocol.events = [event(1, "scoreboard", players=[
        {"name": p["name"], "score": p["score"], "player_id": p["id"]}
        for p in snapshot["participants"]
    ])]
    await delivery.sync(42, GAME)
    text = bot.send_message.await_args.args[1]
    assert text.index(names[1]) < text.index(names[2]) < text.index(names[0])
    assert text.count('<a href="https://t.me/test_bot/profiles?startapp=player_') == 3


def flat_participants():
    return [
        {
            "id": str(UUID(int=2)), "name": "Me", "self": True, "joined": True, "active": True,
            "is_chair": False, "place": None, "vote_reason": None,
            "score": {"correct": 3, "incorrect": 1},
            "correct_count": 3, "incorrect_count": 1,
            "outcome": None, "winning_order": None,
        },
        {
            "id": str(UUID(int=3)), "name": "Rival", "self": False, "joined": True, "active": True,
            "is_chair": False, "place": None, "vote_reason": None,
            "score": {"correct": 7, "incorrect": 0},
            "correct_count": 7, "incorrect_count": 0,
            "outcome": "won", "winning_order": 9,
        },
        {
            "id": str(UUID(int=4)), "name": "Third", "self": False, "joined": True, "active": True,
            "is_chair": False, "place": None, "vote_reason": None,
            "score": {"correct": 1, "incorrect": 3},
            "correct_count": 1, "incorrect_count": 3,
            "outcome": "lost", "winning_order": None,
        },
    ]


def question_started_event(sequence, number, total=12, round_id=ROUND):
    # The flat payload carries the ordered question number under "sequence".
    return {
        "sequence": sequence,
        "kind": "question_started",
        "parameters": {"round_id": str(round_id), "sequence": number, "total": total},
    }


def flat_view(**changes):
    base = view(
        ruleset="7o3x",
        ruleset_version=1,
        targets={"correct": 7, "incorrect": 3},
        question_total=12,
        theme=None,
        themes=[],
        timing_settings={},
        participants=flat_participants(),
        question={
            "round_id": ROUND, "sequence": 3, "value": None, "text": "Visible <text>",
            "form": None, "accepted_buzzer_id": None, "revealed_answer": None,
            "revealed_token_count": 1, "total_token_count": 2, "fully_announced": False,
        },
    )
    base.update(changes)
    return base


@pytest.mark.parametrize("locale", ["en", "ru"])
async def test_flat_start_sends_rules_outline_and_packet_size_without_themes(locale):
    snapshot = flat_view(locale=locale)
    bot, protocol, delivery = fixture(snapshot)
    protocol.events = [event(1, "game_started")]
    await delivery.sync(42, GAME)
    texts = [call.args[1] for call in bot.send_message.await_args_list]
    localization = LocalizationService()
    assert len(texts) == 3
    # 1) participants and controls, without the rules explanation or a theme list.
    assert texts[0] == start_message(snapshot, LocalizationService(), locale).text
    assert "/themes" not in texts[0]
    assert localization.text("flow.started", locale, players="") not in texts[0]
    # 2) the short rules outline carries the effective snapshotted targets.
    assert texts[1] == localization.text(
        "flow.flat_rules", locale, correct=7, incorrect=3
    )
    # 3) the assigned packet size replaces the SI theme list.
    assert texts[2] == localization.text(
        "flow.flat_questions.other" if locale == "en" else "flow.flat_questions.many",
        locale, count=12,
    )
    assert "theme" not in texts[2].lower()
    # The buzz/pause/appeal keyboard is installed for flat participants too.
    markup = bot.send_message.await_args_list[0].kwargs["reply_markup"]
    assert isinstance(markup, ReplyKeyboardMarkup)
    # A retried batch replays from the ledger without duplicate beginning messages.
    sent = bot.send_message.await_count
    protocol.sequence = 0
    restarted = GameDelivery(bot, LocalizationService(), protocol, None)
    await restarted.sync(42, GAME)
    assert bot.send_message.await_count == sent


@pytest.mark.parametrize(
    "total,form", [(1, "one"), (4, "few"), (12, "many")]
)
def test_flat_packet_size_message_uses_the_real_question_count(total, form):
    snapshot = flat_view(locale="ru", question_total=total)
    text = flat_questions_message(snapshot, LocalizationService(), "ru").text
    assert text == LocalizationService().plural("flow.flat_questions", "ru", total)
    assert text == LocalizationService().text(f"flow.flat_questions.{form}", "ru", count=total)
    assert str(total) in text


async def test_flat_rules_outline_uses_nondefault_configured_targets():
    snapshot = flat_view(locale="en", targets={"correct": 5, "incorrect": 2})
    bot, protocol, delivery = fixture(snapshot)
    protocol.events = [event(1, "ready_countdown")]
    await delivery.sync(42, GAME)
    texts = [call.args[1] for call in bot.send_message.await_args_list]
    assert texts[1] == LocalizationService().text(
        "flow.flat_rules", "en", correct=5, incorrect=2
    )
    assert " 7 " not in texts[1] and "7 correct" not in texts[1]


@pytest.mark.parametrize("locale", ["en", "ru"])
async def test_flat_question_number_is_its_own_ordered_value_free_message(locale):
    bot, protocol, delivery = fixture(flat_view(locale=locale))
    protocol.events = [question_started_event(1, 4)]
    await delivery.sync(42, GAME)
    assert bot.send_message.await_count == 1
    text = bot.send_message.await_args.args[1]
    assert text == LocalizationService().text(
        "flow.flat_question_number", locale, number=4
    )
    assert "№4" in text and "12" not in text
    assert "theme" not in text.lower()


async def test_flat_headers_advance_without_a_delay_when_none_is_configured():
    bot, protocol, delivery = fixture(flat_view(locale="en"))
    protocol.events = [question_started_event(1, 1)]
    await delivery.sync(42, GAME)
    assert bot.send_message.await_args.args[1] == "Question №1"
    # Without a configured message delay the reveal frames are never gated.
    protocol.events.append(event(
        2, "question_token_revealed", round_id=ROUND, text="Part",
        revealed_token_count=1, total_token_count=2,
    ))
    protocol.events.append(event(
        3, "question_token_revealed", round_id=ROUND, text="Part two",
        revealed_token_count=2, total_token_count=2,
    ))
    await delivery.sync(42, GAME)
    assert protocol.sequence == 3
    protocol.events.append(question_started_event(4, 2, round_id=UUID(int=6)))
    protocol.events.append(event(
        5, "question_token_revealed", round_id=UUID(int=6), text="Second question",
        revealed_token_count=1, total_token_count=1,
    ))
    await delivery.sync(42, GAME)
    assert protocol.sequence == 5
    texts = [call.args[1] for call in bot.send_message.await_args_list]
    assert "Question №2" in texts
    # The header always precedes the question text of the same round.
    header_index = texts.index("Question №2")
    assert any(text.startswith("Second question") for text in texts[header_index + 1:])
    # A cursor retry replays the ledger without duplicate headers or reveals.
    sent = bot.send_message.await_count
    protocol.sequence = 0
    restarted = GameDelivery(bot, LocalizationService(), protocol, None)
    await restarted.sync(42, GAME)
    assert bot.send_message.await_count == sent
    assert protocol.sequence == 5


async def test_flat_late_header_delivery_spaces_each_reveal_chunk(monkeypatch):
    """The visible header delay is measured from actual delivery, not the backend event."""
    now = 1000.0
    monkeypatch.setattr("sitg_bot.bot.game_delivery.time.time", lambda: now)
    bot, protocol, delivery = fixture(flat_view(
        locale="en",
        timing_settings={"message_delay": 2.5, "question_token_delay": 0.6},
    ))
    protocol.events = [
        question_started_event(1, 1),
        event(
            2, "question_token_revealed", round_id=ROUND, text="Part",
            revealed_token_count=1, total_token_count=2,
        ),
        event(
            3, "question_token_revealed", round_id=ROUND, text="Part two",
            revealed_token_count=2, total_token_count=2,
        ),
    ]
    # A flood wait postpones the header far past the backend reveal deadline.
    bot.send_message.side_effect = TelegramRetryAfter(
        method=SendMessage(chat_id=42, text="x"), message="flood", retry_after=5
    )
    with pytest.raises(RetryableDeliveryError):
        await delivery({"recipient_telegram_user_id": 42, "game_id": GAME})
    assert protocol.sequence == 0 and "_flow_delays" not in protocol.messages
    assert bot.send_message.await_count == 1  # the refused attempt only
    now += 5.0
    bot.send_message.side_effect = None
    bot.send_message.return_value = SimpleNamespace(message_id=200)
    # The header is delivered now, so the already queued reveals must wait the full
    # configured delay from THIS delivery instead of leaking the question early.
    with pytest.raises(RetryableDeliveryError):
        await delivery.sync(42, GAME)
    assert protocol.sequence == 1
    assert bot.send_message.await_count == 2
    assert bot.send_message.await_args.args[1] == "Question №1"
    gate = protocol.messages["_flow_delays"]["question_token_revealed"]
    assert gate["sequence"] == 1 and gate["until"] == 1005.0 + 2.5
    # Nothing is revealed before that deadline, and the gate survives a restart.
    now += 2.4
    restarted = GameDelivery(bot, LocalizationService(), protocol, None)
    with pytest.raises(RetryableDeliveryError):
        await restarted.sync(42, GAME)
    assert protocol.sequence == 1
    assert bot.send_message.await_count == 2
    now = 1007.5
    with pytest.raises(RetryableDeliveryError) as waiting:
        await restarted.sync(42, GAME)
    assert waiting.value.retry_after_seconds == pytest.approx(0.6)
    assert protocol.sequence == 2
    assert bot.send_message.await_count == 3
    assert bot.send_message.await_args.args[1] == "Part"
    bot.edit_message_text.assert_not_awaited()
    now += 0.6
    await restarted.sync(42, GAME)
    assert protocol.sequence == 3
    assert bot.send_message.await_count == 3
    assert bot.edit_message_text.await_args.args[0] == "Part two ✅"
    assert protocol.messages["screen"]["round_id"] == ROUND


async def test_si_beginning_keeps_its_single_start_message_and_theme_list():
    bot, protocol, delivery = fixture(view(locale="en"))
    protocol.events = [
        event(1, "game_started"),
        event(2, "themes_announced", themes=[{"name": "Theme A"}, {"name": "Theme B"}]),
        event(3, "question_cost_announced", round_id=ROUND, theme="Theme A", value=10),
    ]
    await delivery.sync(42, GAME)
    texts = [call.args[1] for call in bot.send_message.await_args_list]
    localization = LocalizationService()
    assert texts[0] == start_message(view(locale="en"), localization, "en").text
    # SI keeps the theme list instead of a flat rules/packet-size beginning.
    assert texts[1] == localization.text(
        "game.themes", "en", themes="1) Theme A\n2) Theme B"
    )
    assert texts[2] == localization.text("flow.cost", "en", theme="Theme A", value=10)
    assert not any("Question №" in text for text in texts)
    assert "start:rules" not in protocol.messages
    assert "start:questions" not in protocol.messages


async def test_flat_start_to_first_question_delay_survives_restart(monkeypatch):
    now = 1000.0
    monkeypatch.setattr("sitg_bot.bot.game_delivery.time.time", lambda: now)
    bot, protocol, delivery = fixture(flat_view(timing_settings={"message_delay": 2.5}))
    protocol.events = [event(1, "game_started")]
    await delivery.sync(42, GAME)
    calls = bot.send_message.await_count
    protocol.events.append(question_started_event(2, 1))
    with pytest.raises(RetryableDeliveryError):
        await delivery.sync(42, GAME)
    assert protocol.sequence == 1
    assert bot.send_message.await_count == calls
    now += 2.5
    restarted = GameDelivery(bot, LocalizationService(), protocol, None)
    await restarted.sync(42, GAME)
    assert protocol.sequence == 2


async def test_flat_between_questions_delay_gates_next_question(monkeypatch):
    now = 1000.0
    monkeypatch.setattr("sitg_bot.bot.game_delivery.time.time", lambda: now)
    bot, protocol, delivery = fixture(flat_view(
        timing_settings={"between_questions_delay": 1.5},
    ))
    protocol.events = [event(
        1, "question_completed", round_id=ROUND, text="Full question", answer="Answer",
        commentary="", author="Author", accepted_answers=[],
    )]
    await delivery.sync(42, GAME)
    protocol.events.append(question_started_event(2, 4))
    with pytest.raises(RetryableDeliveryError):
        await delivery.sync(42, GAME)
    assert protocol.sequence == 1
    now += 1.5
    restarted = GameDelivery(bot, LocalizationService(), protocol, None)
    await restarted.sync(42, GAME)
    assert protocol.sequence == 2


@pytest.mark.parametrize("delay", [0, 2])
@pytest.mark.parametrize("existing_counter_message", [False, True])
async def test_flat_wrong_answer_score_only_after_completion(delay, existing_counter_message):
    """First/later wrong attempts, close, retry and unchanged close use one protocol."""
    bot, protocol, delivery = fixture(flat_view(
        locale="en", timing_settings={"message_delay": delay},
    ))
    if existing_counter_message:
        protocol.messages["counters"] = {"ids": [99], "digest": "old"}
    for number in (1, 2):
        base = (number - 1) * 4
        round_id = f"round-{number}"
        protocol.events = [event(
            base + 1, "answer_counts_updated", round_id=round_id,
            participant_id=str(UUID(int=2)), correct_count=0, incorrect_count=number,
            outcome=None, name="Me",
        )]
        sent = bot.send_message.await_count
        edited = bot.edit_message_text.await_count
        await delivery.sync(42, GAME)
        assert bot.send_message.await_count == sent
        assert bot.edit_message_text.await_count == edited
        # Completion is rendered first; the score snapshot follows it, never the
        # potentially newer live view. A backlog must retain each question's score.
        protocol.events += [event(
            base + 2, "question_completed", round_id=round_id, text="Question",
            answer="Answer", commentary="", author="—",
        ), event(base + 3, "scoreboard", reason="question_completed", players=[{
            "name": "Me", "player_id": str(UUID(int=2)),
            "score": {"correct": 0, "incorrect": number},
            "outcome": None, "winning_order": None,
        }])]
        await delivery.sync(42, GAME)
        texts = [call.args[1] for call in bot.send_message.await_args_list]
        summaries = [text for text in texts if text.startswith(
            LocalizationService().text("game.scores", "en") + "\n",
        )]
        assert len(summaries) == number
        assert f"✅ 0 / ❌ {number}" in summaries[-1]
        assert texts[-1] == summaries[-1]
        sent = bot.send_message.await_count
        protocol.sequence = base
        delivery = GameDelivery(bot, LocalizationService(), protocol, None)
        await delivery.sync(42, GAME)
        assert bot.send_message.await_count == sent
    # Backend emits no scoreboard for an unchanged question.
    protocol.events = [event(
        9, "question_completed", round_id="unchanged", text="Question",
        answer="Answer", commentary="", author="—",
    )]
    await delivery.sync(42, GAME)
    assert sum(call.args[1].startswith(LocalizationService().text("game.scores", "en") + "\n")
               for call in bot.send_message.await_args_list) == 2


@pytest.mark.parametrize("locale", ["en", "ru"])
async def test_flat_counts_message_outcome_notice_and_ledger_idempotency(locale):
    bot, protocol, delivery = fixture(flat_view(locale=locale))
    protocol.events = [
        event(
            1, "answer_judged", round_id=ROUND, attempt_id=str(UUID(int=7)),
            timed_out=False, original_correct=True, final_correct=True,
            count_delta={"correct": 1, "incorrect": 0}, mine=True, answer="Answer",
            name="Me",
        ),
        event(
            2, "answer_counts_updated", round_id=ROUND, participant_id=str(UUID(int=3)),
            correct_count=7, incorrect_count=0, outcome="won", winning_order=9,
            name="Rival", mine=False,
        ),
    ]
    await delivery.sync(42, GAME)
    texts = [call.args[1] for call in bot.send_message.await_args_list]
    localization = LocalizationService()
    assert localization.text("flow.correct", locale) in texts
    assert localization.text("flow.outcome_won", locale, name="Rival", count=7) in texts
    assert "counters" not in protocol.messages  # No automatic score before close.
    sent = bot.send_message.await_count
    # A retried batch re-renders from the ledger without duplicate sends.
    protocol.sequence = 0
    restarted = GameDelivery(bot, LocalizationService(), protocol, None)
    await restarted.sync(42, GAME)
    assert bot.send_message.await_count == sent


@pytest.mark.parametrize("locale", ["en", "ru"])
async def test_bananza_notice_is_localized_durable_and_delays_following_flow(monkeypatch, locale):
    now = 1000.0
    monkeypatch.setattr("sitg_bot.bot.game_delivery.time.time", lambda: now)
    bot, protocol, delivery = fixture(flat_view(
        locale=locale, bananza=True, timing_settings={"message_delay": 2},
    ))
    header = event(2, "question_started", round_id=ROUND)
    header["parameters"]["sequence"] = 4
    protocol.events = [event(1, "bananza_activated"), header]
    with pytest.raises(RetryableDeliveryError):
        await delivery.sync(42, GAME)
    assert protocol.sequence == 1
    assert bot.send_message.await_args.args[1] == LocalizationService().text(
        "flow.bananza_activated", locale,
    )
    protocol.sequence = 0  # Notice delivered but cursor write retried.
    restarted = GameDelivery(bot, LocalizationService(), protocol, None)
    with pytest.raises(RetryableDeliveryError):
        await restarted.sync(42, GAME)
    assert bot.send_message.await_count == 1
    now += 2
    await restarted.sync(42, GAME)
    assert protocol.sequence == 2
    assert bot.send_message.await_count == 2


async def test_flat_counts_message_orders_winners_then_pairs():
    bot, protocol, delivery = fixture(flat_view(locale="en"))
    protocol.events = [event(
        1, "player_reconnected", participant_id=str(UUID(int=2)), mine=True, name="Me",
    )]
    await delivery.sync(42, GAME)
    entry = protocol.messages["counters"]
    assert entry["ids"]
    text = bot.send_message.await_args.args[1]
    lines = text.splitlines()
    assert lines[0] == LocalizationService().text("flow.counts_header", "en")
    assert lines[1].index("Rival") >= 0 and "7" in lines[1]
    assert "won" in lines[1].lower()
    assert "Me" in lines[2]
    assert "eliminated" in lines[3].lower()


async def test_flat_scoreboard_event_renders_pair_counts_in_ranking_order():
    bot, protocol, delivery = fixture(flat_view(locale="en"))
    protocol.events = [event(1, "scoreboard", reason="player_requested", players=[
        {"name": "Me", "score": {"correct": 3, "incorrect": 1},
         "player_id": str(UUID(int=2)), "outcome": None, "winning_order": None},
        {"name": "Rival", "score": {"correct": 7, "incorrect": 0},
         "player_id": str(UUID(int=3)), "outcome": "won", "winning_order": 9},
        {"name": "Third", "score": {"correct": 3, "incorrect": 2},
         "player_id": str(UUID(int=4)), "outcome": None, "winning_order": None},
    ])]
    await delivery.sync(42, GAME)
    text = bot.send_message.await_args.args[1]
    assert text.index("Rival") < text.index("Me") < text.index("Third")
    assert "✅ 3 / ❌ 1" in text


async def test_flat_final_scores_use_backend_places_and_pair_counts():
    participants = flat_participants()
    participants[0].update(place=Decimal(2), outcome="lost")
    participants[1].update(place=Decimal(1))
    participants[2].update(place=Decimal(2))
    snapshot = flat_view(
        status="finalized", participants=participants, actions=[],
        rating_changes=[{
            "player_id": str(UUID(int=3)), "scope": "ruleset",
            "before": "10", "after": "12", "delta": "2",
        }],
    )
    text = score_text(snapshot, LocalizationService(), "en", final=True)
    lines = text.splitlines()
    assert lines[0] == LocalizationService().text("flow.final_score", "en")
    assert lines[1].startswith("1) Rival")
    assert "✅ 7 / ❌ 0" in lines[1] and "won" in lines[1].lower()
    # Equal non-winner records share the backend's occupied places.
    assert lines[3].startswith("2) Me") and "eliminated" in lines[3].lower()
    assert lines[4].startswith("2) Third")
    assert LocalizationService().text(
        "flow.rating_ruleset", "en", before="10.00", after="12.00", delta="+2.00"
    ) in text
    assert "Without penalties" not in text


async def test_flat_score_command_never_renders_scalar_si_line():
    snapshot = flat_view(actions=[])
    backend, message, navigation = handler_fixture(snapshot)
    message.text = "/score"
    await handle_game_command(
        message, backend, object(), LocalizationService(), "en", navigation,
        SimpleNamespace(), None,
    )
    text = backend.game_delivery.send.await_args.args[3].text
    assert "Score:" not in text and "Without penalties" not in text
    assert "✅ 7 / ❌ 0" in text
    assert text.index("Rival") < text.index("Me")


async def test_flat_reconnect_shows_progress_and_counts_not_cost():
    snapshot = flat_view(actions=["buzz"])
    bot, protocol, delivery = fixture(snapshot)
    protocol.events = [event(
        1, "player_reconnected", participant_id=str(UUID(int=2)), mine=True, name="Me",
    )]
    await delivery.sync(42, GAME)
    texts = [call.args[1] for call in bot.send_message.await_args_list]
    localization = LocalizationService()
    assert localization.text("flow.reconnected", "ru") in texts
    assert localization.text("flow.flat_question_number", "ru", number=3) in texts
    assert not any("Question for" in text or "Вопрос за" in text for text in texts)
    assert "counters" in protocol.messages
    assert protocol.messages["screen"]["round_id"] == ROUND


async def test_flat_active_appeal_correction_refreshes_counts_only():
    bot, protocol, delivery = fixture(flat_view(locale="en"))
    protocol.events = [event(
        1, "appeal_score_corrected", appeal_id=str(UUID(int=9)), corrections=[{
            "participant_id": str(UUID(int=2)), "attempt_id": str(UUID(int=7)),
            "delta": 0, "correct_delta": 1, "incorrect_delta": -1,
            "neutralized": False, "final_correct": True,
        }],
    )]
    await delivery.sync(42, GAME)
    assert "counters" in protocol.messages
    assert "results" not in protocol.messages
    # The SI projection of the same mid-game event stays silent.
    bot, protocol, delivery = fixture(view(locale="en"))
    protocol.events = [event(
        1, "appeal_score_corrected", appeal_id=str(UUID(int=9)), corrections=[],
    )]
    await delivery.sync(42, GAME)
    assert bot.send_message.await_count == 0


async def test_practice_appeal_does_not_post_unchanged_official_counts():
    bot, protocol, delivery = fixture(flat_view(locale="en", bananza=True))
    protocol.events = [event(
        1, "appeal_score_corrected", appeal_id=str(UUID(int=9)), corrections=[{
            "participant_id": str(UUID(int=2)), "attempt_id": str(UUID(int=7)),
            "delta": 0, "correct_delta": 0, "incorrect_delta": 0,
            "neutralized": False, "final_correct": True,
        }],
    )]
    await delivery.sync(42, GAME)
    assert bot.send_message.await_count == 0
    assert bot.edit_message_text.await_count == 0


async def test_flat_completed_appeal_correction_rerenders_final_results():
    snapshot = flat_view(status="finalized", actions=[])
    for player in snapshot["participants"]:
        player["place"] = Decimal(1)
    bot, protocol, delivery = fixture(snapshot)
    protocol.events = [event(
        1, "appeal_score_corrected", appeal_id=str(UUID(int=9)), corrections=[{
            "correct_delta": -1, "incorrect_delta": 1,
        }],
    )]
    await delivery.sync(42, GAME)
    assert "results" in protocol.messages
    assert "✅" in bot.send_message.await_args.args[1]
