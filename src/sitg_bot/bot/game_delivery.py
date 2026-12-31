"""Ordered gameplay messages with durable message identities and cleanup."""

import asyncio
import hashlib
import html
import time
from collections import defaultdict

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import ForceReply, ReplyKeyboardRemove

from sitg_bot.application.protocol import RetryableDeliveryError, TerminalDeliveryError
from sitg_bot.bot.presenters.game import (
    FLAT_RULESET,
    appeal_ballot,
    counts_message,
    flat_question_header,
    flat_questions_message,
    flat_rules_message,
    flat_scoreboard_text,
    game_keyboard,
    join_message,
    plain_chunks,
    rating_message,
    score_text,
    start_message,
)
from sitg_bot.bot.presenters.models import InlineKeyboardModel, MessageModel
from sitg_bot.bot.presenters.players import player_name
from sitg_bot.bot.presenters.render import DISABLED_LINK_PREVIEW, telegram_keyboard

# Match the persisted game progression, while measuring gaps from Telegram delivery.
FLOW_DELAYS = {
    "ready_countdown": {"game_started": "ready_delay"},
    "themes_announced": {"theme_started": "game_start_to_first_theme_delay"},
    "theme_started": {
        "theme_commentary_announced": "theme_author_to_commentary_delay",
        "question_cost_announced": "theme_to_first_question_delay",
    },
    "theme_commentary_announced": {
        "question_cost_announced": "theme_commentary_to_question_delay",
    },
    "question_cost_announced": {
        kind: "question_cost_announcement_delay"
        for kind in (
            "question_token_revealed", "answer_judged", "question_completed",
        )
    },
    "question_token_revealed": {"question_token_revealed": "question_token_delay"},
    "question_completed": {
        "question_cost_announced": "between_questions_delay",
        "theme_completed": "last_question_to_theme_complete_delay",
    },
    "theme_completed": {"scoreboard": "theme_complete_to_scoreboard_delay"},
    "scoreboard": {
        "theme_started": "between_themes_delay",
        "game_completed": "message_delay",
        "game_finalized": "message_delay",
    },
}

# Flat 7o3x uses numbered headers and the same delivery-relative token cadence as SI.
FLAT_FLOW_DELAYS = {
    "ready_countdown": {"game_started": "ready_delay"},
    "game_started": {"question_started": "message_delay"},
    "question_started": {"question_token_revealed": "message_delay"},
    "question_token_revealed": FLOW_DELAYS["question_token_revealed"],
    "bananza_activated": {
        kind: "message_delay" for kind in (
            "question_started", "question_token_revealed", "player_buzzed", "answer_judged",
            "question_completed", "scoreboard", "game_completed", "game_finalized",
        )
    },
    "question_completed": {
        "question_started": "between_questions_delay",
        "bananza_activated": "between_questions_delay",
        "game_completed": "between_questions_delay",
    },
}


class GameDelivery:
    def __init__(self, bot, localization, protocol, references, bot_username=None):
        self.bot = bot
        self.localization = localization
        self.protocol = protocol
        self.references = references
        self.bot_username = bot_username
        self.locks = defaultdict(asyncio.Lock)

    async def record(self, chat_id, game_id, **values):
        return await self.protocol.request(
            "telegram.game.record", telegram_user_id=chat_id, game_id=str(game_id), **values
        )

    async def track(self, chat_id, game_id, message_id):
        await self.record(chat_id, game_id, key=f"input:{message_id}", value={"ids": [message_id]})

    async def send(self, chat_id, game_id, key, model, **metadata):
        async with self.locks[chat_id]:
            state = await self.protocol.request(
                "telegram.game.presentation", telegram_user_id=chat_id, game_id=str(game_id)
            )
            if state["dismissed"]:
                return None
            return await self._send(
                chat_id, str(game_id), state["messages"], key, model, **metadata
            )

    async def _send(self, chat, game, messages, key, model, *, edit=False, markup=None, **metadata):
        entry = dict(messages.get(key, {}))
        ids = list(entry.get("ids", []))
        inline = (
            telegram_keyboard(model.keyboard)
            if isinstance(model.keyboard, InlineKeyboardModel)
            else None
        )
        digest = hashlib.sha256((model.text + repr(model.keyboard)).encode()).hexdigest()
        if ids and (not edit or entry.get("digest") == digest):
            return ids[0]
        if edit and ids:
            try:
                await self.bot.edit_message_text(
                    model.text,
                    chat_id=chat,
                    message_id=ids[0],
                    reply_markup=inline,
                    link_preview_options=DISABLED_LINK_PREVIEW,
                )
            except TelegramBadRequest as error:
                if "message is not modified" not in str(error).lower():
                    if not any(
                        s in str(error).lower()
                        for s in ("message to edit not found", "message can't be edited")
                    ):
                        raise
                    ids = []
        if not ids:
            sent = await self.bot.send_message(
                chat,
                model.text,
                reply_markup=markup if markup is not None else telegram_keyboard(model.keyboard),
                link_preview_options=DISABLED_LINK_PREVIEW,
            )
            ids = [sent.message_id]
        value = {**entry, **metadata, "ids": ids, "digest": digest, "delivered_at": time.time()}
        messages[key] = value
        await self.record(chat, game, key=key, value=value)
        return ids[0]

    async def _question(self, chat, game, messages, round_id, text, *, hidden=False):
        chunks = plain_chunks(text) or [self.localization.text("flow.hidden", "ru")]
        prefix = f"question:{round_id}:"
        old_keys = [key for key in messages if key.startswith(prefix)]
        for index, chunk in enumerate(chunks):
            await self._send(
                chat,
                game,
                messages,
                prefix + str(index),
                MessageModel(chunk),
                edit=True,
                kind="question",
                round_id=round_id,
            )
        # A long question may occupy several messages; hide all of them together.
        for key in old_keys:
            if int(key.rsplit(":", 1)[1]) >= len(chunks):
                await self._send(
                    chat,
                    game,
                    messages,
                    key,
                    MessageModel(html.escape(text)),
                    edit=True,
                    kind="question",
                    round_id=round_id,
                )
        screen = {"round_id": round_id, "hidden": hidden}
        if messages.get("screen") != screen:
            await self.record(chat, game, key="screen", value=screen)
            messages["screen"] = screen

    async def __call__(self, payload):
        try:
            await self.sync(
                int(payload["recipient_telegram_user_id"]), str(payload["game_id"]),
                through_sequence=payload.get("sequence"),
            )
        except TelegramRetryAfter as error:
            raise RetryableDeliveryError(
                "Telegram flood wait", retry_after_seconds=int(error.retry_after)
            ) from error
        except TelegramForbiddenError as error:
            await self.protocol.request(
                "telegram.game.disconnect",
                telegram_user_id=int(payload["recipient_telegram_user_id"]),
                game_id=str(payload["game_id"]),
            )
            raise TerminalDeliveryError("Telegram chat is unavailable") from error

    async def sync(self, chat, game, *, through_sequence=None):
        async with self.locks[chat]:
            while True:
                delivery = await self.protocol.request(
                    "telegram.game.delivery", telegram_user_id=chat, game_id=str(game)
                )
                if delivery["skip"]:
                    return
                view, messages = delivery["view"], delivery["messages"]
                if not messages.get("_delivery_timing", {}).get("enabled"):
                    timing = {"enabled": True}
                    await self.record(chat, game, key="_delivery_timing", value=timing)
                    messages["_delivery_timing"] = timing
                view["bot_username"] = self.bot_username
                events = delivery["events"]
                buzz_sequences = {
                    event["parameters"].get("round_id"): event["sequence"]
                    for event in events if event["kind"] == "player_buzzed"
                }
                question = view.get("question") or {}
                answering_round = (
                    str(question["round_id"]) if question.get("accepted_buzzer_id") else None
                )
                screen = messages.get("screen", {})
                screen_round = screen.get("round_id")
                if (
                    screen_round is not None
                    and (screen_round == answering_round or screen_round in buzz_sequences)
                    and not screen.get("hidden")
                ):
                    # The accepted buzz takes effect even if this delivery was claimed
                    # for an earlier event. The prompt and notice still follow the cursor.
                    await self._hide_question(chat, game, messages, view, screen_round)
                for event in events:
                    # A queued notification owns its own cursor range. Do not spend
                    # its retry budget replaying every later timed transition.
                    if through_sequence is not None and event["sequence"] > through_sequence:
                        return
                    round_id = event["parameters"].get("round_id")
                    reading_stopped = round_id is not None and (
                        round_id == answering_round
                        or event["sequence"] < buzz_sequences.get(round_id, 0)
                    )
                    if reading_stopped and event["kind"] == "question_token_revealed":
                        await self.record(chat, game, sequence=event["sequence"])
                        continue
                    timing = messages.get("_flow_delays", {}).get(event["kind"], {})
                    remaining = timing.get("until", 0) - time.time()
                    if event["sequence"] > timing.get("sequence", 0) and remaining > 0:
                        raise RetryableDeliveryError(
                            "Game message delay", retry_after_seconds=remaining
                        )
                    pause = messages.get("_appeal_delay", {})
                    remaining = pause.get("until", 0) - time.time()
                    if event["sequence"] > pause.get("sequence", 0) and remaining > 0:
                        raise RetryableDeliveryError(
                            "Appeal message delay", retry_after_seconds=remaining
                        )
                    await self._event(
                        chat, str(game), messages, view, event, reading_stopped=reading_stopped,
                    )
                    delay_record = self._delay_record(messages, view, event, pause)
                    if delay_record is None:
                        await self.record(chat, game, sequence=event["sequence"])
                    else:
                        # The delay and cursor share a transaction. The message ID
                        # was saved after Telegram accepted the send or edit.
                        key, value = delay_record
                        await self.record(
                            chat, game, sequence=event["sequence"], key=key, value=value,
                        )
                        messages[key] = value
                if len(events) < 100:
                    return

    def _delay_record(self, messages, view, event, pause):
        kind, params = event["kind"], event["parameters"]
        sequence = event["sequence"]
        if kind in {"appeal_resolved", "appeal_escalated"} and pause.get("sequence") != sequence:
            return "_appeal_delay", {
                "sequence": sequence,
                "until": messages[f"event:{sequence}"].get("delivered_at", time.time())
                + view["message_delay"],
            }
        table = FLAT_FLOW_DELAYS if view.get("ruleset") == FLAT_RULESET else FLOW_DELAYS
        targets = table.get(kind)
        if not targets or (kind == "scoreboard" and params.get("reason") != "theme_completed"):
            return None
        key = "start" if kind in {"ready_countdown", "game_started"} else f"event:{sequence}"
        prefix = (
            f"question:{params['round_id']}:"
            if kind == "question_token_revealed" else key + ":"
        )
        delivered_at = max(
            (entry.get("delivered_at", 0) for name, entry in messages.items()
             if name == key or name.startswith(prefix)),
            default=0,
        )
        if not delivered_at:
            return None
        timings = dict(messages.get("_flow_delays", {}))
        settings = view.get("timing_settings", {})
        for target, setting in targets.items():
            timings[target] = {
                "sequence": sequence,
                "until": delivered_at + settings.get(setting, 0),
            }
        return "_flow_delays", timings

    async def _hide_question(self, chat, game, messages, view, round_id):
        await self._question(
            chat, game, messages, round_id, self.localization.text("flow.hidden", view["locale"]),
            hidden=True,
        )

    async def _render_counts(self, chat, game, messages, view):
        """Durable flat counters projection; SI keeps its themed scoreboard flow."""
        if view.get("ruleset") != FLAT_RULESET:
            return
        await self._send(
            chat, game, messages, "counters",
            counts_message(view, self.localization, view["locale"]),
            edit=True,
        )

    async def _event(self, chat, game, messages, view, event, *, reading_stopped):
        locale = view["locale"]

        def t(key, **values):
            return self.localization.text(key, locale, **values)

        def question_text(text, fully_announced):
            if view.get("question_fully_read_indication", True) and fully_announced:
                return text + " ✅"
            return text

        kind, params = event["kind"], event["parameters"]
        keyboard = (
            game_keyboard()
            if view["status"] == "active" and any(p["self"] for p in view["participants"])
            else None
        )
        key = f"event:{event['sequence']}"
        round_id = params.get("round_id")
        if not params.get("mine") and (
            kind in {"player_abandoned", "player_quit"}
            or (
                kind == "game_cancelled"
                and params.get("reason") == "player_abandoned_before_theme_reveal"
            )
        ):
            await self._send(
                chat, game, messages, key + ":left",
                MessageModel(t("flow.player_left", name=params["name"])),
            )
        if params.get("ballot"):
            await self._send(
                chat,
                game,
                messages,
                f"ballot:{params['appeal_id']}",
                appeal_ballot(params["ballot"], self.localization, locale),
                edit=True,
                kind="ballot",
                appeal_id=params["appeal_id"],
            )
        if kind in {"game_created", "players_assigned", "player_joined"}:
            if view["status"] == "lobby" and any(p["self"] for p in view["participants"]):
                await self._send(
                    chat, game, messages, "join", join_message(view, self.localization, locale),
                    edit=True,
                )
        elif kind in {"ready_countdown", "game_started"}:
            await self._send(
                chat, game, messages, "start", start_message(view, self.localization, locale)
            )
            if view.get("ruleset") == FLAT_RULESET:
                # Flat replaces the SI theme list with a short rules outline and
                # the assigned packet's question count, each in its own message.
                await self._send(
                    chat, game, messages, "start:rules",
                    flat_rules_message(view, self.localization, locale),
                )
                total = flat_questions_message(view, self.localization, locale)
                if total is not None:
                    await self._send(chat, game, messages, "start:questions", total)
        elif kind == "themes_announced":
            text = t(
                "game.themes",
                themes="\n".join(
                    f"{i}) {theme['name']}" for i, theme in enumerate(params["themes"], 1)
                ),
            )
            await self._send(chat, game, messages, key, MessageModel(text))
        elif kind == "theme_started":
            await self._send(
                chat,
                game,
                messages,
                key,
                MessageModel(
                    t(
                        "flow.theme",
                        number=params["position"],
                        name=params["name"],
                        author=params.get("author") or "—",
                        packet=params.get("packet_name") or "—",
                    )
                ),
            )
        elif kind == "theme_commentary_announced":
            text = t("flow.theme_commentary", commentary=params["commentary"])
            for i, chunk in enumerate(plain_chunks(html.unescape(text))):
                await self._send(chat, game, messages, key + f":{i}", MessageModel(chunk))
        elif kind == "question_cost_announced":
            await self._send(
                chat,
                game,
                messages,
                key,
                MessageModel(t("flow.cost", theme=params["theme"], value=params["value"])),
            )
        elif kind == "question_started":
            if view.get("ruleset") == FLAT_RULESET:
                # The ordered question number is announced on its own; the engine
                # holds the reveal routine for message_delay after it.
                await self._send(
                    chat, game, messages, key,
                    flat_question_header(
                        params.get("sequence"), self.localization, locale
                    ),
                )
            else:
                await self._send(
                    chat, game, messages, key,
                    MessageModel(
                        t(
                            "flow.question_progress",
                            number=params.get("sequence"),
                            total=params.get("total") or view.get("question_total") or "—",
                        )
                    ),
                )
        elif kind == "question_token_revealed":
            await self._question(
                chat, game, messages, round_id,
                question_text(
                    params["text"],
                    params.get("total_token_count") is not None
                    and params.get("revealed_token_count", 0) >= params["total_token_count"],
                ),
            )
        elif kind == "player_buzzed":
            await self._hide_question(chat, game, messages, view, round_id)
            if params.get("mine"):
                # Prompt identity lives in the message ledger, so answers survive restart.
                await self._send(
                    chat,
                    game,
                    messages,
                    key,
                    MessageModel(t("flow.form", form=params["form"] or "—")),
                    markup=ForceReply(selective=True),
                    kind="answer",
                    round_id=round_id,
                )
            else:
                await self._send(
                    chat, game, messages, key,
                    MessageModel(t("game.buzzed", name=params["name"])),
                )
        elif kind == "answer_judged":
            if params.get("answer") is not None and not params.get("mine"):
                for i, chunk in enumerate(plain_chunks(params["name"] + ": " + params["answer"])):
                    await self._send(
                        chat, game, messages, key + f":answer:{i}", MessageModel(chunk)
                    )
            verdict = (
                "flow.timeout"
                if params["timed_out"]
                else ("flow.correct" if params["original_correct"] else "flow.incorrect")
            )
            keyboard = game_keyboard() if any(p["self"] for p in view["participants"]) else None
            await self._send(chat, game, messages, key, MessageModel(t(verdict), keyboard))
            if (
                not reading_stopped
                and not params["original_correct"]
                and params.get("revealed_text")
            ):
                await self._question(
                    chat, game, messages, round_id,
                    question_text(params["revealed_text"], params.get("fully_announced", False)),
                )
        elif kind == "answer_counts_updated":
            if params.get("outcome"):
                won = params["outcome"] == "won"
                await self._send(
                    chat, game, messages, key,
                    MessageModel(
                        t(
                            "flow.outcome_won" if won else "flow.outcome_lost",
                            name=params.get("name") or "—",
                            count=(
                                params.get("correct_count", 0)
                                if won else params.get("incorrect_count", 0)
                            ),
                        )
                    ),
                )
            # Verdicts/outcome notices are immediate. Automatic score summaries
            # are immutable scoreboard events emitted only after question close.
        elif kind == "bananza_activated":
            await self._send(
                chat, game, messages, key, MessageModel(t("flow.bananza_activated")),
            )
        elif kind == "question_completed":
            await self._question(
                chat, game, messages, round_id, question_text(params["text"], True)
            )
            text = t(
                "flow.answer",
                answer=params["answer"],
                commentary=params["commentary"],
                author=params["author"],
            )
            if params.get("accepted_answers"):
                text += "\n" + t(
                    "flow.accepted_answers", answers="; ".join(params["accepted_answers"]),
                )
            for i, chunk in enumerate(plain_chunks(html.unescape(text))):
                await self._send(chat, game, messages, key + f":{i}", MessageModel(chunk))
        elif kind == "theme_completed":
            await self._send(
                chat,
                game,
                messages,
                key,
                MessageModel(t("game.theme_completed", name=params["name"])),
            )
        elif kind == "scoreboard":
            if view.get("ruleset") == FLAT_RULESET:
                text = flat_scoreboard_text(view, params, self.localization, locale)
            else:
                text = (
                    t("game.scores")
                    + "\n"
                    + "\n".join(
                        f"{player_name(p, self.bot_username)}: {p['score']}"
                        for p in sorted(params["players"], key=lambda p: -p["score"])
                    )
                )
            await self._send(chat, game, messages, key, MessageModel(text))
        elif kind in {"game_completed", "game_finalized"}:
            await self._send(
                chat,
                game,
                messages,
                "results",
                MessageModel(score_text(view, self.localization, locale, final=True)),
                edit=True,
                markup=ReplyKeyboardRemove(),
            )
            if (
                any(p["self"] for p in view["participants"])
                and sum(not p.get("is_chair", False) for p in view["participants"]) > 1
            ):
                await self._send(chat, game, messages, "rate_title", MessageModel(t("flow.rate")))
                for i, player in enumerate(view["participants"]):
                    if not player["self"] and not player.get("is_chair", False):
                        await self._send(
                            chat,
                            game,
                            messages,
                            f"rate:{i}",
                            rating_message(view, i, self.localization, locale),
                        )
        elif kind in {"appeal_selection_started", "appeal_selection_expired"}:
            await self._send(chat, game, messages, key, MessageModel(t("flow." + kind)))
        elif kind in {"game_paused", "game_resumed"}:
            keyboard = game_keyboard() if any(p["self"] for p in view["participants"]) else None
            await self._send(chat, game, messages, key, MessageModel(t("flow." + kind), keyboard))
        elif kind in {"appeal_voting_started", "appeal_vote_cast"}:
            return
        elif kind in {"appeal_vote_rejected", "appeal_commentary_requested", "appeal_escalated"}:
            await self._send(
                chat,
                game,
                messages,
                key,
                MessageModel(t("flow." + kind), keyboard),
                kind=kind,
                appeal_id=params["appeal_id"],
            )
        elif kind == "appeal_resolved":
            await self._send(
                chat,
                game,
                messages,
                key,
                MessageModel(
                    t(
                        "game.appeal_decision",
                        decision=t("game.approved" if params["approved"] else "game.rejected"),
                    ),
                    keyboard,
                ),
            )
        elif kind == "appeal_score_corrected":
            if view.get("ruleset") == FLAT_RULESET and not any(
                row.get("correct_delta", 0) or row.get("incorrect_delta", 0)
                for row in params.get("corrections", ())
            ):
                return  # Practice-history corrections do not change official scores.
            if view["status"] in {"completed", "finalized"}:
                await self._send(
                    chat,
                    game,
                    messages,
                    "results",
                    MessageModel(score_text(view, self.localization, locale, final=True)),
                    edit=True,
                    markup=ReplyKeyboardRemove(),
                )
            else:
                # A mid-game flat correction can restore or remove eligibility
                # and revise the winner order; update the durable counters.
                await self._render_counts(chat, game, messages, view)
        elif kind in {
            "game_cancelled", "game_abandoned", "game_failed_to_start", "game_inactivity_closed",
        }:
            await self._send(
                chat,
                game,
                messages,
                key,
                MessageModel(t("game.notice." + kind)),
                markup=ReplyKeyboardRemove(),
            )
        elif kind == "player_reconnected" and params["mine"]:
            await self._send(
                chat, game, messages, key, MessageModel(t("flow.reconnected"), keyboard)
            )
            question = view.get("question")
            flat = view.get("ruleset") == FLAT_RULESET
            if question:
                if flat:
                    # Flat reconnects show the same ordered question number header
                    # instead of a themed cost announcement.
                    await self._send(
                        chat,
                        game,
                        messages,
                        key + ":progress",
                        flat_question_header(
                            question["sequence"], self.localization, locale
                        ),
                    )
                else:
                    await self._send(
                        chat,
                        game,
                        messages,
                        key + ":cost",
                        MessageModel(
                            t(
                                "flow.cost",
                                theme=(view.get("theme") or {}).get("name", "—"),
                                value=question["value"],
                            )
                        ),
                    )
                    remaining = (
                        messages[key + ":cost"].get("delivered_at", 0)
                        + view.get("timing_settings", {}).get(
                            "question_cost_announcement_delay", 0
                        )
                        - time.time()
                    )
                    if remaining > 0:
                        raise RetryableDeliveryError(
                            "Reconnection question cost delay",
                            retry_after_seconds=remaining,
                        )
                question_round = str(question["round_id"])
                if question["accepted_buzzer_id"]:
                    await self._hide_question(chat, game, messages, view, question_round)
                else:
                    await self._question(
                        chat, game, messages, question_round,
                        question_text(question["text"], question.get("fully_announced", False)),
                    )
                if question["revealed_answer"] is not None:
                    text = t(
                        "flow.answer",
                        answer=question["revealed_answer"],
                        commentary=question["commentary"] or "",
                        author=question["author"],
                    )
                    if question.get("accepted_answers"):
                        text += "\n" + t(
                            "flow.accepted_answers",
                            answers="; ".join(question["accepted_answers"]),
                        )
                    for i, chunk in enumerate(plain_chunks(html.unescape(text))):
                        await self._send(
                            chat, game, messages, key + f":answer:{i}", MessageModel(chunk)
                        )
            if flat:
                await self._render_counts(chat, game, messages, view)
            if view.get("appeal"):
                ballot = {**view["appeal"], "can_vote": "vote" in view["actions"]}
                await self._send(
                    chat,
                    game,
                    messages,
                    f"ballot:{ballot['id']}",
                    appeal_ballot(ballot, self.localization, locale),
                    edit=True,
                    kind="ballot",
                    appeal_id=str(ballot["id"]),
                )

    async def cleanup(self, payload):
        chat, game = int(payload["recipient_telegram_user_id"]), str(payload["game_id"])
        async with self.locks[chat]:
            state = await self.protocol.request(
                "telegram.game.presentation", telegram_user_id=chat, game_id=game
            )
            messages = state["messages"]
            done = set(messages.get("_deleted", {}).get("ids", []))
            ids = set(payload["message_ids"])
            for mid in sorted(ids - done):
                try:
                    await self.bot.delete_message(chat, mid)
                except TelegramRetryAfter as error:
                    raise RetryableDeliveryError(
                        "Telegram flood wait", retry_after_seconds=int(error.retry_after)
                    ) from error
                except (TelegramBadRequest, TelegramForbiddenError):
                    # Telegram cannot delete old messages or messages in blocked chats.
                    pass
                done.add(mid)
                await self.record(chat, game, key="_deleted", value={"ids": sorted(done)})


def game_delivery_handler(bot, localization, protocol, references, bot_username=None):
    return GameDelivery(bot, localization, protocol, references, bot_username)
