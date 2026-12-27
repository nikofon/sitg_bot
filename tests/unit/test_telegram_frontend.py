import asyncio
import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from aiogram import Bot
from aiogram.dispatcher.event.bases import CancelHandler
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from sitg_bot.application.contracts import ActionCode, GatewayRequest, GatewayResponse
from sitg_bot.application.gateway import ACTION_POLICIES
from sitg_bot.bot.app import BotDependencies, NullTelemetry, create_dispatcher
from sitg_bot.bot.callbacks import CallbackReferenceStore
from sitg_bot.bot.handlers.admin import (
    TOKEN_DECISION_SCOPE,
    handle_admin_authentication_credential,
    handle_admin_authentication_start,
    handle_admin_menu_action,
    pending_token_requests_message,
    token_decision_confirmation,
    token_decision_receipt,
)
from sitg_bot.bot.handlers.common import handle_license, resume_registration
from sitg_bot.bot.handlers.manager import (
    _creation_prompt,
    delivered_token_message,
    handle_manager_tournament_action,
    handle_packet_document,
    handle_token_request_commentary,
    handle_tournament_ruleset,
    handle_tournament_type,
    handle_tournament_visibility,
    token_inventory_message,
    token_request_result,
)
from sitg_bot.bot.handlers.player import (
    _setting_value,
    handle_player_menu_action,
    handle_setting_selection,
    handle_setting_value,
    notification_text,
    other_menu_message,
    settings_message,
)
from sitg_bot.bot.handlers.registration import handle_registration_input, parse_consent
from sitg_bot.bot.i18n import LocalizationService
from sitg_bot.bot.i18n.catalog import CatalogError
from sitg_bot.bot.keyboards.common import tournament_language_keyboard
from sitg_bot.bot.middleware.authentication import TelegramDeduplicationMiddleware
from sitg_bot.bot.presenters.common import (
    license_message,
    menu_message,
    mode_message,
    registration_prompt,
)
from sitg_bot.bot.presenters.models import (
    InlineKeyboardModel,
    ReplyKeyboardModel,
)
from sitg_bot.bot.state import GatewayCallError
from sitg_bot.bot.state.backend import BotBackend
from sitg_bot.bot.state.models import (
    DeliveredCreationTokenState,
    NavigationState,
    RegistrationState,
    SettingsState,
    TokenInventoryState,
    TokenRequestPageState,
    TokenRequestState,
)
from sitg_bot.bot.state.settings import PacketUploadState, TournamentCreationState
from sitg_bot.services.navigation import TelegramNavigationService
from sitg_bot.services.telegram_auth import DuplicateTelegramUpdate
from sitg_bot.storage.models import PlayerTelegramNavigationRecord


@pytest.mark.parametrize("filename", ["packets.pdf", "packets.docx", "packets.json"])
async def test_packet_upload_sends_controls_for_every_draft(filename) -> None:
    summaries = [
        {
            "draft_id": str(UUID(int=index)), "version": 1,
            "status": "awaiting_confirmation", "source_filename": filename,
            "ruleset_key": "si", "ruleset_version": 1, "packet_name": f"Packet {index}",
            "theme_count": 6, "question_count": 30, "detected_authors": [],
            "errors": [], "warnings": [], "can_publish": True, "can_reject": True,
            "launch_reference": f"preview{index}",
        }
        for index in (1, 2)
    ]
    gateway = SimpleNamespace(execute_update=AsyncMock(side_effect=[
        SimpleNamespace(ok=True, data={"drafts": summaries}),
        SimpleNamespace(ok=True), SimpleNamespace(ok=True),
    ]))
    flood_wait = [TelegramRetryAfter(
        method=SendMessage(chat_id=42, text="preview"), message="retry", retry_after=0,
    )] if filename.endswith(".pdf") else []
    message = SimpleNamespace(
        document=SimpleNamespace(file_name=filename, file_size=5),
        bot=SimpleNamespace(download=AsyncMock(return_value=io.BytesIO(b"input"))),
        answer=AsyncMock(side_effect=[
            *flood_wait,
            *(SimpleNamespace(chat=SimpleNamespace(id=42), message_id=index)
              for index in (10, 11)),
        ]),
    )
    state = SimpleNamespace(
        get_data=AsyncMock(return_value={"tournament_id": str(UUID(int=3))}), clear=AsyncMock()
    )
    await handle_packet_document(
        message, BotBackend(gateway), object(), LocalizationService(), "en", state,
        "https://example.org/app",
    )
    assert message.answer.await_count == 2 + len(flood_wait)
    for index, call in enumerate(message.answer.await_args_list[len(flood_wait):], 1):
        assert f"Packet {index}" in call.args[0]
        buttons = [button for row in call.kwargs["reply_markup"].inline_keyboard for button in row]
        assert any(button.web_app and f"preview{index}" in button.web_app.url for button in buttons)
        assert any(button.callback_data == f"packet:draft:publish:{UUID(int=index)}"
                   for button in buttons)
    bindings = [call.args[1] for call in gateway.execute_update.await_args_list[1:]]

    assert [(binding.draft_id, binding.message_id) for binding in bindings] == [
        (UUID(int=1), 10), (UUID(int=2), 11),
    ]
    # The upload session stays open for further files instead of ending here.
    state.clear.assert_not_awaited()


async def test_reupload_deep_link_binds_draft_and_intake_uses_only_that_draft() -> None:
    from sitg_bot.bot.handlers.common import handle_start

    target = {"assignment_id": str(UUID(int=2)), "expected_version": 1}
    summary = {
        "draft_id": str(UUID(int=1)),
        "version": 2,
        "status": "awaiting_confirmation",
        "source_filename": "fixed.json",
        "ruleset_key": "si",
        "ruleset_version": 1,
        "packet_name": "Corrected",
        "theme_count": 1,
        "question_count": 5,
        "detected_authors": [],
        "errors": [],
        "warnings": [],
        "can_publish": True,
        "can_reject": True,
        "reupload_target": target,
        "launch_reference": "preview",
    }
    gateway = SimpleNamespace(
        execute_update=AsyncMock(
            side_effect=[
                SimpleNamespace(ok=True, data={**summary, "status": "uploaded"}),
                SimpleNamespace(ok=True, data=summary),
                SimpleNamespace(ok=True),
            ]
        )
    )
    message = SimpleNamespace(
        text=f"/start reupload_{UUID(int=1).hex}",
        document=SimpleNamespace(file_name="fixed.json", file_size=5),
        bot=SimpleNamespace(download=AsyncMock(return_value=io.BytesIO(b"input"))),
        answer=AsyncMock(
            return_value=SimpleNamespace(
                chat=SimpleNamespace(id=42),
                message_id=10,
            )
        ),
    )
    state = SimpleNamespace(
        clear=AsyncMock(),
        set_state=AsyncMock(),
        update_data=AsyncMock(),
        get_data=AsyncMock(return_value={"reupload_draft_id": str(UUID(int=1))}),
    )
    backend = BotBackend(gateway)
    await handle_start(
        message,
        backend,
        object(),
        LocalizationService(),
        "en",
        SimpleNamespace(context="tournament"),
        state,
    )
    state.update_data.assert_awaited_once_with(reupload_draft_id=str(UUID(int=1)))
    assert "ONE" in message.answer.await_args.args[0]
    await handle_packet_document(
        message,
        backend,
        object(),
        LocalizationService(),
        "en",
        state,
        "https://example.org/app",
    )
    operations = [call.args[1] for call in gateway.execute_update.await_args_list]
    assert [op.action for op in operations] == [
        ActionCode.PACKET_DRAFT_GET,
        ActionCode.PACKET_REUPLOAD_UPLOAD,
        ActionCode.PACKET_DRAFT_TELEGRAM_BIND,
    ]
    assert operations[1].draft_id == UUID(int=1)
    assert state.clear.await_count == 2
    buttons = [
        button
        for row in message.answer.await_args.kwargs["reply_markup"].inline_keyboard
        for button in row
    ]
    assert any(
        button.callback_data == f"packet:draft:publish:{UUID(int=1)}:2" for button in buttons
    )


async def test_flat_upload_and_reupload_prompts_are_json_only() -> None:
    from sitg_bot.bot.handlers.common import handle_start

    localization = LocalizationService()
    flat_eligibility = {
        "tournament_id": str(UUID(int=8)), "ruleset_key": "7o3x", "ruleset_version": 1,
        "accepted_extensions": [".json"], "maximum_bytes": 4194304,
        "upload_prompt": "7o3x accepts JSON only; use schema 7o3x.packet.v1 "
        "with ordered questions",
    }

    # Manager upload intake consumes the backend JSON-only eligibility projection.
    backend = SimpleNamespace(packet_upload_eligibility=AsyncMock(return_value=flat_eligibility))
    state = SimpleNamespace(set_state=AsyncMock(), update_data=AsyncMock())
    message = SimpleNamespace(answer=AsyncMock())
    await handle_manager_tournament_action(
        message,  # type: ignore[arg-type]
        "manager.tournament.packet_upload",
        backend,  # type: ignore[arg-type]
        object(),
        localization,
        "en",
        navigation(
            available_modes=["player", "manager"], active_mode="manager", context="tournament",
            selected_manager_tournament={
                "id": str(UUID(int=8)), "name": "Flat Cup", "slug": "flat-cup",
                "status": "active",
            },
            allowed_actions=["manager.tournament.packet_upload"],
        ),
        None,
        state=state,  # type: ignore[arg-type]
    )
    prompt = message.answer.await_args.args[0]
    assert "JSON" in prompt and "7o3x.packet.v1" in prompt
    assert "Upload DOCX or PDF" not in prompt
    assert message.answer.await_args.kwargs["reply_markup"] is None

    # Community upload keeps its warning but advertises the same JSON-only intake.
    message = SimpleNamespace(answer=AsyncMock())
    await handle_player_menu_action(
        message,  # type: ignore[arg-type]
        "player.tournament.packet_upload",
        backend,  # type: ignore[arg-type]
        object(),
        localization,
        "en",
        navigation(
            context="tournament",
            selected_player_tournament={
                "id": str(UUID(int=8)), "name": "Flat Cup", "slug": "flat-cup",
                "status": "active",
            },
            allowed_actions=["player.tournament.packet_upload"],
        ),
        state,  # type: ignore[arg-type]
        None,
    )
    prompt = message.answer.await_args.args[0]
    assert "cannot modify or delete" in prompt
    assert "JSON" in prompt and "7o3x.packet.v1" in prompt
    assert "DOCX or PDF files" not in prompt

    # The reupload deep link picks the flat correction prompt from the prepared draft.
    gateway = SimpleNamespace(execute_update=AsyncMock(return_value=SimpleNamespace(ok=True, data={
        "draft_id": str(UUID(int=1)), "version": 1, "status": "uploaded",
        "source_filename": None, "ruleset_key": "7o3x", "ruleset_version": 1,
        "reupload_target": {"assignment_id": str(UUID(int=2)), "expected_version": 1},
    })))
    message = SimpleNamespace(
        text=f"/start reupload_{UUID(int=1).hex}",
        answer=AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=42), message_id=10)),
    )
    state = SimpleNamespace(clear=AsyncMock(), set_state=AsyncMock(), update_data=AsyncMock())
    await handle_start(
        message,  # type: ignore[arg-type]
        BotBackend(gateway),
        object(),
        localization,
        "en",
        SimpleNamespace(context="tournament"),  # type: ignore[arg-type]
        state,  # type: ignore[arg-type]
    )
    prompt = message.answer.await_args.args[0]
    assert "ONE JSON file" in prompt and "7o3x.packet.v1" in prompt
    assert "DOCX" not in prompt
    # The SI prompts stay unchanged for legacy rulesets.
    assert "Send ONE DOCX, PDF or JSON file" in localization.text(
        "packet_upload.reupload_prompt", "en"
    )
    assert localization.catalogs["ru"]["packet_upload.json_prompt"].count("JSON") >= 1


async def test_packet_upload_accepts_several_files_in_one_session() -> None:
    summaries = [
        {
            "draft_id": str(UUID(int=index)), "version": 1,
            "status": "awaiting_confirmation", "source_filename": filename,
            "ruleset_key": "si", "ruleset_version": 1, "packet_name": f"Packet {index}",
            "theme_count": 6, "question_count": 30, "detected_authors": [],
            "errors": [], "warnings": [], "can_publish": True, "can_reject": True,
            "launch_reference": f"preview{index}",
        }
        for index, filename in ((1, "first.docx"), (2, "second.pdf"))
    ]
    gateway = SimpleNamespace(execute_update=AsyncMock(side_effect=[
        SimpleNamespace(ok=True, data={"drafts": [summaries[0]]}),
        SimpleNamespace(ok=True),
        SimpleNamespace(ok=True, data={"drafts": [summaries[1]]}),
        SimpleNamespace(ok=True),
    ]))
    state = SimpleNamespace(
        get_data=AsyncMock(return_value={"tournament_id": str(UUID(int=3))}), clear=AsyncMock()
    )
    for index, summary in enumerate(summaries, 1):
        filename = str(summary["source_filename"])
        message = SimpleNamespace(
            document=SimpleNamespace(file_name=filename, file_size=5),
            bot=SimpleNamespace(download=AsyncMock(return_value=io.BytesIO(b"input"))),
            answer=AsyncMock(return_value=SimpleNamespace(
                chat=SimpleNamespace(id=42), message_id=10 + index,
            )),
        )
        await handle_packet_document(
            message, BotBackend(gateway), object(), LocalizationService(), "en", state,
            "https://example.org/app",
        )
        assert f"Packet {index}" in message.answer.await_args.args[0]
    operations = [call.args[1] for call in gateway.execute_update.await_args_list]
    uploads = [
        operation for operation in operations if operation.action == ActionCode.PACKET_UPLOAD
    ]
    assert [upload.source_filename for upload in uploads] == ["first.docx", "second.pdf"]
    assert all(
        upload.tournament_id == UUID(int=3) and upload.source_base64 for upload in uploads
    )
    state.clear.assert_not_awaited()


async def test_packet_upload_warns_when_the_packet_has_no_themes() -> None:
    summary = {
        "draft_id": str(UUID(int=1)), "version": 1,
        "status": "validation_failed", "source_filename": "packets.docx",
        "ruleset_key": "si", "ruleset_version": 1, "packet_name": "",
        "theme_count": None, "question_count": None, "detected_authors": [],
        "errors": ["The document contains no packets with recognizable theme headings"],
        "warnings": [], "can_publish": False, "can_reject": True,
        "launch_reference": "preview1", "themes_missing": True,
    }
    gateway = SimpleNamespace(execute_update=AsyncMock(side_effect=[
        SimpleNamespace(ok=True, data=summary),
        SimpleNamespace(ok=True),
    ]))
    message = SimpleNamespace(
        document=SimpleNamespace(file_name="packets.docx", file_size=5),
        bot=SimpleNamespace(download=AsyncMock(return_value=io.BytesIO(b"input"))),
        answer=AsyncMock(side_effect=[
            SimpleNamespace(chat=SimpleNamespace(id=42), message_id=10),
            SimpleNamespace(chat=SimpleNamespace(id=42), message_id=11),
        ]),
    )
    state = SimpleNamespace(
        get_data=AsyncMock(return_value={"tournament_id": str(UUID(int=3))}), clear=AsyncMock()
    )
    await handle_packet_document(
        message, BotBackend(gateway), object(), LocalizationService(), "en", state,
        "https://example.org/app",
    )
    texts = [call.args[0] for call in message.answer.await_args_list]
    assert "Themes: —" in texts[0]
    assert "Questions: —" in texts[0]
    warning = texts[1]
    assert "Your packet has 0 themes!" in warning
    assert (
        'href="https://docs.google.com/document/d/14tTuPTJH9LX4eCpOzQuJ6SglKxrP-'
        'YYz15U2gqnHT0U/edit?tab=t.0">this prompt</a>' in warning
    )

async def test_packet_upload_delivers_similarity_warning_as_separate_message() -> None:
    similarity = (
        "A very similar packet already exists: “Packet 1” (packet ID "
        f"{UUID(int=7)}); used by tournaments: none. "
        "Consider rejecting this draft and adding the existing packet to the "
        "tournament by its packet ID instead."
    )
    summary = {
        "draft_id": str(UUID(int=1)), "version": 1,
        "status": "awaiting_confirmation", "source_filename": "packets.docx",
        "ruleset_key": "si", "ruleset_version": 1, "packet_name": "Packet copy",
        "theme_count": 6, "question_count": 30, "detected_authors": [],
        "errors": [],
        "warnings": ["Question 5 is missing its source.", similarity],
        "can_publish": True, "can_reject": True,
        "launch_reference": "preview1",
    }
    gateway = SimpleNamespace(execute_update=AsyncMock(side_effect=[
        SimpleNamespace(ok=True, data=summary),
        SimpleNamespace(ok=True),
    ]))
    message = SimpleNamespace(
        document=SimpleNamespace(file_name="packets.docx", file_size=5),
        bot=SimpleNamespace(download=AsyncMock(return_value=io.BytesIO(b"input"))),
        answer=AsyncMock(side_effect=[
            SimpleNamespace(chat=SimpleNamespace(id=42), message_id=10),
            SimpleNamespace(chat=SimpleNamespace(id=42), message_id=11),
        ]),
    )
    state = SimpleNamespace(
        get_data=AsyncMock(return_value={"tournament_id": str(UUID(int=3))}), clear=AsyncMock()
    )
    await handle_packet_document(
        message, BotBackend(gateway), object(), LocalizationService(), "en", state,
        "https://example.org/app",
    )
    texts = [call.args[0] for call in message.answer.await_args_list]
    assert "Packet copy" in texts[0]
    assert "Question 5 is missing its source." in texts[0]
    assert similarity not in texts[0]
    similarity_message = texts[1]
    assert similarity_message.startswith("⚠️❗️")
    assert "Your upload may be a duplicate!" in similarity_message
    assert similarity in similarity_message


def registration(*, step: str, locale: str = "ru", version: int = 2) -> RegistrationState:
    completed = ("real_name", "nickname", "telegram_public")
    position = completed.index(step) if step in completed else len(completed)
    return RegistrationState.model_validate(
        {
            "account": {
                "player_id": str(UUID(int=1)),
                "telegram_user_id": 42,
                "public_nickname": None,
                "preferred_locale": locale,
                "registration_status": "registration",
                "registration_completed_at": None,
                "profile_version": version,
            },
            "next_step": step,
            "completed_steps": completed[:position],
        }
    )


def navigation(**changes: object) -> NavigationState:
    values: dict[str, object] = {
        "account": {
            "player_id": str(UUID(int=1)),
            "telegram_user_id": 42,
            "public_nickname": "Player",
            "preferred_locale": "en",
            "registration_status": "active",
            "registration_completed_at": "2026-09-02T12:00:00+00:00",
            "profile_version": 3,
        },
        "available_modes": ["player"],
        "active_mode": "player",
        "context": "menu",
        "navigation_version": 0,
        "selected_player_tournament": None,
        "selected_manager_tournament": None,
        "active_lobby": None,
        "active_game": None,
        "allowed_actions": ["start", "menu", "help"],
    }
    values.update(changes)
    return NavigationState.model_validate(values)


def settings() -> SettingsState:
    return SettingsState.model_validate(
        {
            "profile_version": 4,
            "updated_at": "2026-09-03T10:15:00+00:00",
            "settings": [
                {
                    "key": "real_name",
                    "value_type": "text",
                    "labels": {"ru": "Настоящее имя", "en": "Real name"},
                    "value": "<Private Name>",
                    "localized_value": {
                        "ru": "<Private Name>",
                        "en": "<Private Name>",
                    },
                },
                {
                    "key": "telegram_public",
                    "value_type": "boolean",
                    "labels": {"ru": "Публичный Telegram", "en": "Public Telegram"},
                    "value": False,
                    "localized_value": {"ru": "Нет", "en": "No"},
                    "choices": [
                        {"value": False, "labels": {"ru": "Нет", "en": "No"}},
                        {"value": True, "labels": {"ru": "Да", "en": "Yes"}},
                    ],
                },
            ],
        }
    )


def token_inventory() -> TokenInventoryState:
    return TokenInventoryState.model_validate(
        {
            "items": [
                {
                    "source": "requested",
                    "request_id": str(UUID(int=20)),
                    "request_status": "approved",
                    "requested_at": "2026-09-03T09:00:00+00:00",
                    "tournament_name": "Autumn Open",
                    "decision_note": "Looks good",
                    "token_id": str(UUID(int=21)),
                    "fingerprint": "abcdef123456",
                    "token_status": "issued",
                    "issued_at": "2026-09-03T10:00:00+00:00",
                    "expires_at": "2026-09-04T10:00:00+00:00",
                    "used_at": None,
                    "tournament_id": None,
                    "revoked_at": None,
                    "delivery": {
                        "status": "pending",
                        "delivered_at": None,
                        "failed_at": None,
                        "failure_reason": None,
                    },
                }
            ],
            "next_cursor": None,
        }
    )


def token_request() -> TokenRequestState:
    return TokenRequestState.model_validate(
        {
            "request_id": str(UUID(int=20)),
            "requester_id": str(UUID(int=1)),
            "requester_nickname": "Manager <One>",
            "requester_real_name": "Manager One",
            "requester_telegram_username": "manager_one",
            "requester_telegram_user_id": 42,
            "tournament_name": "Autumn Open",
            "status": "pending",
            "justification": "Original packet",
            "decision_note": None,
            "decided_by_id": None,
            "created_at": "2026-09-03T09:00:00+00:00",
            "decided_at": None,
            "token_id": None,
            "token_fingerprint": None,
            "token_expires_at": None,
            "delivery": None,
        }
    )


def test_catalogs_are_complete_and_escape_user_controlled_html() -> None:
    localization = LocalizationService()

    assert set(localization.catalogs["ru"]) == set(localization.catalogs["en"])
    rendered = localization.text(
        "navigation.tournament", "en", tournament="<script>alert(1)</script>"
    )

    assert "<script>" not in rendered
    assert "&lt;script&gt;" in rendered


def test_catalog_validation_rejects_missing_keys_and_invalid_markup() -> None:
    with pytest.raises(CatalogError, match="key mismatch"):
        LocalizationService({"ru": {"one": "Один"}, "en": {}})
    with pytest.raises(CatalogError, match="Unsupported translated HTML"):
        LocalizationService({"ru": {"one": "<div>Один</div>"}, "en": {"one": "<div>One</div>"}})


def test_catalog_validation_permits_only_plain_http_links() -> None:
    link = '<a href="https://example.org/prompts">prompt</a>'
    LocalizationService({"ru": {"one": f"Один {link}"}, "en": {"one": f"One {link}"}})
    for invalid in (
        '<a href="javascript:alert(1)">link</a>',
        '<a href="https://example.org" target="_blank">link</a>',
        "<a>link</a>",
    ):
        with pytest.raises(CatalogError, match="Translated links"):
            LocalizationService({"ru": {"one": f"Один {invalid}"}, "en": {"one": f"One {invalid}"}})


def test_catalog_link_placeholders_require_http_urls() -> None:
    localization = LocalizationService(
        {"ru": {"one": '<a href="{url}">link</a>'}, "en": {"one": '<a href="{url}">link</a>'}}
    )

    rendered = localization.text("one", "en", url="https://example.org/terms")
    assert rendered == '<a href="https://example.org/terms">link</a>'
    with pytest.raises(CatalogError, match="http\\(s\\) URL"):
        localization.text("one", "en", url="javascript:alert(1)")
    with pytest.raises(CatalogError, match="http\\(s\\) URL"):
        localization.text("one", "en", url="not a url")
    with pytest.raises(CatalogError, match="http\\(s\\) URL"):
        localization.text("one", "en")


@pytest.mark.parametrize("step", ("real_name", "nickname", "telegram_public"))
def test_every_registration_step_has_a_localized_presenter(step: str) -> None:
    localization = LocalizationService()

    for locale in ("ru", "en"):
        model = registration_prompt(registration(step=step, locale=locale), localization, locale)
        expected = localization.text(f"registration.{step}.prompt", locale)
        if step == "real_name":
            expected = (
                localization.text("registration.sensitive_warning", locale) + "\n\n" + expected
            )
        assert model.text == expected
        if step == "telegram_public":
            assert isinstance(model.keyboard, ReplyKeyboardModel)


def test_registration_consent_accepts_explicit_answers_in_both_locales() -> None:
    localization = LocalizationService()

    assert parse_consent(" дА ", localization) is True
    assert parse_consent("YES", localization) is True
    assert parse_consent("Нет", localization) is False
    assert parse_consent("Default", localization) is None
    assert parse_consent("maybe", localization) is None


def test_game_keyboard_overrides_saved_manager_context() -> None:
    state = navigation(
        available_modes=["player", "manager"],
        active_mode="player",
        context="game",
        active_game={
            "id": str(UUID(int=4)),
            "tournament_id": str(UUID(int=5)),
            "status": "active",
            "phase": "question",
            "version": 8,
            "joined": True,
            "active": True,
            "can_reconnect": False,
        },
    )

    model = menu_message(state, LocalizationService(), "en")

    assert model.keyboard.rows == (("+",), ("||", "!"))
    assert "buzz" in model.text.lower()


def test_player_menu_keyboard_contains_only_authorized_snapshot_actions() -> None:
    state = navigation(
        available_modes=["player", "manager"],
        allowed_actions=[
            "player.menu",
            "player.settings",
            "player.history",
            "player.other",
            "mode.switch",
        ],
    )

    model = menu_message(state, LocalizationService(), "en")

    assert isinstance(model.keyboard, ReplyKeyboardModel)
    labels = {label for row in model.keyboard.rows for label in row}
    assert labels == {"Other...", "Switch mode"}
    assert "Settings" not in labels
    assert "Library" not in labels


def test_player_menu_exposes_notifications_when_authorized() -> None:
    state = navigation(allowed_actions=["player.menu", "notifications", "player.other"])

    model = menu_message(state, LocalizationService(), "en")

    assert isinstance(model.keyboard, ReplyKeyboardModel)
    assert tuple(label for row in model.keyboard.rows for label in row) == (
        "Notifications",
        "Other...",
    )


def test_registered_author_notification_uses_requested_copy() -> None:
    text = notification_text(
        "author.registered",
        {"author_name": "Ada Lovelace", "tournament_name": "Autumn Open"},
        LocalizationService(),
        "en",
    )

    assert text == (
        'You have been registered as author "Ada Lovelace" for tournament "Autumn Open". '
        "Consider linking your account to your author profile with Other -> Link author option. "
        "If you think there has been a mistake, contact tournament's manager or admin."
    )


def test_other_menu_groups_profile_actions_and_back_navigation() -> None:
    state = navigation(
        allowed_actions=[
            "player.menu",
            "player.settings",
            "player.setting.set",
            "player.authors",
            "player.players",
            "player.author_link",
            "player.tester_link",
            "player.rating",
            "player.history",
            "player.other",
        ]
    )

    model = other_menu_message(state, LocalizationService(), "en")

    assert isinstance(model.keyboard, ReplyKeyboardModel)
    assert tuple(label for row in model.keyboard.rows for label in row) == (
        "Settings",
        "Set setting",
        "Authors",
        "Players",
        "Link to author",
        "Link to tester",
        "Back",
    )


def test_mode_selector_localizes_only_authorized_alternatives() -> None:
    state = navigation(
        available_modes=["player", "manager", "admin"],
        allowed_actions=["mode.switch", "player.menu"],
    )

    model = mode_message(state, LocalizationService(), "ru")

    assert isinstance(model.keyboard, InlineKeyboardModel)
    assert tuple(button.text for row in model.keyboard.rows for button in row) == (
        "Организатор",
        "Администратор",
    )
    assert tuple(button.callback_data for row in model.keyboard.rows for button in row) == (
        "mode:set:manager",
        "mode:set:admin",
    )


def test_manager_menu_keyboard_is_derived_from_allowed_actions() -> None:
    state = navigation(
        available_modes=["player", "manager"],
        active_mode="manager",
        allowed_actions=[
            "manager.menu",
            "manager.tournament.select",
            "manager.token.request",
            "manager.tokens",
            "manager.appeals",
            "manager.tournament.create",
            "notifications",
            "mode.switch",
        ],
    )

    model = menu_message(state, LocalizationService(), "en")

    assert isinstance(model.keyboard, ReplyKeyboardModel)
    assert tuple(label for row in model.keyboard.rows for label in row) == (
        "Select tournament",
        "Request tournament token",
        "My tokens",
        "Appeals",
        "Create tournament",
        "Notifications",
        "Switch mode",
    )


def test_manager_tournament_context_renders_profile_and_quit() -> None:
    state = navigation(
        available_modes=["player", "manager"],
        active_mode="manager",
        context="tournament",
        selected_manager_tournament={
            "id": str(UUID(int=8)),
            "name": "Managed Cup",
            "slug": "managed-cup",
            "status": "active",
        },
        allowed_actions=[
            "manager.tournament",
            "manager.tournament.profile",
            "notifications",
            "manager.tournament.quit",
        ],
    )

    model = menu_message(state, LocalizationService(), "en")

    assert isinstance(model.keyboard, ReplyKeyboardModel)
    assert tuple(label for row in model.keyboard.rows for label in row) == (
        "Tournament profile",
        "Quit to menu",
    )


def test_player_tournament_context_is_capability_derived() -> None:
    state = navigation(
        context="tournament",
        selected_player_tournament={
            "id": str(UUID(int=8)),
            "name": "Player Cup",
            "slug": "player-cup",
            "status": "active",
        },
        allowed_actions=[
            "player.tournament.create_lobby",
            "player.tournament.info",
            "notifications",
            "player.tournament.quit",
        ],
    )

    model = menu_message(state, LocalizationService(), "en")

    assert isinstance(model.keyboard, ReplyKeyboardModel)
    assert tuple(label for row in model.keyboard.rows for label in row) == (
        "Create lobby",
        "Info",
        "Quit to menu",
    )


@pytest.mark.parametrize("allowed", [False, True])
async def test_player_tournament_upload_submenu_and_permission(allowed) -> None:
    actions = TelegramNavigationService._allowed_actions(
        active_mode="player", context="tournament", available_modes=("player",),
        active_lobby=None, active_game=None, selected_player=None,
    )
    nav = navigation(
        context="tournament", allowed_actions=actions,
        selected_player_tournament={
            "id": str(UUID(int=8)), "name": "Player Cup", "slug": "player-cup",
            "status": "active",
        },
    )
    localization = LocalizationService()
    menu = menu_message(nav, localization, "en")
    assert "Other..." in {label for row in menu.keyboard.rows for label in row}
    assert "Upload packet" not in {label for row in menu.keyboard.rows for label in row}
    other = other_menu_message(nav, localization, "en")
    assert other.keyboard.rows == (("Chats",), ("Upload packet",), ("Back",))
    backend = SimpleNamespace(packet_upload_eligibility=AsyncMock(
        return_value={"maximum_bytes": 4194304},
        side_effect=None if allowed else GatewayCallError(GatewayResponse(
            action=ActionCode.PACKET_UPLOAD_ELIGIBILITY, correlation_id=UUID(int=99), ok=False,
            error={"code": "forbidden", "message_key": "error.forbidden"},
        )),
    ))
    state = SimpleNamespace(set_state=AsyncMock(), update_data=AsyncMock())
    message = SimpleNamespace(answer=AsyncMock())
    await handle_player_menu_action(
        message, "player.tournament.packet_upload", backend, object(), localization, "en",
        nav, state, None,
    )
    assert backend.packet_upload_eligibility.await_args.kwargs["tournament_id"] == UUID(int=8)
    if allowed:
        state.set_state.assert_awaited_once_with(PacketUploadState.waiting_document)
        state.update_data.assert_awaited_once_with(
            tournament_id=str(UUID(int=8)), maximum_bytes=4194304,
        )
        assert "cannot modify or delete" in message.answer.await_args.args[0]
        assert "DOCX or PDF" in message.answer.await_args.args[0]
    else:
        state.set_state.assert_not_awaited()
        assert "unavailable" in message.answer.await_args.args[0]


@pytest.mark.parametrize("max_players", [None, 6])
async def test_bot_lobby_creation_defers_capacity_to_tournament_unless_explicit(
    max_players,
) -> None:
    gateway = SimpleNamespace(execute_update=AsyncMock(return_value=SimpleNamespace(
        ok=True,
        data={
            "lobby": {
                "id": str(UUID(int=9)), "version": 1,
                "tournament_id": str(UUID(int=8)), "status": "assembling",
            },
            "launch_reference": {
                "value": "opaque-lobby", "expires_at": "2099-01-01",
            },
        },
    )))
    claim = object()
    kwargs = {} if max_players is None else {"max_players": max_players}

    created = await BotBackend(gateway).create_lobby(
        claim, tournament_id=UUID(int=8), **kwargs,
    )

    gateway.execute_update.assert_awaited_once()
    sent_claim, operation = gateway.execute_update.await_args.args
    assert sent_claim is claim
    assert operation.action == ActionCode.LOBBY_CREATE
    assert operation.tournament_id == UUID(int=8)
    assert operation.max_players == max_players
    assert created.lobby_id == UUID(int=9)


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("queued_first", [False, True])
async def test_player_lobby_creation_uses_the_selected_tournament(queued_first, saved) -> None:
    from sitg_bot.bot.lobby_delivery import LobbyDelivery

    created = SimpleNamespace(
        value="opaque-lobby",
        telegram_payload="lr_opaque-lobby",
        has_last_game_settings=saved,
        lobby_id=UUID(int=9),
    )
    lobby_nav = navigation(
        context="lobby",
        active_lobby={
            "id": str(UUID(int=9)),
            "tournament_id": str(UUID(int=8)),
            "version": 1,
            "status": "assembling",
        },
        allowed_actions=["lobby.ready", "lobby.info", "lobby.leave", "back"],
    )
    backend = SimpleNamespace(
        create_lobby=AsyncMock(return_value=created),
        navigation=AsyncMock(return_value=lobby_nav),
        lobby_info=AsyncMock(
            return_value={
                "tournament_name": "Player Cup",
                "members": [{"role": "player"}],
                "max_players": 4,
                "expires_at": "2099-01-01",
                "invitation_code": "a" * 32,
            }
        ),
    )
    message = SimpleNamespace(
        answer=AsyncMock(),
        bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="test_bot"))),
    )
    claim = SimpleNamespace()
    message.chat = SimpleNamespace(id=42)
    message.from_user = SimpleNamespace(id=42)
    bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=[SimpleNamespace(message_id=i) for i in (10, 11, 12)]),
        edit_message_text=AsyncMock(), delete_message=AsyncMock(),
    )
    presentation = {
        "active": True, "version": 1, "messages": {}, "lobby": backend.lobby_info.return_value,
        "launch_reference": "opaque-lobby", "expires_at": "2099-01-01",
    }

    async def request(action, **params):
        if action == "telegram.navigation.snapshot":
            return lobby_nav.model_dump(mode="json")
        if action == "telegram.lobby.record":
            presentation["messages"] = dict(params["messages"])
        return {**presentation, "messages": dict(presentation["messages"])}

    protocol = SimpleNamespace(request=AsyncMock(side_effect=request))
    backend.lobby_delivery = LobbyDelivery(
        bot, LocalizationService(), protocol, "https://mini.example.test/app", "test_bot",
    )
    payload = {"recipient_telegram_user_id": 42, "lobby_id": str(UUID(int=9)), "locale": "en"}
    queued_task = None

    async def current_navigation(*args):
        nonlocal queued_task
        if queued_first:
            queued_task = asyncio.create_task(backend.lobby_delivery(payload))
            await asyncio.sleep(0)
            bot.send_message.assert_not_awaited()
        return lobby_nav

    backend.navigation.side_effect = current_navigation
    selected = {
        "id": str(UUID(int=8)),
        "name": "Player Cup",
        "slug": "player-cup",
        "status": "active",
    }

    await handle_player_menu_action(
        message,  # type: ignore[arg-type]
        player_action="player.tournament.create_lobby",
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=claim,  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(
            context="tournament",
            selected_player_tournament=selected,
            allowed_actions=["player.tournament.create_lobby"],
        ),
        state=SimpleNamespace(),  # type: ignore[arg-type]
        launch_links="https://mini.example.test/app",
    )

    backend.create_lobby.assert_awaited_once_with(claim, tournament_id=UUID(int=8))
    assert message.answer.await_count == int(saved)
    if saved:
        assert message.answer.await_args.args[0] == (
            "Do you want to load settings from your last game?"
        )
    if queued_task is not None:
        await queued_task
    else:
        await backend.lobby_delivery(payload)
    bot.delete_message.assert_not_awaited()
    bot.edit_message_text.assert_not_awaited()
    assert bot.send_message.await_count == 3
    text = bot.send_message.await_args_list[1].args[1]
    assert bot.send_message.await_args_list[1].kwargs.get("reply_markup") is None
    assert "Player Cup" in text and "1/4" in text and "https://t.me/test_bot?start=join_" in text
    labels = [
        button.text
        for row in bot.send_message.await_args_list[0].kwargs["reply_markup"].keyboard
        for button in row
    ]
    assert "Ready" in labels and "Lobby info" in labels and "Back" in labels


async def test_player_profile_action_opens_own_mini_app_profile() -> None:
    message = SimpleNamespace(answer=AsyncMock())

    await handle_player_menu_action(
        message,  # type: ignore[arg-type]
        player_action="player.profile",
        backend=SimpleNamespace(),  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(allowed_actions=["player.profile"]),
        state=SimpleNamespace(),  # type: ignore[arg-type]
        launch_links="https://mini.example.test/app",
    )

    assert message.answer.await_count == 1
    assert "Open your player profile" in message.answer.await_args.args[0]
    button = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.text == "Open profile"
    url = urlsplit(button.web_app.url)
    assert url._replace(query="").geturl() == f"https://mini.example.test/app/players/{UUID(int=1)}"
    assert parse_qs(url.query)["_launch"] == ["1"]


async def test_player_profile_action_without_launch_links_keeps_placeholder() -> None:
    message = SimpleNamespace(answer=AsyncMock())

    await handle_player_menu_action(
        message,  # type: ignore[arg-type]
        player_action="player.profile",
        backend=SimpleNamespace(),  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(allowed_actions=["player.profile"]),
        state=SimpleNamespace(),  # type: ignore[arg-type]
        launch_links=None,
    )

    assert "My profile" in message.answer.await_args.args[0]
    assert message.answer.await_args.kwargs["reply_markup"] is None


@pytest.mark.parametrize("route, label", [("authors", "Authors"), ("players", "Players")])
async def test_player_directory_action_opens_mini_app(route: str, label: str) -> None:
    message = SimpleNamespace(answer=AsyncMock())
    await handle_player_menu_action(
        message,
        player_action=f"player.{route}",
        backend=SimpleNamespace(),
        telegram_update_claim=SimpleNamespace(),
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(allowed_actions=[f"player.{route}"]),
        state=SimpleNamespace(),
        launch_links="https://mini.example.test/app",
    )
    button = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.text == label
    assert button.web_app.url == f"https://mini.example.test/app/{route}?_launch=1"


async def test_player_ongoing_action_opens_ongoing_mini_app_list() -> None:
    message = SimpleNamespace(answer=AsyncMock())

    await handle_player_menu_action(
        message,  # type: ignore[arg-type]
        player_action="player.ongoing",
        backend=SimpleNamespace(),  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(allowed_actions=["player.ongoing"]),
        state=SimpleNamespace(),  # type: ignore[arg-type]
        launch_links="https://mini.example.test/app",
    )

    assert message.answer.await_count == 1
    assert "Open the list of ongoing games" in message.answer.await_args.args[0]
    button = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.text == "Open ongoing games"
    assert button.web_app.url == "https://mini.example.test/app/ongoing?_launch=1"


@pytest.mark.parametrize("locale", ["en", "ru"])
async def test_player_tester_link_opens_private_window(locale) -> None:
    message = SimpleNamespace(answer=AsyncMock())
    await handle_player_menu_action(
        message,  # type: ignore[arg-type]
        player_action="player.tester_link",
        backend=SimpleNamespace(),  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale=locale,
        navigation=navigation(allowed_actions=["player.tester_link"]),
        state=SimpleNamespace(),  # type: ignore[arg-type]
        launch_links="https://mini.example.test/app",
    )
    button = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.web_app.url == "https://mini.example.test/app/testers/link?_launch=1"


@pytest.mark.parametrize("locale", ["en", "ru"])
def test_tester_link_notifications_render_names_and_decision(locale) -> None:
    localization = LocalizationService()
    created = notification_text(
        "tester_link.request_created",
        {"player_nickname": "<Player>", "tester_name": "<Tester>"},
        localization,
        locale,
    )
    assert "&lt;Player&gt;" in created and "&lt;Tester&gt;" in created
    decided = notification_text(
        "tester_link.request_decided",
        {"status": "approved"},
        localization,
        locale,
    )
    assert "approved" in decided
    assert "tester_link.request_decided" not in decided


async def test_player_tournament_info_action_opens_tournament_profile_window() -> None:
    backend = SimpleNamespace(
        tournament_info=AsyncMock(return_value={"tournament": {"status": "completed"}}),
    )
    message = SimpleNamespace(answer=AsyncMock())

    await handle_player_menu_action(
        message,  # type: ignore[arg-type]
        player_action="player.tournament.info",
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(
            context="tournament",
            selected_player_tournament={
                "id": str(UUID(int=8)),
                "name": "Player Cup",
                "slug": "player-cup",
                "status": "active",
            },
            allowed_actions=["player.tournament.info"],
        ),
        state=SimpleNamespace(),  # type: ignore[arg-type]
        launch_links="https://mini.example.test/app",
    )

    backend.tournament_info.assert_awaited_once()
    assert "Player Cup" in message.answer.await_args.args[0]
    button = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.web_app.url == (
        f"https://mini.example.test/app/tournaments/{UUID(int=8)}?_launch=1"
    )


async def test_player_tournament_leaders_action_opens_profile_leaders_section() -> None:
    message = SimpleNamespace(answer=AsyncMock())

    await handle_player_menu_action(
        message,  # type: ignore[arg-type]
        player_action="player.tournament.leaders",
        backend=SimpleNamespace(),  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(
            context="tournament",
            selected_player_tournament={
                "id": str(UUID(int=8)),
                "name": "Player Cup",
                "slug": "player-cup",
                "status": "active",
            },
            allowed_actions=["player.tournament.leaders"],
        ),
        state=SimpleNamespace(),  # type: ignore[arg-type]
        launch_links="https://mini.example.test/app",
    )

    assert "Open the tournament profile" in message.answer.await_args.args[0]
    button = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.text == "Leaders"
    url = urlsplit(button.web_app.url)
    assert url._replace(query="").geturl() == (
        f"https://mini.example.test/app/tournaments/{UUID(int=8)}"
    )
    assert parse_qs(url.query)["section"] == ["leaders"]


async def test_player_ongoing_action_without_launch_links_keeps_placeholder() -> None:
    message = SimpleNamespace(answer=AsyncMock())

    await handle_player_menu_action(
        message,  # type: ignore[arg-type]
        player_action="player.ongoing",
        backend=SimpleNamespace(),  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(allowed_actions=["player.ongoing"]),
        state=SimpleNamespace(),  # type: ignore[arg-type]
        launch_links=None,
    )

    assert "Ongoing games" in message.answer.await_args.args[0]
    assert message.answer.await_args.kwargs["reply_markup"] is None


async def test_manager_profile_action_opens_the_selected_tournament_profile() -> None:
    backend = SimpleNamespace()
    message = SimpleNamespace(answer=AsyncMock())
    claim = SimpleNamespace()

    await handle_manager_tournament_action(
        message,  # type: ignore[arg-type]
        manager_tournament_action="manager.tournament.profile",
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=claim,  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(
            available_modes=["player", "manager"],
            active_mode="manager",
            context="tournament",
            selected_manager_tournament={
                "id": str(UUID(int=8)),
                "name": "Managed Cup",
                "slug": "managed-cup",
                "status": "active",
            },
            allowed_actions=["manager.tournament.profile"],
        ),
        launch_links="https://mini.example.test/app",
    )

    markup = message.answer.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].web_app.url == (
        f"https://mini.example.test/app/tournaments/{UUID(int=8)}?_launch=1"
    )


async def test_manager_management_action_uses_an_actor_bound_launch_reference() -> None:
    backend = SimpleNamespace(
        tournament_management_link=AsyncMock(
            return_value=SimpleNamespace(
                value="opaque-reference",
                telegram_payload="lr_opaque-reference",
            )
        )
    )
    message = SimpleNamespace(answer=AsyncMock())
    claim = SimpleNamespace()

    await handle_manager_tournament_action(
        message,  # type: ignore[arg-type]
        manager_tournament_action="manager.tournament.management",
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=claim,  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(
            available_modes=["player", "manager"],
            active_mode="manager",
            context="tournament",
            selected_manager_tournament={
                "id": str(UUID(int=8)),
                "name": "Managed Cup",
                "slug": "managed-cup",
                "status": "active",
            },
            allowed_actions=["manager.tournament.management"],
        ),
        launch_links="https://mini.example.test/app",
    )

    backend.tournament_management_link.assert_awaited_once_with(claim)
    markup = message.answer.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].web_app.url == (
        "https://mini.example.test/app/manager/tournaments/opaque-reference/management"
        "?tgWebAppStartParam=lr_opaque-reference"
    )


def test_manager_token_presenters_show_metadata_and_protect_one_time_secret() -> None:
    localization = LocalizationService()
    inventory_model = token_inventory_message(token_inventory(), localization, "en")
    request_model = token_request_result(
        TokenRequestState.model_validate(
            {
                "request_id": str(UUID(int=20)),
                "requester_id": str(UUID(int=1)),
                "requester_nickname": "Manager",
                "status": "pending",
                "justification": None,
                "decision_note": None,
                "decided_by_id": None,
                "created_at": "2026-09-03T09:00:00+00:00",
                "decided_at": None,
                "token_id": None,
                "token_fingerprint": None,
                "token_expires_at": None,
                "delivery": None,
            }
        ),
        localization,
        "en",
    )
    delivered_model = delivered_token_message(
        DeliveredCreationTokenState.model_validate(
            {
                "token_id": str(UUID(int=21)),
                "token": "<one-time-secret>",
                "fingerprint": "abcdef123456",
                "expires_at": "2026-09-04T10:00:00+00:00",
            }
        ),
        localization,
        "en",
    )

    assert "approved" in inventory_model.text
    assert "Autumn Open" in inventory_model.text
    assert "Looks good" in inventory_model.text
    assert "abcdef123456" in inventory_model.text
    assert isinstance(inventory_model.keyboard, InlineKeyboardModel)
    assert inventory_model.keyboard.rows[0][0].callback_data == (
        f"manager:token_claim:{UUID(int=20)}"
    )
    assert "pending" in request_model.text
    assert delivered_model.protect_content is True
    assert "&lt;one-time-secret&gt;" in delivered_model.text
    assert "<one-time-secret>" not in delivered_model.text


async def test_token_request_commentary_is_submitted_or_skipped() -> None:
    request = token_request()
    backend = SimpleNamespace(request_tournament_token=AsyncMock(return_value=request))
    state = SimpleNamespace(
        get_data=AsyncMock(return_value={"tournament_name": "Autumn Open"}),
        clear=AsyncMock(),
    )
    message = SimpleNamespace(text="Skip", answer=AsyncMock())
    claim = SimpleNamespace()

    await handle_token_request_commentary(
        message,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=claim,  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(
            available_modes=["player", "manager"],
            active_mode="manager",
            allowed_actions=["manager.menu", "manager.token.request"],
        ),
        state=state,  # type: ignore[arg-type]
    )

    backend.request_tournament_token.assert_awaited_once_with(
        claim,
        tournament_name="Autumn Open",
        commentary=None,
    )
    state.clear.assert_awaited_once()


async def test_back_from_token_commentary_cancels_workflow_and_restores_menu() -> None:
    backend = SimpleNamespace(request_tournament_token=AsyncMock())
    state = SimpleNamespace(clear=AsyncMock())
    message = SimpleNamespace(text="Back", answer=AsyncMock())

    await handle_token_request_commentary(
        message,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(
            available_modes=["player", "manager"],
            active_mode="manager",
            allowed_actions=["manager.menu", "manager.token.request"],
        ),
        state=state,  # type: ignore[arg-type]
    )

    state.clear.assert_awaited_once()
    backend.request_tournament_token.assert_not_awaited()
    assert "Manager" in message.answer.await_args.args[0]


# Server-provided creation descriptors: Ladder accepts si and 7o3x, Classic only si.
_CREATION_OPTIONS = (
    {"key": "ladder", "name": "Ladder", "rulesets": ["si", "7o3x"]},
    {"key": "classic", "name": "Classic", "rulesets": ["si"]},
)


async def test_back_in_creation_wizard_returns_to_previous_step() -> None:
    state = SimpleNamespace(
        get_data=AsyncMock(return_value={"game_ruleset_key": "si", "type_key": "ladder"}),
        set_state=AsyncMock(), update_data=AsyncMock(),
    )
    message = SimpleNamespace(text="Back", answer=AsyncMock())
    backend = SimpleNamespace(
        tournament_creation_options=AsyncMock(return_value=_CREATION_OPTIONS),
    )

    await handle_tournament_visibility(
        message,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        state=state,  # type: ignore[arg-type]
    )

    state.set_state.assert_awaited_once_with(TournamentCreationState.entering_ruleset)
    assert "ruleset" in message.answer.await_args.args[0].lower()


@pytest.mark.parametrize("value", ["Ladder", "Classical", "classic"])
async def test_creation_type_skips_dates_and_back_returns_to_type(value: str) -> None:
    state = SimpleNamespace(
        get_data=AsyncMock(return_value={"type_key": "classic"}),
        set_state=AsyncMock(), update_data=AsyncMock(),
    )
    message = SimpleNamespace(text=value, answer=AsyncMock())
    localization = LocalizationService()
    backend = SimpleNamespace(
        tournament_creation_options=AsyncMock(return_value=_CREATION_OPTIONS),
    )
    claim = SimpleNamespace()
    await handle_tournament_type(message, backend, claim, localization, "en", state)
    state.update_data.assert_any_await(
        type_key="ladder" if value == "Ladder" else "classic"
    )
    state.set_state.assert_awaited_once_with(TournamentCreationState.entering_ruleset)
    message.text = "Back"
    await handle_tournament_ruleset(message, backend, claim, localization, "en", state)
    state.set_state.assert_awaited_with(TournamentCreationState.entering_type)


async def test_creation_ruleset_step_offers_server_choices_and_rejects_incompatible() -> None:
    """The wizard renders server-provided rulesets and keeps 7o3x out of Classic."""
    localization = LocalizationService()
    backend = SimpleNamespace(
        tournament_creation_options=AsyncMock(return_value=_CREATION_OPTIONS),
    )
    claim = SimpleNamespace()

    # Ladder offers both si and 7o3x from the server projection.
    ladder_state = SimpleNamespace(
        get_data=AsyncMock(return_value={"type_key": "ladder"}),
        set_state=AsyncMock(), update_data=AsyncMock(),
    )
    ladder_prompt = SimpleNamespace(text="Ladder", answer=AsyncMock())
    await handle_tournament_type(ladder_prompt, backend, claim, localization, "en", ladder_state)
    keyboard = ladder_prompt.answer.await_args.args[0]
    offered = ladder_prompt.answer.await_args.kwargs["reply_markup"].keyboard
    labels = {button.text for row in offered for button in row}
    assert {"si", "7o3x"} <= labels
    assert "ruleset" in keyboard.lower()

    # 7o3x is accepted for a Ladder tournament.
    accept_state = SimpleNamespace(
        get_data=AsyncMock(return_value={"type_key": "ladder"}),
        set_state=AsyncMock(), update_data=AsyncMock(),
    )
    accept_message = SimpleNamespace(text="7o3x", answer=AsyncMock())
    await handle_tournament_ruleset(
        accept_message, backend, claim, localization, "en", accept_state,
    )
    accept_state.update_data.assert_any_await(game_ruleset_key="7o3x")
    accept_state.set_state.assert_awaited_once_with(TournamentCreationState.entering_visibility)

    # 7o3x is rejected for a Classic tournament (only si is offered).
    classic_state = SimpleNamespace(
        get_data=AsyncMock(return_value={"type_key": "classic"}),
        set_state=AsyncMock(), update_data=AsyncMock(),
    )
    classic_message = SimpleNamespace(text="7o3x", answer=AsyncMock())
    await handle_tournament_ruleset(
        classic_message, backend, claim, localization, "en", classic_state,
    )
    classic_state.set_state.assert_not_awaited()
    assert "ruleset" in classic_message.answer.await_args.args[0].lower()


@pytest.mark.parametrize("locale", ["en", "ru"])
def test_creation_keyboard_offers_types_and_visibilities(locale: str) -> None:
    localization = LocalizationService()
    for field, choices in [
        ("type", ("Ladder", "Classical")), ("visibility", ("Private", "Public"))
    ]:
        model = _creation_prompt(field, choices[0], localization, locale)
        assert isinstance(model.keyboard, ReplyKeyboardModel)
        assert model.keyboard.rows == (choices, (localization.text("button.back", locale),))


def test_tournament_language_choices_are_localized_and_extensible() -> None:
    localization = LocalizationService()

    english = tournament_language_keyboard(localization, "en")
    russian = tournament_language_keyboard(localization, "ru")

    assert tuple(label for row in english.rows for label in row) == (
        "English",
        "Русский",
        "Other",
        "Back",
    )
    assert tuple(label for row in russian.rows for label in row) == (
        "English",
        "Русский",
        "Другой",
        "Назад",
    )


@pytest.mark.parametrize("locale", ["en", "ru"])
def test_tournament_start_reminder_is_localized_and_escapes_name(locale):
    text = notification_text(
        "tournament.start_due", {"name": "Cup <test>"}, LocalizationService(), locale,
    )
    assert "Cup &lt;test&gt;" in text
    assert "<test>" not in text


def test_admin_menu_keyboard_is_derived_from_allowed_actions() -> None:
    state = navigation(
        available_modes=["player", "manager", "admin"],
        active_mode="admin",
        allowed_actions=[
            "admin.menu",
            "admin.token_requests.pending",
            "admin.management",
            "notifications",
            "mode.switch",
        ],
    )

    model = menu_message(state, LocalizationService(), "en")

    assert isinstance(model.keyboard, ReplyKeyboardModel)
    assert tuple(label for row in model.keyboard.rows for label in row) == (
        "Pending token requests",
        "Management",
        "Notifications",
        "Switch mode",
    )


@pytest.mark.parametrize("locale", ["en", "ru"])
async def test_admin_management_menu_action_opens_mini_app(locale: str) -> None:
    message = SimpleNamespace(answer=AsyncMock())
    state = SimpleNamespace(clear=AsyncMock())
    localization = LocalizationService()

    await handle_admin_menu_action(
        message,  # type: ignore[arg-type]
        admin_action="admin.management",
        backend=SimpleNamespace(),  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        callback_references=CallbackReferenceStore(),
        localization=localization,
        locale=locale,
        navigation=navigation(active_mode="admin", allowed_actions=["admin.management"]),
        state=state,  # type: ignore[arg-type]
        launch_links="https://mini.example.test/app",
    )

    state.clear.assert_awaited_once()
    message.answer.assert_awaited_once()
    assert message.answer.await_args.args[0] == localization.text(
        "miniapp.admin_management.prompt", locale
    )
    button = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.text == localization.text("button.admin.management", locale)
    assert button.web_app.url == "https://mini.example.test/app/admin/management?_launch=1"


async def test_admin_authentication_prompts_then_deletes_credential() -> None:
    state = SimpleNamespace(clear=AsyncMock(), set_state=AsyncMock())
    start_message = SimpleNamespace(answer=AsyncMock())
    start_backend = SimpleNamespace(admin_authentication_available=AsyncMock(return_value=True))

    await handle_admin_authentication_start(
        start_message,  # type: ignore[arg-type]
        backend=start_backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(),
        state=state,  # type: ignore[arg-type]
    )

    state.set_state.assert_awaited_once()
    assert "credential" in start_message.answer.await_args.args[0].lower()

    authenticated = navigation(
        available_modes=["player", "manager", "admin"],
        active_mode="admin",
        allowed_actions=["admin.menu", "mode.switch"],
    )
    backend = SimpleNamespace(
        authenticate_admin=AsyncMock(return_value=authenticated),
        pending_token_requests=AsyncMock(
            return_value=TokenRequestPageState(items=(), next_cursor=None)
        ),
        claim_notification_alerts=AsyncMock(return_value=SimpleNamespace(audiences=())),
    )
    credential_message = SimpleNamespace(
        text="private-admin-secret",
        delete=AsyncMock(),
        answer=AsyncMock(),
    )

    await handle_admin_authentication_credential(
        credential_message,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        state=state,  # type: ignore[arg-type]
    )

    credential_message.delete.assert_awaited_once()
    backend.authenticate_admin.assert_awaited_once()
    assert backend.authenticate_admin.await_args.kwargs["credential"] == "private-admin-secret"
    assert "private-admin-secret" not in credential_message.answer.await_args.args[0]
    assert "Admin" in credential_message.answer.await_args.args[0]


async def test_admin_authentication_does_not_prompt_when_server_is_unconfigured() -> None:
    state = SimpleNamespace(clear=AsyncMock(), set_state=AsyncMock())
    message = SimpleNamespace(answer=AsyncMock())
    backend = SimpleNamespace(admin_authentication_available=AsyncMock(return_value=False))

    await handle_admin_authentication_start(
        message,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=navigation(),
        state=state,  # type: ignore[arg-type]
    )

    state.set_state.assert_not_awaited()
    assert message.answer.await_args.args[0] == (
        "Administrator authentication is not configured on the server."
    )


async def test_admin_authentication_returns_generic_failure_copy() -> None:
    failure = GatewayCallError(
        GatewayResponse(
            action=ActionCode.ADMIN_AUTHENTICATE,
            correlation_id=UUID(int=99),
            ok=False,
            error={
                "code": "forbidden",
                "message_key": "error.forbidden",
            },
        )
    )
    backend = SimpleNamespace(authenticate_admin=AsyncMock(side_effect=failure))
    message = SimpleNamespace(
        text="wrong-secret",
        delete=AsyncMock(),
        answer=AsyncMock(),
    )

    await handle_admin_authentication_credential(
        message,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        state=SimpleNamespace(clear=AsyncMock()),  # type: ignore[arg-type]
    )

    assert message.answer.await_args.args[0] == "Administrator authentication failed."
    assert "wrong-secret" not in message.answer.await_args.args[0]


def test_admin_token_queue_uses_short_lived_actor_bound_opaque_callbacks() -> None:
    now = [datetime(2026, 9, 3, 10, tzinfo=UTC)]
    references = CallbackReferenceStore(clock=lambda: now[0])
    administrator_id = UUID(int=7)
    request = token_request()
    page = TokenRequestPageState(items=(request,), next_cursor=None)

    model = pending_token_requests_message(
        page,
        references,
        administrator_id=administrator_id,
        localization=LocalizationService(),
        locale="en",
    )

    assert "Manager &lt;One&gt;" in model.text
    assert "Autumn Open" in model.text
    assert "Manager One" in model.text
    assert "@manager_one" in model.text
    assert isinstance(model.keyboard, InlineKeyboardModel)
    assert model.keyboard.rows[0][0].text == "Rule"
    callback_data = model.keyboard.rows[0][0].callback_data
    assert callback_data is not None
    assert str(request.request_id) not in callback_data
    reference = callback_data.rpartition(":")[2]
    target = references.resolve(
        reference,
        scope=TOKEN_DECISION_SCOPE,
        actor_id=administrator_id,
    )
    assert target.resource_id == request.request_id
    assert target.action == "approve"
    with pytest.raises(LookupError):
        references.resolve(
            reference,
            scope=TOKEN_DECISION_SCOPE,
            actor_id=UUID(int=8),
        )
    now[0] += timedelta(minutes=6)
    with pytest.raises(LookupError):
        references.resolve(
            reference,
            scope=TOKEN_DECISION_SCOPE,
            actor_id=administrator_id,
        )


def test_admin_token_decision_requires_confirmation_and_has_audit_receipt() -> None:
    localization = LocalizationService()
    request = token_request().model_copy(
        update={"status": "approved", "decided_at": "2026-09-03T10:05:00+00:00"}
    )
    confirmation = token_decision_confirmation(
        request.request_id,
        "approve",
        "opaque-ref",
        localization,
        "en",
    )
    receipt = token_decision_receipt(
        request,
        action_id=UUID(int=30),
        decided_at=request.decided_at or "",
        localization=localization,
        locale="en",
    )

    assert isinstance(confirmation.keyboard, InlineKeyboardModel)
    assert confirmation.keyboard.rows[0][0].callback_data == ("admin:token:final:yes:opaque-ref")
    assert "approved" in receipt.text
    assert str(UUID(int=30)) in receipt.text
    assert "2026-09-03 10:05" in receipt.text


def test_settings_presenter_escapes_values_and_parses_localized_choices() -> None:
    snapshot = settings()

    model = settings_message(snapshot, LocalizationService(), "en")
    telegram_public = next(item for item in snapshot.settings if item.key == "telegram_public")

    assert "&lt;Private Name&gt;" in model.text
    assert "<Private Name>" not in model.text
    assert "2026-09-03 10:15" in model.text
    assert _setting_value(telegram_public, " дА ") is True
    assert _setting_value(telegram_public, "NO") is False


async def test_back_from_setting_selection_returns_to_player_menu_without_mutation() -> None:
    backend = SimpleNamespace(settings=AsyncMock(), update_setting=AsyncMock())
    fsm = SimpleNamespace(clear=AsyncMock())
    message = SimpleNamespace(text="Back", answer=AsyncMock())
    state = navigation(
        available_modes=["player", "manager"],
        allowed_actions=["player.menu", "player.settings", "mode.switch"],
    )

    await handle_setting_selection(
        message,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        navigation=state,
        state=fsm,  # type: ignore[arg-type]
    )

    fsm.clear.assert_awaited_once()
    backend.settings.assert_not_awaited()
    backend.update_setting.assert_not_awaited()
    assert message.answer.await_args.args[0].startswith("<b>Other</b>")


async def test_back_from_setting_value_returns_to_setting_list_without_mutation() -> None:
    snapshot = settings()
    backend = SimpleNamespace(
        settings=AsyncMock(return_value=snapshot),
        update_setting=AsyncMock(),
    )
    fsm = SimpleNamespace(set_state=AsyncMock())
    message = SimpleNamespace(text="Назад", answer=AsyncMock())

    await handle_setting_value(
        message,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="ru",
        navigation=navigation(),
        state=fsm,  # type: ignore[arg-type]
    )

    backend.settings.assert_awaited_once()
    backend.update_setting.assert_not_awaited()
    assert message.answer.await_args.args[0] == "Выберите настройку:"


def test_navigation_mutations_have_stale_write_and_idempotency_guards() -> None:
    assert ACTION_POLICIES[ActionCode.NAVIGATION_MODE_SET].idempotency_required
    assert ACTION_POLICIES[ActionCode.NAVIGATION_MODE_SET].stale_write_field == "expected_version"
    assert ACTION_POLICIES[ActionCode.NAVIGATION_TOURNAMENT_SET].idempotency_required
    assert PlayerTelegramNavigationRecord.__tablename__ == "player_telegram_navigation"

    with pytest.raises(ValueError, match="changed"):
        TelegramNavigationService._require_version(SimpleNamespace(version=3), 2)


def test_navigation_contract_is_typed_and_versioned() -> None:
    request = GatewayRequest.model_validate(
        {
            "metadata": {
                "channel": "telegram_bot",
                "client_name": "test-bot",
                "client_version": "1.0.0",
                "idempotency_key": "telegram-update:1",
            },
            "operation": {
                "action": ActionCode.NAVIGATION_MODE_SET,
                "mode": "manager",
                "expected_version": 4,
            },
        }
    )

    assert request.operation.action == ActionCode.NAVIGATION_MODE_SET
    assert request.operation.expected_version == 4  # type: ignore[union-attr]


def test_router_builds_without_telegram_or_postgresql() -> None:
    dependencies = BotDependencies(
        backend=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        launch_links=None,
        clock=lambda: datetime.now(UTC),
        telemetry=NullTelemetry(),
    )

    dispatcher = create_dispatcher(
        dependencies,
        SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert {"message", "callback_query"}.issubset(set(dispatcher.resolve_used_update_types()))


async def test_registration_start_handles_missing_telegram_username() -> None:
    backend = SimpleNamespace(
        start_registration=AsyncMock(return_value=registration(step="real_name"))
    )
    message = SimpleNamespace(
        from_user=SimpleNamespace(username=None),
        answer=AsyncMock(),
    )
    claim = SimpleNamespace()

    await resume_registration(
        message,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        claim=claim,  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="ru",
    )

    backend.start_registration.assert_awaited_once_with(claim, telegram_username=None)
    message.answer.assert_awaited_once()


@pytest.mark.parametrize("launch_links", [None, "https://mini.example.test/app"])
async def test_completed_registration_delivers_license_notice_after_help(
    launch_links: str | None,
) -> None:
    backend = SimpleNamespace(
        start_registration=AsyncMock(return_value=registration(step=None)),
        complete_registration=AsyncMock(),
        navigation=AsyncMock(return_value=navigation()),
        claim_notification_alerts=AsyncMock(return_value=SimpleNamespace(audiences=[])),
    )
    message = SimpleNamespace(
        from_user=SimpleNamespace(username=None),
        answer=AsyncMock(),
    )

    await resume_registration(
        message,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="ru",
        launch_links=launch_links,
    )

    texts = [call.args[0] for call in message.answer.await_args_list]
    assert texts[0] == "Регистрация завершена."
    assert "Ваша первая игра" in texts[2]
    assert len(texts) == 4
    license_text = texts[3]
    assert "без явного разрешения авторов пакета" in license_text
    if launch_links is None:
        assert "<a href" not in license_text
        assert "<b>«Только для личного использования — все права сохранены»</b>" in license_text
    else:
        assert (
            '<a href="https://mini.example.test/app/license.html">'
            "«Только для личного использования — все права сохранены»</a>" in license_text
        )


@pytest.mark.parametrize("launch_links", [None, "https://mini.example.test/app"])
async def test_final_registration_step_delivers_license_notice_after_help(
    launch_links: str | None,
) -> None:
    backend = SimpleNamespace(
        start_registration=AsyncMock(return_value=registration(step="telegram_public", version=2)),
        save_registration_step=AsyncMock(return_value=registration(step=None, version=3)),
        complete_registration=AsyncMock(),
        navigation=AsyncMock(return_value=navigation()),
        claim_notification_alerts=AsyncMock(return_value=SimpleNamespace(audiences=[])),
    )
    message = SimpleNamespace(
        from_user=SimpleNamespace(username=None),
        text="да",
        answer=AsyncMock(),
    )

    await handle_registration_input(
        message,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="ru",
        state=None,
        launch_links=launch_links,
    )

    texts = [call.args[0] for call in message.answer.await_args_list]
    assert len(texts) == 3
    assert "Регистрация завершена." in texts[0]
    assert "Ваша первая игра" in texts[1]
    license_text = texts[2]
    assert "без явного разрешения авторов пакета" in license_text
    if launch_links is None:
        assert "<a href" not in license_text
        assert "<b>«Только для личного использования — все права сохранены»</b>" in license_text
    else:
        assert "https://mini.example.test/app/license.html" in license_text


@pytest.mark.parametrize("launch_links", [None, "https://mini.example.test/app"])
async def test_license_command_uses_configured_terms_link(launch_links: str | None) -> None:
    message = SimpleNamespace(answer=AsyncMock())

    await handle_license(
        message,  # type: ignore[arg-type]
        localization=LocalizationService(),
        locale="en",
        launch_links=launch_links,
    )

    text = message.answer.await_args.args[0]
    assert message.answer.await_count == 1
    if launch_links is None:
        assert "<a href" not in text
        assert "<b>Personal Use Only — All Rights Reserved</b>" in text
    else:
        assert (
            '<a href="https://mini.example.test/app/license.html">'
            "Personal Use Only — All Rights Reserved</a>" in text
        )
    assert "Creative Commons or OSI license" in text
    assert "All rights to the packets remain with their authors" in text
    assert "cannot share or redistribute packets" in text


@pytest.mark.parametrize("locale", ["en", "ru"])
@pytest.mark.parametrize("launch_links", [None, "https://mini.example.test/app"])
def test_license_message_preserves_notice_with_optional_configured_link(
    locale: str,
    launch_links: str | None,
) -> None:
    localization = LocalizationService()
    model = license_message(localization, locale, launch_links)
    unlinked = license_message(localization, locale, None)

    if launch_links is None:
        assert "<a href" not in model.text
        assert "https://" not in model.text
    else:
        assert '<a href="https://mini.example.test/app/license.html">' in model.text
        assert (
            model.text.replace(
                '<a href="https://mini.example.test/app/license.html">', "<b>"
            ).replace("</a>", "</b>")
            == unlinked.text
        )


def telegram_update(kind: str) -> Update:
    user = User(id=42, is_bot=False, first_name="Player")
    message = Message(
        message_id=1,
        date=datetime(2026, 9, 2, tzinfo=UTC),
        chat=Chat(id=42, type="private"),
        from_user=user,
        text="value",
    )
    if kind == "message":
        return Update(update_id=10, message=message)
    return Update(
        update_id=10,
        callback_query=CallbackQuery(
            id="callback", from_user=user, chat_instance="chat", message=message
        ),
    )


@pytest.mark.parametrize("kind", ("message", "callback"))
async def test_duplicate_messages_and_callbacks_are_stopped_before_handlers(kind: str) -> None:
    auth_service = SimpleNamespace(
        claim=AsyncMock(side_effect=DuplicateTelegramUpdate("duplicate")),
        complete=AsyncMock(),
    )
    middleware = TelegramDeduplicationMiddleware(auth_service)  # type: ignore[arg-type]
    handler = AsyncMock()

    with pytest.raises(CancelHandler):
        await middleware(
            handler,
            telegram_update(kind),
            {"bot": Bot("123456:test-token")},
        )

    handler.assert_not_awaited()
    auth_service.complete.assert_not_awaited()


async def test_lobby_back_changes_context_without_leaving_membership() -> None:
    from sitg_bot.bot.handlers.lobby import handle_lobby_action

    current = navigation(
        context="lobby",
        active_lobby={
            "id": str(UUID(int=9)),
            "tournament_id": str(UUID(int=8)),
            "version": 1,
            "status": "assembling",
        },
        allowed_actions=["back"],
    )
    updated = current.model_copy(update={"context": "tournament"})
    backend = SimpleNamespace(
        lobby_context=AsyncMock(return_value=updated), lobby_action=AsyncMock()
    )
    message = SimpleNamespace(answer=AsyncMock())
    claim = SimpleNamespace()
    await handle_lobby_action(
        message,
        "back",
        backend,
        claim,
        LocalizationService(),
        "en",
        current,
        SimpleNamespace(clear=AsyncMock()),
        None,
    )
    backend.lobby_context.assert_awaited_once_with(
        claim, context="tournament", expected_version=current.navigation_version
    )
    backend.lobby_action.assert_not_awaited()


@pytest.mark.parametrize(("count", "limit", "expected"), [
    (None, 1, [4]),
    (5, 1, [6]),
    (8, 1, []),
    (8, None, [6, 4]),
])
def test_automatic_flat_packet_selection_respects_question_count_and_policy(
    count, limit, expected,
):
    from sitg_bot.bot.handlers.lobby import automatic_packet_selection

    chosen = automatic_packet_selection({
        "settings": {"correct_target": 7, "question_count": count},
        "maximum_packets": limit,
        "packet_suggestions": [
            {"playable_for_all": True, "fresh_play_unit_count": 4},
            {"playable_for_all": True, "fresh_play_unit_count": 6},
            {"playable_for_all": False, "fresh_play_unit_count": 10},
        ],
    })
    assert [packet["fresh_play_unit_count"] for packet in chosen] == expected


@pytest.mark.parametrize("action", ("start", "search"))
@pytest.mark.parametrize("locale", ("en", "ru"))
async def test_lobby_action_without_packets_offers_automatic_selection(action, locale) -> None:
    from sitg_bot.bot.handlers.lobby import handle_lobby_action

    current = navigation(
        context="lobby",
        active_lobby={
            "id": str(UUID(int=9)),
            "tournament_id": str(UUID(int=8)),
            "version": 1,
            "status": "assembling",
        },
        allowed_actions=[f"lobby.{action}"],
    )
    lobby = {
        "version": 3,
        "settings": {"theme_count": 1},
        "selected_packets": [],
        "packet_suggestions": [
            {
                "packet_id": str(UUID(int=31)),
                "name": "Large packet",
                "fresh_play_unit_count": 5,
                "playable_for_all": True,
            },
            {
                "packet_id": str(UUID(int=32)),
                "name": "Small packet",
                "fresh_play_unit_count": 1,
                "playable_for_all": True,
            },
        ],
    }
    backend = SimpleNamespace(
        lobby_info=AsyncMock(return_value=lobby), lobby_action=AsyncMock()
    )
    message = SimpleNamespace(answer=AsyncMock())
    claim = SimpleNamespace()
    await handle_lobby_action(
        message,  # type: ignore[arg-type]
        f"lobby.{action}",
        backend,  # type: ignore[arg-type]
        claim,  # type: ignore[arg-type]
        LocalizationService(),
        locale,
        current,
        SimpleNamespace(clear=AsyncMock()),  # type: ignore[arg-type]
        None,
    )

    backend.lobby_action.assert_not_awaited()
    text = message.answer.await_args.args[0]
    markup = message.answer.await_args.kwargs["reply_markup"]
    assert "Small packet" in text and "Large packet" not in text
    if locale == "en":
        assert ("automatically assigned" if action == "start" else "start searching") in text
    else:
        assert ("автоматически назначен" if action == "start" else "начать поиск") in text
    buttons = markup.inline_keyboard[0]
    assert buttons[0].callback_data == f"lobby{action}:yes:{UUID(int=9).hex}"
    assert buttons[1].callback_data == f"lobby{action}:no:{UUID(int=9).hex}"
    assert [call.kwargs.get("include_packet_suggestions", False)
            for call in backend.lobby_info.await_args_list] == [False, True]


@pytest.mark.parametrize("action", ["ready", "unready", "search_cancel", "cancel"])
async def test_lobby_mutation_uses_navigation_version_without_fetching_packet_catalogue(action):
    from sitg_bot.bot.handlers.lobby import handle_lobby_action

    current = navigation(
        context="lobby",
        active_lobby={
            "id": str(UUID(int=9)), "tournament_id": str(UUID(int=8)),
            "version": 3, "status": "assembling",
        },
        allowed_actions=[f"lobby.{action}"],
    )
    backend = SimpleNamespace(
        lobby_info=AsyncMock(side_effect=AssertionError("Mutation must not fetch the catalogue")),
        lobby_action=AsyncMock(), navigation=AsyncMock(return_value=current),
    )
    message = SimpleNamespace(answer=AsyncMock())
    claim = SimpleNamespace()
    await handle_lobby_action(
        message, f"lobby.{action}", backend, claim, LocalizationService(), "en", current,
        SimpleNamespace(clear=AsyncMock()), None,
    )
    backend.lobby_info.assert_not_awaited()
    backend.lobby_action.assert_awaited_once_with(
        claim, lobby_id=UUID(int=9), action=action, expected_version=3,
    )
    backend.navigation.assert_awaited_once_with(claim)


@pytest.mark.parametrize(
    "action,is_owner", [("start", True), ("search", True), ("leave", True), ("leave", False)]
)
async def test_start_selected_packet_and_leave_do_not_request_catalogue(action, is_owner):
    from sitg_bot.bot.handlers.lobby import handle_lobby_action

    current = navigation(
        context="lobby",
        active_lobby={
            "id": str(UUID(int=9)), "tournament_id": str(UUID(int=8)),
            "version": 3, "status": "assembling",
        },
        allowed_actions=[f"lobby.{action}"],
    )
    backend = SimpleNamespace(
        lobby_info=AsyncMock(return_value={
            "version": 3, "selected_packets": [{"name": "Selected"}],
            "packet_suggestions": [], "available_actions": ["cancel" if is_owner else "leave"],
        }),
        lobby_action=AsyncMock(), navigation=AsyncMock(return_value=current),
    )
    claim = SimpleNamespace()
    message = SimpleNamespace(answer=AsyncMock())
    await handle_lobby_action(
        message, f"lobby.{action}", backend, claim, LocalizationService(), "en", current,
        SimpleNamespace(clear=AsyncMock()), None,
    )
    backend.lobby_info.assert_awaited_once_with(claim, lobby_id=UUID(int=9))
    if action == "leave" and is_owner:
        backend.lobby_action.assert_not_awaited()
        assert message.answer.await_args.kwargs["reply_markup"].inline_keyboard
    else:
        backend.lobby_action.assert_awaited_once_with(
            claim, lobby_id=UUID(int=9), action=action, expected_version=3,
        )


async def test_lobby_search_with_selected_packets_starts_without_confirmation() -> None:
    from sitg_bot.bot.handlers.lobby import handle_lobby_action

    current = navigation(
        context="lobby",
        active_lobby={
            "id": str(UUID(int=9)),
            "tournament_id": str(UUID(int=8)),
            "version": 1,
            "status": "assembling",
        },
        allowed_actions=["lobby.search"],
    )
    backend = SimpleNamespace(
        lobby_info=AsyncMock(return_value={
            "version": 3, "selected_packets": [{"packet_id": str(UUID(int=31))}],
        }),
        select_lobby_packets=AsyncMock(),
        lobby_action=AsyncMock(),
        navigation=AsyncMock(return_value=current),
    )
    claim = SimpleNamespace()

    await handle_lobby_action(
        SimpleNamespace(answer=AsyncMock()),
        "lobby.search",
        backend,
        claim,
        LocalizationService(),
        "en",
        current,
        SimpleNamespace(clear=AsyncMock()),
        None,
    )

    backend.lobby_action.assert_awaited_once_with(
        claim, lobby_id=UUID(int=9), action="search", expected_version=3
    )
    backend.select_lobby_packets.assert_not_awaited()


async def test_lobby_start_leaves_game_messages_to_ordered_delivery() -> None:
    from sitg_bot.bot.handlers.lobby import handle_lobby_action

    current = navigation(
        context="lobby",
        active_lobby={
            "id": str(UUID(int=9)), "tournament_id": str(UUID(int=8)),
            "version": 3, "status": "assembling",
        },
        allowed_actions=["lobby.start"],
    )
    updated = navigation(context="game", active_game={
        "id": str(UUID(int=4)), "tournament_id": str(UUID(int=8)), "status": "lobby",
        "phase": "waiting_for_players", "version": 1, "joined": False,
        "active": False, "can_reconnect": False,
    })
    backend = SimpleNamespace(
        lobby_info=AsyncMock(return_value={
            "version": 3, "selected_packets": [{"name": "Selected"}],
        }),
        lobby_action=AsyncMock(), navigation=AsyncMock(return_value=updated),
        game_view=AsyncMock(return_value={"id": str(UUID(int=4)), "status": "lobby"}),
        game_delivery=SimpleNamespace(track=AsyncMock(), sync=AsyncMock()),
        game_callback_references=SimpleNamespace(),
    )
    message = SimpleNamespace(
        answer=AsyncMock(), chat=SimpleNamespace(id=42), message_id=1, text="Start",
    )
    claim = SimpleNamespace()
    await handle_lobby_action(
        message, "lobby.start", backend, claim, LocalizationService(), "en", current,
        SimpleNamespace(clear=AsyncMock()), None,
    )

    backend.lobby_action.assert_awaited_once_with(
        claim, lobby_id=UUID(int=9), action="start", expected_version=3,
    )
    backend.game_delivery.sync.assert_not_awaited()
    message.answer.assert_not_awaited()


async def test_lobby_info_lists_participants_ratings_packets_and_settings_link() -> None:
    from sitg_bot.bot.handlers.lobby import handle_lobby_action
    from sitg_bot.bot.lobby_delivery import LobbyDelivery

    current = navigation(
        context="lobby",
        active_lobby={
            "id": str(UUID(int=9)),
            "tournament_id": str(UUID(int=8)),
            "version": 1,
            "status": "assembling",
        },
        allowed_actions=["lobby.info", "back"],
    )
    lobby = {
        "version": 3,
        "tournament_name": "Player <Cup>",
        "creator_telegram_user_id": 42,
        "creator_name": "Alice",
        "members": [
            {
                "display_name": "Alice <b>",
                "role": "player",
                "ready": True,
                "telegram_user_id": 42,
                "global_rating": 1016.5,
                "tournament_rating": 990,
            },
            {
                "display_name": "Bob",
                "role": "player",
                "ready": False,
                "telegram_user_id": 43,
                "global_rating": None,
                "tournament_rating": 1000,
            },
            {
                "display_name": "Carol",
                "role": "observer",
                "ready": False,
                "telegram_user_id": 44,
                "global_rating": 1024,
                "tournament_rating": None,
            },
        ],
        "selected_packets": [{"name": "Round <1>"}],
    }
    backend = SimpleNamespace(
        lobby_info=AsyncMock(return_value=lobby),
        lobby_link=AsyncMock(
            return_value=SimpleNamespace(
                value="opaque-lobby",
                expires_at="2099-01-01",
                telegram_payload="lr_opaque-lobby",
            )
        ),
    )
    message = SimpleNamespace(
        answer=AsyncMock(),
        bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="test_bot"))),
    )
    claim = SimpleNamespace()
    message.chat = SimpleNamespace(id=42)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)))
    protocol = SimpleNamespace(request=AsyncMock(return_value={
        "active": True, "version": 1, "messages": {}, "lobby": lobby,
        "launch_reference": "opaque-lobby", "expires_at": "2099-01-01",
    }))
    backend.lobby_delivery = LobbyDelivery(
        bot, LocalizationService(), protocol, "https://mini.example.test/app", "test_bot",
    )
    await handle_lobby_action(
        message,  # type: ignore[arg-type]
        "lobby.info",
        backend,  # type: ignore[arg-type]
        claim,  # type: ignore[arg-type]
        LocalizationService(),
        "en",
        current,
        SimpleNamespace(clear=AsyncMock()),  # type: ignore[arg-type]
        "https://mini.example.test/app",
    )

    assert bot.send_message.await_count == 3
    backend.lobby_info.assert_not_awaited()
    text = bot.send_message.await_args_list[1].args[1]
    assert "Player &lt;Cup&gt;" in text
    assert "Players:" in text and "Observers:" in text
    assert "✅ Alice &lt;b&gt; (owner)" in text
    assert "global 1016.5, tournament 990" in text
    assert "ready" in text
    assert "⏳ Bob" in text and "global —" in text and "not ready" in text
    assert "👁 Carol" in text and "tournament —" in text
    assert "Selected packets:" in text and "• Round &lt;1&gt;" in text
    prompt = bot.send_message.await_args_list[2].args[1]
    assert "only the owner can change" in prompt
    markup = bot.send_message.await_args_list[2].kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].text == "Lobby settings"
    assert markup.inline_keyboard[0][0].web_app.url == (
        "https://mini.example.test/app/lobbies/opaque-lobby"
        "?tgWebAppStartParam=lr_opaque-lobby&section=settings"
    )


@pytest.mark.parametrize("action", ("start", "search"))
async def test_lobby_action_without_a_valid_packet_reports_an_error(action) -> None:
    from sitg_bot.bot.handlers.lobby import handle_lobby_action

    current = navigation(
        context="lobby",
        active_lobby={
            "id": str(UUID(int=9)),
            "tournament_id": str(UUID(int=8)),
            "version": 1,
            "status": "assembling",
        },
        allowed_actions=[f"lobby.{action}"],
    )
    lobby = {
        "version": 3,
        "settings": {"theme_count": 3},
        "selected_packets": [],
        "packet_suggestions": [
            {
                "packet_id": str(UUID(int=31)),
                "name": "Exhausted packet",
                "fresh_play_unit_count": 0,
                "playable_for_all": True,
            },
            {
                "packet_id": str(UUID(int=32)),
                "name": "Restricted packet",
                "fresh_play_unit_count": 4,
                "playable_for_all": False,
            },
        ],
    }
    backend = SimpleNamespace(
        lobby_info=AsyncMock(return_value=lobby), lobby_action=AsyncMock()
    )
    message = SimpleNamespace(answer=AsyncMock())
    await handle_lobby_action(
        message,  # type: ignore[arg-type]
        f"lobby.{action}",
        backend,  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        LocalizationService(),
        "en",
        current,
        SimpleNamespace(clear=AsyncMock()),  # type: ignore[arg-type]
        None,
    )

    backend.lobby_action.assert_not_awaited()
    assert "does not contain a valid packet" in message.answer.await_args.args[0]


@pytest.mark.parametrize("decision,warning", [("yes", False), ("yes", True), ("no", False)])
@pytest.mark.parametrize("authorized", [True, False])
async def test_last_settings_confirmation(decision, warning, authorized):
    from sitg_bot.bot.handlers.lobby import handle_last_settings_callback, last_settings_prompt

    current = navigation(context="lobby", active_lobby={
        "id": str(UUID(int=9)), "tournament_id": str(UUID(int=8)),
        "version": 3, "status": "assembling",
    })
    backend = SimpleNamespace(lobby_action=AsyncMock(return_value={
        "insufficient_fresh_content": warning,
    }))
    message = AsyncMock(spec=Message)
    message.edit_text = AsyncMock()
    message.delete = AsyncMock()
    callback = SimpleNamespace(
        data=f"lobbyload:{decision}:{UUID(int=9).hex}:42",
        from_user=SimpleNamespace(id=42 if authorized else 43),
        answer=AsyncMock(), message=message,
    )
    await handle_last_settings_callback(
        callback, backend, SimpleNamespace(), LocalizationService(), "en", current,
    )
    if not authorized:
        backend.lobby_action.assert_not_awaited()
        message.delete.assert_not_awaited()
        message.edit_text.assert_not_awaited()
    elif decision == "no":
        message.delete.assert_awaited_once()
        backend.lobby_action.assert_not_awaited()
    else:
        assert backend.lobby_action.await_args.kwargs["action"] == "restore_settings"
        assert backend.lobby_action.await_args.kwargs["expected_version"] == 3
        text = message.edit_text.await_args.args[0]
        assert ("<b>" in text) == warning
        assert "successfully loaded" in text
    prompt = last_settings_prompt(UUID(int=9), 42, LocalizationService(), "en")
    assert prompt.text == "Do you want to load settings from your last game?"
    assert len(prompt.keyboard.rows[0]) == 2


@pytest.mark.parametrize("already_selected", [False, True])
@pytest.mark.parametrize("action", ("start", "search"))
async def test_lobby_confirmation_selects_packets_before_action(action, already_selected) -> None:
    from sitg_bot.bot.handlers.lobby import handle_start_confirmation_callback

    current = navigation(
        context="lobby",
        active_lobby={
            "id": str(UUID(int=9)),
            "tournament_id": str(UUID(int=8)),
            "version": 1,
            "status": "assembling",
        },
        allowed_actions=[f"lobby.{action}"],
    )
    lobby = {
        "version": 3,
        "settings": {"theme_count": 2},
        "selected_packets": [],
        "packet_suggestions": [
            {
                "packet_id": str(UUID(int=32)),
                "name": "Small packet",
                "fresh_play_unit_count": 1,
                "playable_for_all": True,
            },
            {
                "packet_id": str(UUID(int=31)),
                "name": "Large packet",
                "fresh_play_unit_count": 5,
                "playable_for_all": True,
            },
        ],
    }
    if already_selected:
        lobby["selected_packets"] = [{"packet_id": str(UUID(int=32)), "name": "Selected"}]
        lobby["packet_suggestions"] = []
    backend = SimpleNamespace(
        lobby_info=AsyncMock(return_value=lobby),
        select_lobby_packets=AsyncMock(return_value={"version": 5}),
        lobby_action=AsyncMock(return_value={"started": True}),
        navigation=AsyncMock(
            return_value=(
                navigation(context="game", active_game={
                    "id": str(UUID(int=4)), "tournament_id": str(UUID(int=8)), "status": "lobby",
                    "phase": "waiting_for_players", "version": 1, "joined": False,
                    "active": False, "can_reconnect": False,
                })
                if action == "start" else current
            )
        ),
        game_view=AsyncMock(return_value={"id": str(UUID(int=4)), "status": "lobby"}),
        game_delivery=SimpleNamespace(track=AsyncMock(), sync=AsyncMock()),
        game_callback_references=SimpleNamespace(),
    )
    message = AsyncMock(spec=Message)
    message.chat = SimpleNamespace(id=42)
    message.message_id = 1
    message.text = None
    message.answer = AsyncMock()
    message.edit_reply_markup = AsyncMock()
    callback = SimpleNamespace(
        data=f"lobby{action}:yes:{UUID(int=9).hex}",
        answer=AsyncMock(),
        message=message,
    )
    await handle_start_confirmation_callback(
        callback,  # type: ignore[arg-type]
        backend,  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        LocalizationService(),
        "en",
        current,
    )

    callback.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    if already_selected:
        backend.select_lobby_packets.assert_not_awaited()
        backend.lobby_info.assert_awaited_once_with(SimpleNamespace(), lobby_id=UUID(int=9))
    else:
        backend.select_lobby_packets.assert_awaited_once_with(
            SimpleNamespace(),
            lobby_id=UUID(int=9),
            packet_ids=(str(UUID(int=32)), str(UUID(int=31))),
            expected_version=3,
        )
        assert [call.kwargs.get("include_packet_suggestions", False)
                for call in backend.lobby_info.await_args_list] == [False, True]
    start = backend.lobby_action.await_args.kwargs
    assert start["action"] == action
    assert start["expected_version"] == (3 if already_selected else 5)
    backend.game_delivery.sync.assert_not_awaited()
    if action == "start":
        callback.message.answer.assert_not_awaited()


@pytest.mark.parametrize("action", ("start", "search"))
async def test_lobby_confirmation_decline_keeps_the_lobby_unchanged(action) -> None:
    from sitg_bot.bot.handlers.lobby import handle_start_confirmation_callback

    current = navigation(
        context="lobby",
        active_lobby={
            "id": str(UUID(int=9)),
            "tournament_id": str(UUID(int=8)),
            "version": 1,
            "status": "assembling",
        },
        allowed_actions=[f"lobby.{action}"],
    )
    backend = SimpleNamespace(lobby_info=AsyncMock(), lobby_action=AsyncMock())
    message = AsyncMock(spec=Message)
    message.answer = AsyncMock()
    message.edit_reply_markup = AsyncMock()
    callback = SimpleNamespace(
        data=f"lobby{action}:no:{UUID(int=9).hex}",
        answer=AsyncMock(),
        message=message,
    )
    await handle_start_confirmation_callback(
        callback,  # type: ignore[arg-type]
        backend,  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        LocalizationService(),
        "en",
        current,
    )

    callback.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    backend.lobby_info.assert_not_awaited()
    backend.lobby_action.assert_not_awaited()
    callback.message.answer.assert_not_awaited()


@pytest.mark.parametrize("locale", ["en", "ru"])
@pytest.mark.parametrize("callback", [False, True])
@pytest.mark.parametrize("starting", [False, True])
async def test_lobby_error_in_telegram_displays_the_specific_condition(
    locale, callback, starting,
) -> None:
    from unittest.mock import patch

    from aiogram.types import CallbackQuery, Message, Update

    from sitg_bot.application.contracts import GatewayResponse
    from sitg_bot.application.gateway import ApplicationGateway
    from sitg_bot.bot.middleware.errors import ErrorMappingMiddleware
    from sitg_bot.services.matchmaking import LobbyReadinessError

    action = ActionCode.LOBBY_START if starting else ActionCode.LOBBY_READY_UPDATE
    error = ApplicationGateway._error(
        ValueError("Every lobby member must be ready") if starting else
        LobbyReadinessError("insufficient_fresh_content", {"available": 1, "required": 3}),
        action=action,
    )
    handler = AsyncMock(
        side_effect=GatewayCallError(
            GatewayResponse(
                action=action,
                correlation_id=UUID(int=1),
                ok=False,
                error=error,
            )
        )
    )
    update = Update.model_validate(
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "date": 0,
                "chat": {"id": 42, "type": "private"},
                "text": "Готов",
            },
        }
    )
    if callback:
        update = Update.model_validate({
            "update_id": 1,
            "callback_query": {
                "id": "1", "chat_instance": "1", "data": "lobbystart:yes",
                "from": {"id": 42, "is_bot": False, "first_name": "Player"},
                "message": update.message.model_dump(),
            },
        })
    localization = LocalizationService()
    expected = localization.text(error.message_key, locale, **error.details)
    with (
        patch.object(Message, "answer", new=AsyncMock()) as answer,
        patch.object(CallbackQuery, "answer", new=AsyncMock()) as callback_answer,
    ):
        await ErrorMappingMiddleware(localization)(
            handler, update, {"locale": locale}
        )
        answer.assert_awaited_once_with(expected)
        if callback:
            callback_answer.assert_awaited_once_with(expected, show_alert=True)
        if starting:
            assert ("не все игроки готовы" if locale == "ru" else "not ready") in expected
        else:
            assert ("доступно 1, требуется 3" if locale == "ru" else
                    "1 available, 3 required") in expected


async def test_banned_player_middleware_blocks_interaction_but_allows_library(
    monkeypatch,
) -> None:
    from sitg_bot.bot.middleware import ban as ban_middleware_module
    from sitg_bot.bot.middleware.ban import BannedPlayerMiddleware

    localization = LocalizationService()
    banned = navigation(
        allowed_actions=["start", "menu", "help", "language", "player.library"],
        ban_reason="cheating",
    )
    send = AsyncMock()
    monkeypatch.setattr(ban_middleware_module, "send_message_model", send)

    def update(text: str) -> Update:
        return Update.model_validate(
            {
                "update_id": 1,
                "message": {
                    "message_id": 1,
                    "date": 0,
                    "chat": {"id": 42, "type": "private"},
                    "text": text,
                },
            }
        )

    middleware = BannedPlayerMiddleware()
    handler = AsyncMock()

    with pytest.raises(CancelHandler):
        await middleware(
            handler,
            update("/start"),
            {"navigation": banned, "localization": localization, "locale": "en"},
        )
    assert send.await_count == 1
    assert "You have been banned!" in send.await_args.args[1].text
    assert "cheating" in send.await_args.args[1].text

    await middleware(
        handler,
        update("Library"),
        {"navigation": banned, "localization": localization, "locale": "en"},
    )
    handler.assert_awaited_once()
    assert send.await_count == 1


@pytest.mark.parametrize("text, permitted, sent", [
    ("Hello everyone", True, True), (" ", True, False),
    ("x" * 4001, True, False), ("Hello", False, False),
])
async def test_admin_message_validates_text_and_permissions(text, permitted, sent):
    from sitg_bot.bot.handlers.admin import handle_admin_message_text

    backend = SimpleNamespace(send_admin_message=AsyncMock(return_value={"recipient_count": 3}))
    state = SimpleNamespace(clear=AsyncMock())
    message = SimpleNamespace(answer=AsyncMock(), text=text)
    await handle_admin_message_text(
        message, backend=backend, telegram_update_claim=object(),
        localization=LocalizationService(), locale="en",
        navigation=navigation(
            active_mode="admin", allowed_actions=["admin.message"] if permitted else [],
        ), state=state,
    )
    assert backend.send_admin_message.await_count == int(sent)
    if sent:
        assert backend.send_admin_message.await_args.kwargs == {"text": text}
        state.clear.assert_awaited_once()
        assert "3" in message.answer.await_args.args[0]


async def test_admin_ban_flow_collects_target_reason_and_receipt() -> None:
    from sitg_bot.bot.handlers.admin import handle_admin_ban_reason, handle_admin_ban_target

    localization = LocalizationService()
    state = SimpleNamespace(
        clear=AsyncMock(),
        update_data=AsyncMock(),
        set_state=AsyncMock(),
        get_data=AsyncMock(return_value={"ban_target": "@cheater"}),
    )
    message = SimpleNamespace(answer=AsyncMock(), text="@cheater")

    await handle_admin_ban_target(
        message,  # type: ignore[arg-type]
        localization=localization,
        locale="en",
        navigation=navigation(active_mode="admin"),
        state=state,  # type: ignore[arg-type]
    )
    assert state.update_data.await_args.kwargs == {"ban_target": "@cheater"}
    reason_prompt = message.answer.await_args.args[0]
    assert "reason" in reason_prompt.lower()

    backend = SimpleNamespace(
        ban_player=AsyncMock(
            return_value={
                "player_id": str(UUID(int=2)),
                "display_name": "Cheater",
                "telegram_username": "cheater",
                "reason": "Cheating in games",
                "banned_at": "2026-09-12T10:00:00+00:00",
            }
        )
    )
    reason_message = SimpleNamespace(answer=AsyncMock(), text="Cheating in games")
    await handle_admin_ban_reason(
        reason_message,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=localization,
        locale="en",
        state=state,  # type: ignore[arg-type]
    )
    backend.ban_player.assert_awaited_once()
    assert backend.ban_player.await_args.kwargs["target"] == "@cheater"
    assert backend.ban_player.await_args.kwargs["reason"] == "Cheating in games"
    receipt = reason_message.answer.await_args.args[0]
    assert "Player banned" in receipt
    assert "Cheating in games" in receipt


async def test_admin_unban_reports_missing_players() -> None:
    from sitg_bot.application.contracts import ErrorCode, GatewayError
    from sitg_bot.bot.handlers.admin import handle_admin_unban_target

    localization = LocalizationService()
    error_response = GatewayResponse(
        action=ActionCode.PLAYER_UNBAN,
        correlation_id=UUID(int=7),
        ok=False,
        error=GatewayError(code=ErrorCode.NOT_FOUND, message_key="error.not_found"),
    )
    backend = SimpleNamespace(
        unban_player=AsyncMock(side_effect=GatewayCallError(error_response))
    )
    message = SimpleNamespace(answer=AsyncMock(), text=str(UUID(int=2)))
    state = SimpleNamespace(clear=AsyncMock())

    await handle_admin_unban_target(
        message,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=localization,
        locale="en",
        navigation=navigation(active_mode="admin"),
        state=state,  # type: ignore[arg-type]
    )
    assert "not found" in message.answer.await_args.args[0]


async def test_bug_command_submits_commentary_and_prompts_without_one() -> None:
    from sitg_bot.bot.handlers.player import handle_bug_report

    localization = LocalizationService()
    backend = SimpleNamespace(submit_bug_report=AsyncMock(return_value={"report_id": "1"}))
    state = SimpleNamespace(clear=AsyncMock(), set_state=AsyncMock())

    submitted = SimpleNamespace(
        answer=AsyncMock(), text="/bug The scoreboard shows wrong scores"
    )
    await handle_bug_report(
        submitted,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=localization,
        locale="en",
        navigation=navigation(),
        state=state,  # type: ignore[arg-type]
    )
    backend.submit_bug_report.assert_awaited_once()
    assert (
        backend.submit_bug_report.await_args.kwargs["commentary"]
        == "The scoreboard shows wrong scores"
    )
    assert "Thank you" in submitted.answer.await_args.args[0]

    pending = SimpleNamespace(answer=AsyncMock(), text="/bug")
    await handle_bug_report(
        pending,  # type: ignore[arg-type]
        backend=backend,  # type: ignore[arg-type]
        telegram_update_claim=SimpleNamespace(),  # type: ignore[arg-type]
        localization=localization,
        locale="en",
        navigation=navigation(),
        state=state,  # type: ignore[arg-type]
    )
    state.set_state.assert_awaited_once()
    assert "Describe what exactly happened" in pending.answer.await_args.args[0]


def test_notification_text_renders_bug_reports() -> None:
    text = notification_text(
        "bug_report",
        {
            "reporter_nickname": "Reporter",
            "reporter_telegram_username": "reporter",
            "commentary": "The answer prompt disappeared",
            "created_at": "2026-09-12T10:00:00+00:00",
        },
        LocalizationService(),
        "en",
    )
    assert "Bug report" in text
    assert "Reporter" in text
    assert "The answer prompt disappeared" in text
    assert "2026-09-12" in text


async def test_notifications_menu_marks_every_displayed_notification_read() -> None:
    from sitg_bot.bot.handlers.navigation import handle_notifications
    from sitg_bot.bot.state.models import NotificationPageState, NotificationState

    created_at = "2026-01-01T00:00:00+00:00"
    unseen_page = NotificationPageState(
        items=tuple(
            NotificationState(
                notification_id=UUID(int=index),
                kind="tournament.start_due",
                payload={"name": f"Cup {index} " + "N" * 3000},
                created_at=created_at,
                read_at=None,
            )
            for index in (1, 2, 3)
        ),
        next_cursor=None,
    )
    seen_page = NotificationPageState(
        items=(
            NotificationState(
                notification_id=UUID(int=10),
                kind="tournament.start_due",
                payload={"name": "Old cup"},
                created_at=created_at,
                read_at=created_at,
            ),
        ),
        next_cursor=None,
    )
    backend = SimpleNamespace(
        notifications=AsyncMock(side_effect=[unseen_page, seen_page]),
        mark_notification_read=AsyncMock(
            return_value=NotificationState(
                notification_id=UUID(int=0),
                kind="tournament.start_due",
                payload={"name": ""},
                created_at=created_at,
                read_at=created_at,
            )
        ),
    )
    message = SimpleNamespace(answer=AsyncMock(return_value=SimpleNamespace()))

    await handle_notifications(
        message,  # type: ignore[arg-type]
        backend,  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        LocalizationService(),
        "en",
        SimpleNamespace(active_mode="player"),  # type: ignore[arg-type]
    )

    # Long unseen notifications are split across several messages
    # (one per overflow chunk, the seen section joins the last one)...
    assert message.answer.await_count == 3
    assert "Old cup" in message.answer.await_args.args[0]
    # ...and every displayed unseen notification is marked read, including
    # those in overflow chunks, so no idempotency conflict aborts the loop.
    marked = [call.args[1] for call in backend.mark_notification_read.await_args_list]
    assert marked == [UUID(int=index) for index in (1, 2, 3)]
