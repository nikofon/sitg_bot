"""Register active 7o3x v1 and Ladder v2 descriptors; Classic stays SI-only.

Ships together with the registry composition in ``sitg_bot.registries`` so no
consumer can meet a selectable descriptor without the matching runtime.

Frozen descriptor history stays append-only: rows pinned by tournaments keep their
identity (id) and their pinned rules, and creation/setup paths select the latest
active version per key, so existing tournaments are unaffected. Besides the plain
INSERT path for production databases, the revision recognizes one exact shape: an
inactive placeholder row for the same (key, version) pre-created by 7o3x test
fixtures before activation (``game_ruleset_versions`` named ``Test only``, or a
``ladder`` v2 type version already declaring ``["si", "7o3x"]``). Such a row is
normalized in place to the production descriptor and activated, preserving its id
and every pinned reference. Anything else pre-existing is left untouched, and the
revision never rewrites SI, Classic, or differently-shaped rows.
"""

import sqlalchemy as sa
from alembic import op

revision = "0025_register_7o3x_descriptors"
down_revision = "0024_flat_game_execution"
branch_labels = None
depends_on = None

RULESET_ID = "20000000-0000-0000-0000-000000000002"
LADDER_V2_ID = "10000000-0000-0000-0000-000000000003"

# Mirrors SevenOThreeXSettings fields and SevenOThreeXRuleset.parameter_definitions
# value types; the registry stays the runtime authority, this row is the pinned
# descriptor identity and documentation.
PARAMETER_SCHEMA = (
    '{"correct_target": "integer", "incorrect_target": "integer", '
    '"ready_delay": "number", "message_delay": "number", '
    '"question_token_delay": "number", "question_token_target_chars": "integer", '
    '"question_fully_read_indication": "boolean", '
    '"buzz_timer_countdown_delay": "number", "buzz_timeout": "number", '
    '"answer_timeout": "number", "between_questions_delay": "number", '
    '"pausing_allowed": "boolean", "minimum_players": "integer", '
    '"maximum_players": "integer"}'
)
CONTENT_SCHEMA = (
    '{"play_unit": "7o3x_packet", "exposure_claims": ["question"], '
    '"progression": "buzz_and_answer", "content_schema": "7o3x.packet.v1"}'
)
LADDER_V2_RULES = (
    '{"compatible_rulesets": ["si", "7o3x"], "minimum_players": 1, '
    '"maximum_players": 12, "open_ended": true, "rated": true, '
    '"supports_hybrid_matchmaking": true}'
)


def upgrade() -> None:
    bind = op.get_bind()
    row = bind.execute(
        sa.text(
            "SELECT id, name, active FROM game_ruleset_versions"
            " WHERE key = '7o3x' AND version = 1"
        )
    ).first()
    if row is None:
        bind.execute(
            sa.text(
                "INSERT INTO game_ruleset_versions"
                " (id, key, version, name, parameter_schema, content_schema, active)"
                " VALUES (CAST(:id AS UUID), '7o3x', 1, '7o3x',"
                " CAST(:parameter_schema AS JSONB), CAST(:content_schema AS JSONB), TRUE)"
            ),
            {"id": RULESET_ID, "parameter_schema": PARAMETER_SCHEMA,
             "content_schema": CONTENT_SCHEMA},
        )
    elif not row.active and row.name == "Test only":
        # Generated pre-activation fixture placeholder for this exact (key, version):
        # normalize it in place, preserving the id and every pinned tournament
        # reference. Shipped descriptors were never inactive placeholders, so this
        # branch cannot rewrite production history.
        bind.execute(
            sa.text(
                "UPDATE game_ruleset_versions"
                " SET name = '7o3x', parameter_schema = CAST(:parameter_schema AS JSONB),"
                " content_schema = CAST(:content_schema AS JSONB), active = TRUE"
                " WHERE id = :id"
            ),
            {"id": row.id, "parameter_schema": PARAMETER_SCHEMA,
             "content_schema": CONTENT_SCHEMA},
        )
    row = bind.execute(
        sa.text(
            "SELECT id, active, rules FROM tournament_type_versions"
            " WHERE key = 'ladder' AND version = 2"
        )
    ).first()
    if row is None:
        bind.execute(
            sa.text(
                "INSERT INTO tournament_type_versions (id, key, version, name, rules, active)"
                " VALUES (CAST(:id AS UUID), 'ladder', 2, 'Ladder',"
                " CAST(:rules AS JSONB), TRUE)"
            ),
            {"id": LADDER_V2_ID, "rules": LADDER_V2_RULES},
        )
    elif not row.active and sorted(row.rules.get("compatible_rulesets", ())) == ["7o3x", "si"]:
        # The generated fixture placeholder already declares exactly the production
        # compatibility; adopt it as the shipped descriptor without altering rules.
        bind.execute(
            sa.text(
                "UPDATE tournament_type_versions SET name = 'Ladder', active = TRUE"
                " WHERE id = :id"
            ),
            {"id": row.id},
        )


def downgrade() -> None:
    bind = op.get_bind()
    row = bind.execute(
        sa.text("SELECT id FROM game_ruleset_versions WHERE key = '7o3x' AND version = 1")
    ).first()
    if row is not None:
        pinned = bind.execute(
            sa.text("SELECT 1 FROM tournaments WHERE game_ruleset_version_id = :id LIMIT 1"),
            {"id": row.id},
        ).first()
        if pinned is None:
            bind.execute(
                sa.text("DELETE FROM game_ruleset_versions WHERE id = :id"), {"id": row.id},
            )
        else:
            # Pinned descriptor history is never rewritten; retire it instead.
            bind.execute(
                sa.text("UPDATE game_ruleset_versions SET active = FALSE WHERE id = :id"),
                {"id": row.id},
            )
    row = bind.execute(
        sa.text("SELECT id FROM tournament_type_versions WHERE key = 'ladder' AND version = 2")
    ).first()
    if row is not None:
        pinned = bind.execute(
            sa.text("SELECT 1 FROM tournaments WHERE type_version_id = :id LIMIT 1"),
            {"id": row.id},
        ).first()
        if pinned is None:
            bind.execute(
                sa.text("DELETE FROM tournament_type_versions WHERE id = :id"), {"id": row.id},
            )
        else:
            bind.execute(
                sa.text("UPDATE tournament_type_versions SET active = FALSE WHERE id = :id"),
                {"id": row.id},
            )
