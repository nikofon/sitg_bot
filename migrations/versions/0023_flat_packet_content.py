"""Discriminate packet content and place flat questions without SI containers/values."""

import sqlalchemy as sa
from alembic import op

revision = "0023_flat_packet_content"
down_revision = "0022_paused_game_inactivity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "packet_versions",
        sa.Column("content_schema", sa.String(40), nullable=False, server_default="si.packet.v1"),
    )
    op.create_table(
        "flat_packet_questions",
        sa.Column("packet_version_id", sa.Uuid(), sa.ForeignKey("packet_versions.id"),
                  primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("question_revision_id", sa.Uuid(), sa.ForeignKey("question_revisions.id"),
                  nullable=False),
        sa.UniqueConstraint("packet_version_id", "question_revision_id"),
        sa.CheckConstraint("position > 0"),
    )


def downgrade() -> None:
    op.drop_table("flat_packet_questions")
    op.drop_column("packet_versions", "content_schema")
