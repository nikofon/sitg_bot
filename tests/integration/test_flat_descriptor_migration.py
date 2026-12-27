"""Focused migration acceptance for 0025_register_7o3x_descriptors.

Runs against the ONE owned disposable workstream database through the existing
pytest + Alembic infrastructure only (no temporary databases, no new drivers).
Every case leaves the database back at head with the canonical descriptors, so
the suite is order-independent and other integration tests see the activated
state afterwards.

Ownership contract under test: absent rows are inserted canonically; exactly
matching canonical rows support idempotent re-runs and retired-row reactivation;
non-owned or divergent collisions refuse the upgrade atomically (no partial
registration); downgrade only ever deletes/retires positively identified
canonical rows and preserves pinned histories and non-owned rows.
"""

import asyncio
import os
import uuid
from contextlib import contextmanager

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from test_lobby_architecture import database_url as database_url
from test_lobby_architecture import tournament_fixture

from sitg_bot.storage.database import Database
from sitg_bot.storage.models import (
    GameRulesetVersionRecord,
    TournamentRecord,
    TournamentTypeVersionRecord,
)

pytestmark = pytest.mark.integration

PRE = "0024_flat_game_execution"
HEAD = "0027_7o3x_question_selection"
RULESET_ID = "20000000-0000-0000-0000-000000000002"
LADDER_V2_ID = "10000000-0000-0000-0000-000000000003"
PARAMETER_SCHEMA = (
    '{"correct_target": "integer", "incorrect_target": "integer", "ready_delay": "number",'
    ' "message_delay": "number", "question_token_delay": "number",'
    ' "question_token_target_chars": "integer",'
    ' "question_fully_read_indication": "boolean", "buzz_timer_countdown_delay": "number",'
    ' "buzz_timeout": "number", "answer_timeout": "number", "between_questions_delay": "number",'
    ' "pausing_allowed": "boolean", "minimum_players": "integer", "maximum_players": "integer"}'
)
CONTENT_SCHEMA = (
    '{"play_unit": "7o3x_packet", "exposure_claims": ["question"],'
    ' "progression": "buzz_and_answer", "content_schema": "7o3x.packet.v1"}'
)
LADDER_RULES = (
    '{"compatible_rulesets": ["si", "7o3x"], "minimum_players": 1, "maximum_players": 12,'
    ' "open_ended": true, "rated": true, "supports_hybrid_matchmaking": true}'
)


@contextmanager
def _alembic(url: str):
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = url
    try:
        yield config
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous


async def _upgrade(url: str, target: str) -> None:
    with _alembic(url) as config:
        await asyncio.to_thread(command.upgrade, config, target)


async def _downgrade(url: str, target: str) -> None:
    with _alembic(url) as config:
        await asyncio.to_thread(command.downgrade, config, target)


async def _version(url: str) -> str:
    database = Database(url)
    try:
        async with database.sessions() as session:
            return await session.scalar(text("SELECT version_num FROM alembic_version"))
    finally:
        await database.close()


async def _descriptors(url: str):
    database = Database(url)
    try:
        async with database.sessions() as session:
            ruleset = await session.scalar(
                select(GameRulesetVersionRecord).where(
                    GameRulesetVersionRecord.key == "7o3x",
                    GameRulesetVersionRecord.version == 1,
                )
            )
            ladder = await session.scalar(
                select(TournamentTypeVersionRecord).where(
                    TournamentTypeVersionRecord.key == "ladder",
                    TournamentTypeVersionRecord.version == 2,
                )
            )
            return ruleset, ladder
    finally:
        await database.close()


async def _delete_descriptors(url: str) -> None:
    database = Database(url)
    try:
        async with database.transaction() as session:
            await session.execute(
                text("DELETE FROM game_ruleset_versions WHERE key = '7o3x' AND version = 1")
            )
            await session.execute(
                text("DELETE FROM tournament_type_versions WHERE key = 'ladder' AND version = 2")
            )
    finally:
        await database.close()


async def _to_pre(url: str) -> None:
    """Deterministic pre-migration state: 0024 with no (7o3x,1)/(ladder,2) rows."""
    if await _version(url) == HEAD:
        await _downgrade(url, PRE)
    await _delete_descriptors(url)


async def _to_head(url: str) -> None:
    if await _version(url) != HEAD:
        await _upgrade(url, "head")


async def test_upgrade_refuses_non_owned_ruleset_collision_without_partial_registration(
    database_url,
):
    try:
        await _to_pre(database_url)
        async with Database(database_url).transaction() as session:
            await session.execute(
                text(
                    "INSERT INTO game_ruleset_versions"
                    " (id, key, version, name, parameter_schema, content_schema, active)"
                    " VALUES (CAST(:id AS UUID), '7o3x', 1, 'Foreign', '{}'::jsonb,"
                    " '{}'::jsonb, TRUE)"
                ),
                {"id": str(uuid.uuid4())},
            )
        with pytest.raises(Exception, match="refuses"):
            await _upgrade(database_url, "head")
        # Atomic refusal: version unchanged and nothing partially registered.
        assert await _version(database_url) == PRE
        ruleset, ladder = await _descriptors(database_url)
        assert ruleset is not None and ruleset.name == "Foreign"
        assert ladder is None
    finally:
        await _delete_descriptors(database_url)
        await _to_head(database_url)


async def test_upgrade_refuses_canonical_id_with_divergent_contract(database_url):
    try:
        await _to_pre(database_url)
        async with Database(database_url).transaction() as session:
            await session.execute(
                text(
                    "INSERT INTO game_ruleset_versions"
                    " (id, key, version, name, parameter_schema, content_schema, active)"
                    " VALUES (CAST(:id AS UUID), '7o3x', 1, 'Test only', '{}'::jsonb,"
                    " '{}'::jsonb, FALSE)"
                ),
                {"id": RULESET_ID},
            )
        with pytest.raises(Exception, match="refuses"):
            await _upgrade(database_url, "head")
        assert await _version(database_url) == PRE
        ruleset, ladder = await _descriptors(database_url)
        assert ruleset is not None and ruleset.name == "Test only" and not ruleset.active
        assert ladder is None
    finally:
        await _delete_descriptors(database_url)
        await _to_head(database_url)


async def test_upgrade_refuses_non_owned_ladder_collision_and_rolls_back_ruleset_insert(
    database_url,
):
    try:
        await _to_pre(database_url)
        async with Database(database_url).transaction() as session:
            await session.execute(
                text(
                    "INSERT INTO tournament_type_versions (id, key, version, name, rules, active)"
                    " VALUES (CAST(:id AS UUID), 'ladder', 2, 'Ladder',"
                    " '{\"compatible_rulesets\": [\"si\"]}'::jsonb, TRUE)"
                ),
                {"id": str(uuid.uuid4())},
            )
        with pytest.raises(Exception, match="refuses"):
            await _upgrade(database_url, "head")
        assert await _version(database_url) == PRE
        ruleset, ladder = await _descriptors(database_url)
        # The ruleset insert rolled back with the transaction: no partial registration.
        assert ruleset is None
        assert ladder is not None and ladder.rules["compatible_rulesets"] == ["si"]
    finally:
        await _delete_descriptors(database_url)
        await _to_head(database_url)


async def test_clean_registration_is_idempotent_and_reactivates_retired_canonical_row(
    database_url,
):
    try:
        await _to_pre(database_url)
        await _upgrade(database_url, "head")
        ruleset, ladder = await _descriptors(database_url)
        assert str(ruleset.id) == RULESET_ID and ruleset.name == "7o3x" and ruleset.active
        assert ruleset.parameter_schema["question_count"] == "integer"
        assert ruleset.content_schema["play_unit"] == "7o3x_question"
        assert str(ladder.id) == LADDER_V2_ID and ladder.active
        assert ladder.rules["compatible_rulesets"] == ["si", "7o3x"]
        # A repeated upgrade at head is a no-op, not an error.
        await _upgrade(database_url, "head")

        # Retired canonical row with the exact contract: reactivated, id preserved.
        await _downgrade(database_url, PRE)
        assert await _descriptors(database_url) == (None, None)
        async with Database(database_url).transaction() as session:
            await session.execute(
                text(
                    "INSERT INTO game_ruleset_versions"
                    " (id, key, version, name, parameter_schema, content_schema, active)"
                    " VALUES (CAST(:id AS UUID), '7o3x', 1, '7o3x', CAST(:ps AS JSONB),"
                    " CAST(:cs AS JSONB), FALSE)"
                ),
                {"id": RULESET_ID, "ps": PARAMETER_SCHEMA, "cs": CONTENT_SCHEMA},
            )
        await _upgrade(database_url, "head")
        ruleset, ladder = await _descriptors(database_url)
        assert str(ruleset.id) == RULESET_ID and ruleset.active
        assert str(ladder.id) == LADDER_V2_ID and ladder.active
    finally:
        await _to_head(database_url)


async def test_downgrade_retires_pinned_canonical_rows_and_preserves_history(database_url):
    database = Database(database_url)
    try:
        await _to_head(database_url)
        fixture = await tournament_fixture(database, player_count=1)
        async with database.transaction() as session:
            tournament = await session.get(TournamentRecord, fixture.tournament_id)
            tournament.type_version_id = uuid.UUID(LADDER_V2_ID)
            tournament.game_ruleset_version_id = uuid.UUID(RULESET_ID)
        await _downgrade(database_url, PRE)
        ruleset, ladder = await _descriptors(database_url)
        # Pinned canonical rows are retired, never deleted or rewritten.
        assert str(ruleset.id) == RULESET_ID and not ruleset.active
        assert ruleset.name == "7o3x"
        assert str(ladder.id) == LADDER_V2_ID and not ladder.active
        assert ladder.rules["compatible_rulesets"] == ["si", "7o3x"]
        # Unpin, then a clean upgrade reactivates the same canonical rows.
        async with database.transaction() as session:
            tournament = await session.get(TournamentRecord, fixture.tournament_id)
            ladder_v1 = await session.scalar(
                select(TournamentTypeVersionRecord).where(
                    TournamentTypeVersionRecord.key == "ladder",
                    TournamentTypeVersionRecord.version == 1,
                )
            )
            si = await session.scalar(
                select(GameRulesetVersionRecord).where(
                    GameRulesetVersionRecord.key == "si",
                    GameRulesetVersionRecord.version == 1,
                )
            )
            tournament.type_version_id = ladder_v1.id
            tournament.game_ruleset_version_id = si.id
        await _upgrade(database_url, "head")
        ruleset, ladder = await _descriptors(database_url)
        assert ruleset.active and ladder.active
    finally:
        await database.close()
        await _to_head(database_url)


async def test_downgrade_leaves_non_owned_and_divergent_rows_untouched(database_url):
    try:
        await _to_head(database_url)
        # A canonical-id row whose contract diverged post-registration is not
        # positively owned: downgrade must not delete or retire it.
        async with Database(database_url).transaction() as session:
            await session.execute(
                text(
                    "UPDATE game_ruleset_versions SET name = 'Renamed by someone else'"
                    " WHERE id = CAST(:id AS UUID)"
                ),
                {"id": RULESET_ID},
            )
            await session.execute(
                text("DELETE FROM tournament_type_versions WHERE id = CAST(:id AS UUID)"),
                {"id": LADDER_V2_ID},
            )
            await session.execute(
                text(
                    "INSERT INTO tournament_type_versions (id, key, version, name, rules, active)"
                    " VALUES (CAST(:id AS UUID), 'ladder', 2, 'Ladder',"
                    " '{\"compatible_rulesets\": [\"si\"]}'::jsonb, TRUE)"
                ),
                {"id": str(uuid.uuid4())},
            )
        await _downgrade(database_url, PRE)
        assert await _version(database_url) == PRE
        ruleset, ladder = await _descriptors(database_url)
        assert ruleset is not None and ruleset.name == "Renamed by someone else"
        assert ruleset.active  # untouched, not retired
        assert ladder is not None and ladder.rules["compatible_rulesets"] == ["si"]
        assert str(ladder.id) != LADDER_V2_ID  # foreign row untouched
    finally:
        await _delete_descriptors(database_url)
        await _to_head(database_url)
