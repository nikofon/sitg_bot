"""Persist paused-game inactivity deadlines, conservatively initializing existing pauses."""

import sqlalchemy as sa
from alembic import op

revision = "0022_paused_game_inactivity"
down_revision = "0021_testers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("games", sa.Column("pause_inactivity_deadline", sa.DateTime(timezone=True)))
    # Historical last_activity_at also includes background work. Do not interpret it as
    # player activity or retroactively expire existing pauses: grant a full week now.
    op.execute("""
        UPDATE games SET pause_inactivity_deadline = CURRENT_TIMESTAMP + INTERVAL '7 days'
        WHERE status = 'active' AND paused
    """)
    op.create_index(
        "ix_games_pause_inactivity_deadline", "games",
        ["status", "paused", "pause_inactivity_deadline"],
    )


def downgrade() -> None:
    op.drop_index("ix_games_pause_inactivity_deadline", table_name="games")
    op.drop_column("games", "pause_inactivity_deadline")
