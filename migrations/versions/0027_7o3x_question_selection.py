"""Describe question selection in the 7o3x descriptor.

Revision ID: 0027_7o3x_question_selection
Revises: 0026_bananza_continuation
"""

from alembic import op

revision = "0027_7o3x_question_selection"
down_revision = "0026_bananza_continuation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE game_ruleset_versions
        SET parameter_schema = parameter_schema || '{"question_count": "integer"}'::jsonb,
            content_schema = content_schema || '{"play_unit": "7o3x_question"}'::jsonb
        WHERE key = '7o3x' AND version = 1
    """)


def downgrade() -> None:
    op.execute("""
        UPDATE game_ruleset_versions
        SET parameter_schema = parameter_schema - 'question_count',
            content_schema = content_schema || '{"play_unit": "7o3x_packet"}'::jsonb
        WHERE key = '7o3x' AND version = 1
    """)
