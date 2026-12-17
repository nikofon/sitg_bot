"""Register active 7o3x v1 and Ladder v2 descriptors; Classic stays SI-only.

Ships together with the registry composition in ``sitg_bot.registries`` so no
consumer can meet a selectable descriptor without the matching runtime.

Ownership model: this revision owns exactly two canonical descriptor rows,
identified by their deterministic ids AND their full expected contract (key,
version, display name, schemas/rules). Frozen descriptor history stays
append-only otherwise:

- an absent row is inserted with the canonical id and contract;
- a row that already matches the canonical id and contract is accepted as-is,
  which makes re-running the upgrade idempotent and reactivates a legitimately
  retired (inactive) canonical row;
- any other pre-existing row at the same (key, version) — a different id, or
  the canonical id with a divergent contract — is NOT this revision's property.
  The upgrade refuses with a clear error and rolls back, registering nothing
  partially; resolve the collision deliberately before migrating.

Downgrade only ever touches positively identified canonical rows carrying the
expected contract: it deletes them while unpinned and retires them (never
rewrites or deletes) while tournaments pin them. Rows this revision does not
own are left exactly as they are.
"""

import json

import sqlalchemy as sa
from alembic import op

revision = "0025_register_7o3x_descriptors"
down_revision = "0024_flat_game_execution"
branch_labels = None
depends_on = None

RULESET_ID = "20000000-0000-0000-0000-000000000002"
LADDER_V2_ID = "10000000-0000-0000-0000-000000000003"

RULESET_NAME = "7o3x"
LADDER_NAME = "Ladder"

# Mirrors SevenOThreeXSettings fields and SevenOThreeXRuleset.parameter_definitions
# value types; the registry stays the runtime authority, this row is the pinned
# descriptor identity and documentation.
PARAMETER_SCHEMA = {
    "correct_target": "integer",
    "incorrect_target": "integer",
    "ready_delay": "number",
    "message_delay": "number",
    "question_token_delay": "number",
    "question_token_target_chars": "integer",
    "question_fully_read_indication": "boolean",
    "buzz_timer_countdown_delay": "number",
    "buzz_timeout": "number",
    "answer_timeout": "number",
    "between_questions_delay": "number",
    "pausing_allowed": "boolean",
    "minimum_players": "integer",
    "maximum_players": "integer",
}
CONTENT_SCHEMA = {
    "play_unit": "7o3x_packet",
    "exposure_claims": ["question"],
    "progression": "buzz_and_answer",
    "content_schema": "7o3x.packet.v1",
}
LADDER_V2_RULES = {
    "compatible_rulesets": ["si", "7o3x"],
    "minimum_players": 1,
    "maximum_players": 12,
    "open_ended": True,
    "rated": True,
    "supports_hybrid_matchmaking": True,
}


def _fetch_ruleset(bind):
    return bind.execute(
        sa.text(
            "SELECT id, name, active, parameter_schema, content_schema"
            " FROM game_ruleset_versions WHERE key = '7o3x' AND version = 1"
        )
    ).first()


def _ruleset_matches_canonical(row) -> bool:
    return (
        str(row.id) == RULESET_ID
        and row.name == RULESET_NAME
        and row.parameter_schema == PARAMETER_SCHEMA
        and row.content_schema == CONTENT_SCHEMA
    )


def _fetch_ladder(bind):
    return bind.execute(
        sa.text(
            "SELECT id, name, active, rules FROM tournament_type_versions"
            " WHERE key = 'ladder' AND version = 2"
        )
    ).first()


def _ladder_matches_canonical(row) -> bool:
    return str(row.id) == LADDER_V2_ID and row.name == LADDER_NAME and row.rules == LADDER_V2_RULES


def upgrade() -> None:
    bind = op.get_bind()
    row = _fetch_ruleset(bind)
    if row is not None and not _ruleset_matches_canonical(row):
        raise RuntimeError(
            "0025_register_7o3x_descriptors refuses to run: game_ruleset_versions already "
            "holds a non-owned (7o3x, 1) row (id "
            f"{row.id}, name {row.name!r}). This revision only owns its canonical "
            f"row {RULESET_ID} with the exact shipped contract; resolve the collision "
            "deliberately before migrating. Nothing was registered."
        )
    ladder_row = _fetch_ladder(bind)
    if ladder_row is not None and not _ladder_matches_canonical(ladder_row):
        raise RuntimeError(
            "0025_register_7o3x_descriptors refuses to run: tournament_type_versions "
            f"already holds a non-owned (ladder, 2) row (id {ladder_row.id}). This "
            f"revision only owns its canonical row {LADDER_V2_ID} with the exact "
            "shipped rules; resolve the collision deliberately before migrating. "
            "Nothing was registered."
        )
    if row is None:
        bind.execute(
            sa.text(
                "INSERT INTO game_ruleset_versions"
                " (id, key, version, name, parameter_schema, content_schema, active)"
                " VALUES (CAST(:id AS UUID), '7o3x', 1, :name,"
                " CAST(:parameter_schema AS JSONB), CAST(:content_schema AS JSONB), TRUE)"
            ),
            {
                "id": RULESET_ID,
                "name": RULESET_NAME,
                "parameter_schema": json.dumps(PARAMETER_SCHEMA),
                "content_schema": json.dumps(CONTENT_SCHEMA),
            },
        )
    elif not row.active:
        # Exact canonical contract, retired: legitimate reactivation, id preserved.
        bind.execute(
            sa.text("UPDATE game_ruleset_versions SET active = TRUE WHERE id = CAST(:id AS UUID)"),
            {"id": RULESET_ID},
        )
    if ladder_row is None:
        bind.execute(
            sa.text(
                "INSERT INTO tournament_type_versions (id, key, version, name, rules, active)"
                " VALUES (CAST(:id AS UUID), 'ladder', 2, :name, CAST(:rules AS JSONB), TRUE)"
            ),
            {
                "id": LADDER_V2_ID,
                "name": LADDER_NAME,
                "rules": json.dumps(LADDER_V2_RULES),
            },
        )
    elif not ladder_row.active:
        bind.execute(
            sa.text(
                "UPDATE tournament_type_versions SET active = TRUE"
                " WHERE id = CAST(:id AS UUID)"
            ),
            {"id": LADDER_V2_ID},
        )


def _downgrade_owned(bind, table: str, fetch, matches, pin_column: str) -> None:
    row = fetch(bind)
    if row is None or not matches(row):
        # Absent or not positively owned: never delete/retire arbitrary same-key rows.
        return
    pinned = bind.execute(
        sa.text(f"SELECT 1 FROM tournaments WHERE {pin_column} = :id LIMIT 1"),
        {"id": row.id},
    ).first()
    if pinned is None:
        bind.execute(sa.text(f"DELETE FROM {table} WHERE id = :id"), {"id": row.id})
    else:
        # Pinned descriptor history is preserved; retire the canonical row only.
        bind.execute(sa.text(f"UPDATE {table} SET active = FALSE WHERE id = :id"), {"id": row.id})


def downgrade() -> None:
    bind = op.get_bind()
    _downgrade_owned(
        bind,
        "game_ruleset_versions",
        _fetch_ruleset,
        _ruleset_matches_canonical,
        "game_ruleset_version_id",
    )
    _downgrade_owned(
        bind,
        "tournament_type_versions",
        _fetch_ladder,
        _ladder_matches_canonical,
        "type_version_id",
    )
