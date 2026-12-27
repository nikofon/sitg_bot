from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from aiogram.types import ReplyKeyboardMarkup

from sitg_bot.bot.handlers.lobby import automatic_packet_selection, lobby_info_text
from sitg_bot.bot.i18n import LocalizationService
from sitg_bot.bot.lobby_delivery import (
    LobbyDelivery,
    lobby_notice_delivery_handler,
    lobby_open_delivery_handler,
    notification_alert_delivery_handler,
    packet_draft_status_delivery_handler,
)
from sitg_bot.bot.presenters.models import ReplyKeyboardModel
from sitg_bot.domain.packet import FLAT_PACKET_SCHEMA


@pytest.mark.parametrize("locale", ["en", "ru"])
def test_lobby_summary_displays_search_time_and_tournament_pool(locale):
    lobby = {
        "tournament_name": "Cup", "searching": True, "search_elapsed_minutes": 3,
        "other_searching_lobby_count": 2, "other_searching_player_count": 5,
    }
    text = lobby_info_text(lobby, LocalizationService(), locale)
    assert ("Search time: 3 min" if locale == "en" else "Время поиска: 3 мин") in text
    assert ("2 (5 players)" if locale == "en" else "2 (игроков: 5)") in text
    lobby["searching"] = False
    text = lobby_info_text(lobby, LocalizationService(), locale)
    assert ("Search time" if locale == "en" else "Время поиска") not in text


async def test_search_status_edits_existing_summary_and_saves_once():
    status = {"search_elapsed_minutes": 2, "other_searching_lobby_count": 1}
    state = {
        "active": True, "version": 1, "search_status": status,
        "messages": {
            "summary": 7, "settings": 8, "summary_text": "Old", "summary_version": 1,
        },
        "lobby": {"searching": True, **status},
    }
    protocol = SimpleNamespace(request=AsyncMock(return_value=state))
    bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())
    delivery = LobbyDelivery(bot, LocalizationService(), protocol, "https://mini.test", "bot")
    await delivery.show(42, "lobby", "en")
    bot.send_message.assert_not_awaited()
    bot.edit_message_text.assert_awaited_once()
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 7
    writes = [call for call in protocol.request.await_args_list
              if call.args == ("telegram.lobby.record",)]
    assert len(writes) == 1
    assert writes[0].kwargs["messages"]["search_status"] == status


async def test_uneditable_legacy_summary_is_deleted_before_replacement():
    state = {
        "active": True, "version": 1, "messages": {"summary": 7, "settings": 8},
        "lobby": {"tournament_name": "Cup", "members": [], "selected_packets": []},
    }

    async def request(action, **params):
        if action == "telegram.lobby.record":
            state["messages"] = dict(params["messages"])
        return {**state, "messages": dict(state["messages"])}

    bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=[SimpleNamespace(message_id=i) for i in (9, 10)]),
        edit_message_text=AsyncMock(side_effect=TelegramBadRequest(
            method=EditMessageText(chat_id=42, message_id=7, text="Summary"),
            message="Bad Request: message can't be edited",
        )),
        delete_message=AsyncMock(),
    )
    delivery = LobbyDelivery(
        bot, LocalizationService(), SimpleNamespace(request=AsyncMock(side_effect=request)),
        "https://mini.test", "bot",
    )
    await delivery.show(42, "lobby", "en", keyboard=ReplyKeyboardModel(rows=(("Lobby info",),)))
    bot.delete_message.assert_awaited_once_with(42, 7)
    assert state["messages"]["summary"] == 10
    assert state["messages"]["settings"] == 8
    assert bot.send_message.await_args.kwargs.get("reply_markup") is None
    await delivery.show(42, "lobby", "en")
    assert bot.send_message.await_count == 2
    assert bot.edit_message_text.await_count == 1


@pytest.mark.parametrize("locale", ["en", "ru"])
@pytest.mark.parametrize("mode,context,action", [
    ("player", "tournament", "player.tournament.create_lobby"),
    ("manager", "menu", "manager.tournament.select"),
    ("player", "lobby", "lobby.info"),
    ("player", "chat", ""),
])
async def test_kick_notice_attaches_current_navigation_keyboard(locale, mode, context, action):
    localization = LocalizationService()
    bot = SimpleNamespace(send_message=AsyncMock())
    protocol = SimpleNamespace(request=AsyncMock(return_value={
        "account": {
            "player_id": str(UUID(int=1)), "telegram_user_id": 42,
            "public_nickname": "Player", "preferred_locale": locale,
            "registration_status": "active", "registration_completed_at": "2026-01-01",
            "profile_version": 1,
        },
        "available_modes": ["player", "manager"], "active_mode": mode,
        "context": context, "navigation_version": 3,
        "selected_player_tournament": None, "selected_manager_tournament": None,
        "active_lobby": None, "active_game": None, "allowed_actions": [action] if action else [],
        "active_chat": {
            "id": str(UUID(int=2)), "tournament_id": str(UUID(int=3)),
            "tournament_name": "Cup", "round_number": 1, "match_number": 1,
            "multiple_matches": False,
        } if context == "chat" else None,
    }))
    deliver = lobby_notice_delivery_handler(bot, localization, protocol=protocol)
    await deliver({"kind": "kicked_self", "recipient_telegram_user_id": 42, "locale": locale})
    protocol.request.assert_awaited_once_with("telegram.navigation.snapshot", telegram_user_id=42)
    sent = bot.send_message.await_args
    assert sent.args == (42, localization.text("lobby.kicked_self", locale))
    if context == "chat":
        assert sent.kwargs["reply_markup"].remove_keyboard is True
        return
    assert [[button.text for button in row] for row in sent.kwargs["reply_markup"].keyboard] == [
        [localization.text(f"button.{action}", locale)],
    ]


@pytest.mark.parametrize("locale", ["en", "ru"])
async def test_kick_notice_to_remaining_members_uses_kicked_wording(locale):
    bot = SimpleNamespace(send_message=AsyncMock())
    deliver = lobby_notice_delivery_handler(bot, LocalizationService())
    await deliver({
        "kind": "player_left", "kicked": True, "player_name": "<Alice>",
        "role": "observer", "recipient_telegram_user_id": 42, "locale": locale,
    })
    assert bot.send_message.await_args.args[1] == (
        "&lt;Alice&gt; was kicked from the lobby." if locale == "en"
        else "&lt;Alice&gt; исключён из лобби."
    )
    assert bot.send_message.await_args.kwargs["reply_markup"] is None


async def test_summary_refresh_replacement_and_restart_follow_saved_message_ids():
    state = {
        "active": True, "version": 1, "messages": {},
        "lobby": {"tournament_name": "Cup", "members": [], "selected_packets": []},
        "launch_reference": "opaque-lobby", "expires_at": "2099-01-01",
    }

    async def request(action, **params):
        if action == "telegram.navigation.snapshot":
            return {
                "account": {
                    "player_id": str(UUID(int=1)), "telegram_user_id": 42,
                    "public_nickname": "Alice", "preferred_locale": "en",
                    "registration_status": "active", "registration_completed_at": "2026-01-01",
                    "profile_version": 1,
                },
                "available_modes": ["player"], "active_mode": "player",
                "context": "lobby", "navigation_version": 1,
                "selected_player_tournament": None, "selected_manager_tournament": None,
                "active_lobby": None, "active_game": None, "allowed_actions": ["lobby.info"],
            }
        if action == "telegram.lobby.record":
            state["messages"] = dict(params["messages"])
        return {**state, "messages": dict(state["messages"])}

    sent = {}

    async def send(chat, text, **kwargs):
        message_id = len(sent) + 1
        sent[message_id] = kwargs
        return SimpleNamespace(message_id=message_id)

    async def edit(text, *, chat_id, message_id, **kwargs):
        if isinstance(sent[message_id].get("reply_markup"), ReplyKeyboardMarkup):
            raise TelegramBadRequest(
                method=EditMessageText(chat_id=chat_id, message_id=message_id, text=text),
                message="Bad Request: message can't be edited",
            )

    bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=send),
        edit_message_text=AsyncMock(side_effect=edit), delete_message=AsyncMock(),
    )
    protocol = SimpleNamespace(request=AsyncMock(side_effect=request))
    delivery = LobbyDelivery(bot, LocalizationService(), protocol, "https://mini.test", "bot")
    payload = {
        "recipient_telegram_user_id": 42, "lobby_id": "lobby", "locale": "en",
        "join_sequence": 1,
    }
    await delivery(payload)
    assert state["messages"]["summary"] == 2
    assert state["messages"]["settings"] == 3
    assert state["messages"]["navigation"] == 1
    assert state["messages"]["summary_version"] == 1
    await delivery(payload)
    bot.edit_message_text.assert_not_awaited()
    state["lobby"]["members"] = [{"name": "Alice", "role": "player"}]
    state["lobby"]["selected_packets"] = [{"name": "Round 1"}]
    # A new delivery object represents a restarted bot.
    delivery = LobbyDelivery(bot, LocalizationService(), protocol, "https://mini.test", "bot")
    await delivery(payload)
    assert bot.send_message.await_count == 3
    edited = bot.edit_message_text.await_args
    assert edited.kwargs["message_id"] == 2
    assert "Alice" in edited.args[0] and "Round 1" in edited.args[0]
    await delivery.show(42, "lobby", "en", replace=True)
    assert [call.args for call in bot.delete_message.await_args_list] == [(42, 1), (42, 2), (42, 3)]
    assert state["messages"]["summary"] == 5
    assert state["messages"]["settings"] == 6
    assert state["messages"]["join_sequence"] == 1
    state["lobby"]["members"] = []
    state["lobby"]["selected_packets"] = []
    await delivery(payload)
    edited = bot.edit_message_text.await_args
    assert edited.kwargs["message_id"] == 5
    assert "Alice" not in edited.args[0] and "Round 1" not in edited.args[0]
    state["active"] = False
    await delivery(payload)
    assert bot.send_message.await_count == 6


async def test_already_presented_version_needs_no_telegram_calls_or_writes_after_restart():
    protocol = SimpleNamespace(request=AsyncMock(return_value={
        "active": True, "version": 3,
        "messages": {
            "navigation": 1, "summary": 2, "settings": 3,
            "summary_text": "Saved summary", "summary_version": 3,
        },
    }))
    bot = SimpleNamespace(
        send_message=AsyncMock(), edit_message_text=AsyncMock(), delete_message=AsyncMock(),
    )
    for _ in range(2):
        delivery = LobbyDelivery(bot, LocalizationService(), protocol, "https://mini.test", "bot")
        await delivery({"recipient_telegram_user_id": 42, "lobby_id": "lobby", "locale": "en"})
    assert protocol.request.await_count == 2
    assert all(call.args == ("telegram.lobby.presentation",)
               for call in protocol.request.await_args_list)
    bot.send_message.assert_not_awaited()
    bot.edit_message_text.assert_not_awaited()
    bot.delete_message.assert_not_awaited()


@pytest.mark.parametrize("locale", ["en", "ru"])
@pytest.mark.parametrize("supports_random_packet", [True, False])
async def test_settings_prompt_mentions_random_packets_only_when_supported(
    locale, supports_random_packet,
):
    state = {
        "active": True, "version": 1, "messages": {},
        "lobby": {"supports_random_packet": supports_random_packet},
        "launch_reference": "opaque-lobby", "expires_at": "2099-01-01",
    }
    protocol = SimpleNamespace(request=AsyncMock(return_value=state))
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[
        SimpleNamespace(message_id=index) for index in (1, 2, 3)
    ]))
    localization = LocalizationService()
    delivery = LobbyDelivery(bot, localization, protocol, "https://mini.test", "bot")
    await delivery.show(42, "lobby", locale, keyboard=ReplyKeyboardModel(rows=(("Menu",),)))

    prompt = bot.send_message.await_args.args[1]
    base = localization.text("lobby.info.settings_prompt_no_random_packet", locale)
    if supports_random_packet:
        assert prompt == localization.text("lobby.info.settings_prompt", locale)
        assert prompt.startswith(base + "\n")
    else:
        assert prompt == base
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    assert "section=settings" in markup.inline_keyboard[0][0].web_app.url


@pytest.mark.parametrize("locale", ["en", "ru"])
@pytest.mark.parametrize("kind", [
    "settings_changed", "packet_selected", "packet_removed", "readiness_changed",
])
@pytest.mark.parametrize("mode,context,action", [
    ("player", "lobby", "lobby.ready"),
    ("player", "lobby", "lobby.unready"),
    ("player", "lobby", "lobby.info"),
    ("player", "tournament", "player.tournament.create_lobby"),
    ("manager", "menu", "manager.tournament.select"),
])
async def test_lobby_change_notice_installs_current_navigation_keyboard(
    locale, kind, mode, context, action,
):
    localization = LocalizationService()
    protocol = SimpleNamespace(request=AsyncMock(return_value={
        "account": {
            "player_id": str(UUID(int=1)), "telegram_user_id": 42,
            "public_nickname": "Alice", "preferred_locale": locale,
            "registration_status": "active", "registration_completed_at": "2026-01-01",
            "profile_version": 1,
        },
        "available_modes": ["player", "manager"], "active_mode": mode,
        "context": context, "navigation_version": 3,
        "selected_player_tournament": None, "selected_manager_tournament": None,
        "active_lobby": None, "active_game": None, "allowed_actions": [action],
    }))
    bot = SimpleNamespace(send_message=AsyncMock())
    deliver = lobby_notice_delivery_handler(bot, localization, protocol=protocol)
    await deliver({
        "kind": kind, "recipient_telegram_user_id": 42, "locale": locale,
        "changes": {"theme_count": 2}, "packet_name": "Packet",
        "player_name": "Alice", "ready": True, "ready_count": 1, "player_count": 2,
    })

    protocol.request.assert_awaited_once_with("telegram.navigation.snapshot", telegram_user_id=42)
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    assert [[button.text for button in row] for row in markup.keyboard] == [
        [localization.text(f"button.{action}", locale)],
    ]


async def test_failed_summary_edit_does_not_mark_new_version_delivered():
    from aiogram.exceptions import TelegramRetryAfter

    protocol = SimpleNamespace(request=AsyncMock(return_value={
        "active": True, "version": 2,
        "messages": {"summary": 2, "summary_text": "Old", "summary_version": 1},
        "lobby": {"tournament_name": "Cup", "members": [], "selected_packets": []},
    }))
    bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=TelegramRetryAfter(
        method=EditMessageText(chat_id=42, message_id=2, text="New"),
        message="Too many requests", retry_after=5,
    )))
    delivery = LobbyDelivery(bot, LocalizationService(), protocol, "https://mini.test", "bot")
    with pytest.raises(TelegramRetryAfter):
        await delivery.show(42, "lobby", "en")
    assert protocol.request.await_count == 1


@pytest.mark.parametrize("ready,count", [(True, 1), (False, 0)])
@pytest.mark.parametrize("locale", ["en", "ru"])
async def test_readiness_notice_includes_escaped_name_and_counts(ready, count, locale):
    bot = SimpleNamespace(send_message=AsyncMock())
    deliver = lobby_notice_delivery_handler(bot, LocalizationService())
    await deliver({
        "recipient_telegram_user_id": 42,
        "locale": locale,
        "kind": "readiness_changed",
        "player_name": "<Player>",
        "ready": ready,
        "ready_count": count,
        "player_count": 4,
    })
    text = bot.send_message.await_args.args[1]
    assert "&lt;Player&gt;" in text
    assert f"{count}/4" in text
    if locale == "en":
        assert ("is ready." if ready else "is not ready.") in text
    else:
        assert ("готов." if ready else "не готов.") in text


@pytest.mark.parametrize("locale", ["en", "ru"])
async def test_readiness_notice_lists_every_player_status_with_icons(locale):
    bot = SimpleNamespace(send_message=AsyncMock())
    deliver = lobby_notice_delivery_handler(bot, LocalizationService())
    await deliver({
        "recipient_telegram_user_id": 42,
        "locale": locale,
        "kind": "readiness_changed",
        "player_name": "Bob",
        "ready": True,
        "ready_count": 1,
        "player_count": 2,
        "members": [
            {"name": "<Alice>", "ready": True},
            {"name": "Bob", "ready": False},
        ],
    })
    text = bot.send_message.await_args.args[1]
    assert "1/2" in text
    assert "✅ &lt;Alice&gt;" in text and "⏳ Bob" in text
    if locale == "en":
        assert "Player readiness: 1/2" in text
        assert "✅ &lt;Alice&gt; — Ready" in text and "⏳ Bob — Not ready" in text
    else:
        assert "Готовность игроков: 1/2" in text
        assert "✅ &lt;Alice&gt; — Готов" in text and "⏳ Bob — Не готов" in text


async def test_durable_lobby_delivery_builds_localized_reopenable_button() -> None:
    bot = SimpleNamespace(send_message=AsyncMock())
    handler = lobby_open_delivery_handler(
        bot,  # type: ignore[arg-type]
        LocalizationService(),
        "https://mini.example.test/app",
    )

    await handler(
        {
            "recipient_telegram_user_id": 42,
            "locale": "en",
            "launch_reference": "opaque-lobby",
            "expires_at": "2026-09-04T10:00:00+00:00",
        }
    )

    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[:2] == (
        42,
        "Open the lobby to change its settings and choose packets for the game.",
    )
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].web_app.url == (
        "https://mini.example.test/app/lobbies/opaque-lobby?tgWebAppStartParam=lr_opaque-lobby"
    )


async def test_classic_packet_notice_lists_prescribed_players_and_solo_rule() -> None:
    bot = SimpleNamespace(send_message=AsyncMock())
    handler = lobby_notice_delivery_handler(bot, LocalizationService())
    payload = {
        "recipient_telegram_user_id": 42,
        "locale": "en",
        "kind": "packet_selected",
        "packet_name": "Round 1",
        "classic_players": ["Alice <b>", "Chair"],
    }
    await handler(payload)
    text = bot.send_message.await_args.args[1]
    assert "Alice &lt;b&gt;, Chair" in text
    assert "exactly these participants" in text
    await handler({**payload, "classic_players": ["Alice"], "classic_solo": True})
    assert "Play it alone" in bot.send_message.await_args.args[1]


async def test_notification_alert_uses_matching_role_copy() -> None:
    bot = SimpleNamespace(send_message=AsyncMock())
    handler = notification_alert_delivery_handler(  # type: ignore[arg-type]
        bot, LocalizationService()
    )

    await handler(
        {
            "recipient_telegram_user_id": 42,
            "locale": "en",
            "audience": "manager",
            "same_role": True,
        }
    )

    bot.send_message.assert_awaited_once_with(42, "You have a new notification!")


async def test_admin_message_alert_shows_content() -> None:
    bot = SimpleNamespace(send_message=AsyncMock())
    handler = notification_alert_delivery_handler(bot, LocalizationService())
    await handler({
        "recipient_telegram_user_id": 42, "locale": "en", "audience": "player",
        "same_role": False, "message_text": "News <today> & tomorrow",
    })
    bot.send_message.assert_awaited_once_with(42, "News &lt;today&gt; &amp; tomorrow")


async def test_notification_alert_names_a_different_role() -> None:
    bot = SimpleNamespace(send_message=AsyncMock())
    handler = notification_alert_delivery_handler(  # type: ignore[arg-type]
        bot, LocalizationService()
    )

    await handler(
        {
            "recipient_telegram_user_id": 42,
            "locale": "en",
            "audience": "admin",
            "same_role": False,
        }
    )

    bot.send_message.assert_awaited_once_with(42, "You have new notification for admin!")


async def test_packet_status_removes_draft_buttons_and_sends_confirmation() -> None:
    bot = SimpleNamespace(
        edit_message_reply_markup=AsyncMock(),
        send_message=AsyncMock(),
    )
    handler = packet_draft_status_delivery_handler(  # type: ignore[arg-type]
        bot, LocalizationService()
    )

    await handler(
        {
            "chat_id": 42,
            "message_id": 17,
            "locale": "ru",
            "status": "published",
        }
    )

    bot.edit_message_reply_markup.assert_awaited_once_with(
        chat_id=42,
        message_id=17,
        reply_markup=None,
    )
    bot.send_message.assert_awaited_once_with(
        42,
        "Пакет опубликован. Доступ к его турнирному назначению изначально отключён.",
    )


async def test_lobby_invitation_and_change_notices_escape_names_and_localize_settings() -> None:
    from sitg_bot.bot.lobby_delivery import lobby_notice_delivery_handler

    bot = SimpleNamespace(send_message=AsyncMock())
    deliver = lobby_notice_delivery_handler(bot, LocalizationService())
    common = {"recipient_telegram_user_id": 42, "locale": "en"}
    await deliver(
        {
            **common,
            "kind": "invitation",
            "sender": "<Alice>",
            "tournament": "Cup",
            "invitation_code": "a" * 32,
            "allow_observer": True,
        }
    )
    text = bot.send_message.await_args.args[1]
    assert "&lt;Alice&gt;" in text
    keyboard = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
    assert keyboard[0][0].callback_data == "lobbyjoin:p:" + "a" * 32
    assert keyboard[1][0].callback_data == "lobbyjoin:o:" + "a" * 32
    await deliver({**common, "kind": "settings_changed", "changes": {"theme_count": 2}})
    assert "Theme count: 2" in bot.send_message.await_args.args[1]
    await deliver(
        {
            **common,
            "kind": "packet_rejected",
            "packet_name": "<Packet>",
            "reason": "packet_not_playable",
        }
    )
    assert "&lt;Packet&gt;" in bot.send_message.await_args.args[1]
    assert "no permission to play" in bot.send_message.await_args.args[1]


async def test_lobby_membership_and_packet_removal_notices_are_localized() -> None:
    from sitg_bot.bot.lobby_delivery import lobby_notice_delivery_handler

    bot = SimpleNamespace(send_message=AsyncMock())
    deliver = lobby_notice_delivery_handler(bot, LocalizationService())
    common = {"recipient_telegram_user_id": 42, "locale": "ru"}
    for kind, expected in (("player_joined", "присоединился"), ("player_left", "покинул")):
        await deliver({**common, "kind": kind, "player_name": "<Игрок>", "role": "observer"})
        text = bot.send_message.await_args.args[1]
        assert "&lt;Игрок&gt;" in text and "наблюдатель" in text and expected in text
    await deliver({**common, "kind": "packet_removed", "packet_name": "Пакет № 1"})
    assert "Пакет № 1" in bot.send_message.await_args.args[1]
    assert "убран" in bot.send_message.await_args.args[1]


@pytest.mark.parametrize("locale", ["en", "ru"])
@pytest.mark.parametrize("role, expected_ready", [("player", True), ("observer", False)])
async def test_join_notice_to_joiner_installs_lobby_reply_keyboard(
    locale, role, expected_ready
) -> None:
    from sitg_bot.bot.lobby_delivery import lobby_notice_delivery_handler

    bot = SimpleNamespace(send_message=AsyncMock())
    deliver = lobby_notice_delivery_handler(bot, LocalizationService())
    await deliver(
        {
            "recipient_telegram_user_id": 42,
            "player_telegram_user_id": 42,
            "locale": locale,
            "kind": "player_joined",
            "player_name": "Alice",
            "role": role,
        }
    )
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    labels = [button.text for row in markup.keyboard for button in row]
    expected = (
        ["Ready", "Lobby info", "Leave lobby", "Back"]
        if locale == "en"
        else ["Готов", "Информация о лобби", "Покинуть лобби", "Назад"]
    )
    if not expected_ready:
        expected = expected[1:]
    assert labels == expected


async def test_join_notice_to_other_members_keeps_no_reply_keyboard() -> None:
    from sitg_bot.bot.lobby_delivery import lobby_notice_delivery_handler

    bot = SimpleNamespace(send_message=AsyncMock())
    deliver = lobby_notice_delivery_handler(bot, LocalizationService())
    await deliver(
        {
            "recipient_telegram_user_id": 7,
            "player_telegram_user_id": 42,
            "locale": "en",
            "kind": "player_joined",
            "player_name": "Alice",
            "role": "player",
        }
    )
    assert bot.send_message.await_args.kwargs["reply_markup"] is None


def test_lobby_summary_flat_packet_shows_question_count() -> None:
    flat = {
        "tournament_name": "Cup", "members": [],
        "selected_packets": [{
            "name": "Flat P", "content_schema": FLAT_PACKET_SCHEMA, "question_count": 5,
        }],
    }
    text = lobby_info_text(flat, LocalizationService(), "en")
    assert "Flat P" in text and "5 questions" in text

    si = {
        "tournament_name": "Cup", "members": [],
        "selected_packets": [{"name": "SI P"}],
    }
    si_text = lobby_info_text(si, LocalizationService(), "en")
    assert "SI P" in si_text and "questions" not in si_text


def test_automatic_packet_selection_picks_one_whole_fresh_flat_packet() -> None:
    lobby = {
        "settings": {"correct_target": 7, "incorrect_target": 3},
        "packet_suggestions": [
            {"packet_id": "played", "name": "Played", "playable_for_all": True,
             "content_schema": FLAT_PACKET_SCHEMA,
             "fresh_play_unit_count": 0, "total_play_unit_count": 1},
            {"packet_id": "fresh", "name": "Fresh", "playable_for_all": True,
             "content_schema": FLAT_PACKET_SCHEMA,
             "fresh_play_unit_count": 1, "total_play_unit_count": 1},
            {"packet_id": "blocked", "name": "Blocked", "playable_for_all": False,
             "content_schema": FLAT_PACKET_SCHEMA,
             "fresh_play_unit_count": 1, "total_play_unit_count": 1},
        ],
    }
    chosen = automatic_packet_selection(lobby)
    # Exactly one whole-packet-fresh, playable candidate; never sums unit counts.
    assert [packet["packet_id"] for packet in chosen] == ["fresh"]


def test_automatic_packet_selection_flat_requires_a_whole_fresh_packet() -> None:
    lobby = {
        "settings": {"correct_target": 7},
        "packet_suggestions": [{
            "packet_id": "played", "name": "Played", "playable_for_all": True,
            "content_schema": FLAT_PACKET_SCHEMA,
            "fresh_play_unit_count": 0, "total_play_unit_count": 1,
        }],
    }
    assert automatic_packet_selection(lobby) == []


def test_automatic_packet_selection_si_still_sums_fresh_themes() -> None:
    lobby = {
        "settings": {"theme_count": 8},
        "packet_suggestions": [
            {"packet_id": "a", "name": "A", "playable_for_all": True,
             "fresh_play_unit_count": 5, "total_play_unit_count": 6},
            {"packet_id": "b", "name": "B", "playable_for_all": True,
             "fresh_play_unit_count": 4, "total_play_unit_count": 6},
        ],
    }
    chosen = automatic_packet_selection(lobby)
    # Least-fresh-first until the theme count requirement (8) is met: b(4)+a(5).
    assert [packet["packet_id"] for packet in chosen] == ["b", "a"]
