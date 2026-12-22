"""Keep live Telegram reveals and response windows behind confirmed delivery."""

from datetime import datetime

from sqlalchemy import select

from sitg_bot.domain.game_settings import GameSettings
from sitg_bot.storage.models import (
    GameEventRecord,
    GameParticipantRecord,
    OutboxEventRecord,
    PlayerRecord,
    TelegramGameViewRecord,
)

TIMED_DELIVERY_EVENTS = frozenset({
    "question_cost_announced", "question_token_revealed", "player_buzzed", "answer_judged",
})


async def sync_delivery_deadline(session, game) -> bool:
    """Align the current deadline; return whether a live player's delivery is pending.

    Only adapters that opt into delivery receipts participate. Observers, console
    clients, departed players and terminal delivery failures cannot hold up a game.
    Callers hold the game lock, including when accepting a buzz or an answer.
    """
    if game.status != "active" or game.phase != "question" or game.paused:
        return False
    answering = game.accepted_buzzer_id is not None
    deadline_name = (
        "answer_deadline" if answering else
        "progression_deadline" if game.progression_deadline is not None else "buzz_deadline"
    )
    if getattr(game, deadline_name) is None:
        return False
    players = (await session.execute(
        select(PlayerRecord.telegram_user_id, TelegramGameViewRecord.messages)
        .join(GameParticipantRecord, GameParticipantRecord.player_id == PlayerRecord.id)
        .join(TelegramGameViewRecord, (
            (TelegramGameViewRecord.game_id == GameParticipantRecord.game_id)
            & (TelegramGameViewRecord.player_id == PlayerRecord.id)
        ))
        .where(
            GameParticipantRecord.game_id == game.id,
            GameParticipantRecord.active.is_(True),
            GameParticipantRecord.joined.is_(True),
            TelegramGameViewRecord.connected.is_(True),
            TelegramGameViewRecord.dismissed_at.is_(None),
            TelegramGameViewRecord.messages["_delivery_timing"]["enabled"].as_boolean().is_(True),
            GameParticipantRecord.id == game.accepted_buzzer_id if answering else True,
        )
    )).all()
    if not players:
        return False
    source = (await session.execute(
        select(GameEventRecord.sequence, GameEventRecord.kind)
        .where(
            GameEventRecord.game_id == game.id,
            GameEventRecord.payload["round_id"].as_string() == str(game.current_round_id),
            GameEventRecord.kind.in_(
                ("player_buzzed",) if answering else
                ("question_cost_announced", "question_token_revealed", "answer_judged")
            ),
        )
        .order_by(GameEventRecord.sequence.desc()).limit(1)
    )).first()
    if source is None:
        return False

    delivered = []
    pending_chats = []
    for chat, messages in players:
        receipt = messages["_delivery_timing"]
        if receipt.get("sequence", 0) >= source.sequence:
            delivered.append(datetime.fromisoformat(receipt["delivered_at"]))
        else:
            pending_chats.append(f"telegram:chat:{chat}")
    if pending_chats and await session.scalar(
        select(OutboxEventRecord.id).where(
            OutboxEventRecord.aggregate_id == game.id,
            OutboxEventRecord.aggregate_sequence == source.sequence,
            OutboxEventRecord.topic == "game.event",
            OutboxEventRecord.partition_key.in_(pending_chats),
            OutboxEventRecord.status.in_(("pending", "processing")),
        ).limit(1)
    ):
        return True
    if not delivered:
        return False

    settings = GameSettings.from_mapping(game.assignment_plan["parameters"])
    if answering:
        delay = settings.answer_delta
    elif deadline_name == "buzz_deadline":
        delay = settings.buzz_delta
        if source.kind == "question_token_revealed":
            delay += settings.buzz_timer_countdown_delta
    elif game.progression_stage == "buzz_timer_start":
        delay = settings.buzz_timer_countdown_delta
    elif source.kind == "question_cost_announced":
        delay = settings.question_cost_announcement_delta
    else:
        delay = settings.token_delta
    setattr(game, deadline_name, max(getattr(game, deadline_name), max(delivered) + delay))
    return False
