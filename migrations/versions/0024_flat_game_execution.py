"""Pin ruleset-neutral round provenance and retain counter/correction execution facts."""

import sqlalchemy as sa
from alembic import op

revision = "0024_flat_game_execution"
down_revision = "0023_flat_packet_content"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("question_rounds", sa.Column("source_packet_version_id", sa.Uuid(),
                                             sa.ForeignKey("packet_versions.id")))
    op.add_column("question_rounds", sa.Column("source_position", sa.Integer()))
    op.execute("""
        UPDATE question_rounds r
        SET source_packet_version_id = p.packet_version_id, source_position = p.position
        FROM packet_questions p, game_themes t
        WHERE r.question_revision_id = p.question_revision_id AND t.game_id = r.game_id
          AND t.theme_revision_id = p.theme_revision_id
          AND t.source_packet_version_id = p.packet_version_id
    """)
    for table in ("game_participants", "score_ledger"):
        names = (("correct_count", "incorrect_count") if table == "game_participants"
                 else ("correct_delta", "incorrect_delta"))
        for name in names:
            op.add_column(table, sa.Column(name, sa.Integer(), nullable=False, server_default="0"))
    for table in ("game_participants", "game_results"):
        op.add_column(table, sa.Column("outcome", sa.String(8)))
        op.add_column(table, sa.Column("winning_order", sa.Integer()))
    for name in ("correct_count", "incorrect_count"):
        op.add_column("game_results", sa.Column(name, sa.Integer()))
    op.create_check_constraint(None, "game_participants",
                               "correct_count >= 0 AND incorrect_count >= 0")
    op.create_check_constraint(None, "game_participants",
                               "outcome IS NULL OR outcome IN ('won', 'lost')")
    op.create_check_constraint(None, "game_participants",
                               "(outcome = 'won') = (winning_order IS NOT NULL)")
    op.add_column("answer_attempts", sa.Column("neutralized", sa.Boolean(), nullable=False,
                                             server_default=sa.text("false")))
    op.add_column("answer_attempts", sa.Column("answer_event_sequence", sa.Integer()))
    # Historic accepted-incorrect appeals neutralized later attempts even when all SI
    # deltas were zero. Recover that fact from accepted appeals, not scalar ledgers.
    op.execute("""
        UPDATE answer_attempts later SET neutralized = true
        FROM appeals a, answer_attempts target
        WHERE a.status = 'accepted' AND a.kind = 'accept_incorrect'
          AND target.id = a.target_attempt_id AND later.round_id = a.round_id
          AND later.attempt_number > target.attempt_number
    """)


def downgrade() -> None:
    op.drop_column("answer_attempts", "answer_event_sequence")
    op.drop_column("answer_attempts", "neutralized")
    for name in ("correct_count", "incorrect_count"):
        op.drop_column("game_results", name)
    # Constraints depend on these columns and PostgreSQL removes them with the columns.
    for table in ("game_participants", "game_results"):
        op.drop_column(table, "winning_order")
        op.drop_column(table, "outcome")
    for table, names in (("game_participants", ("correct_count", "incorrect_count")),
                         ("score_ledger", ("correct_delta", "incorrect_delta"))):
        for name in names:
            op.drop_column(table, name)
    op.drop_column("question_rounds", "source_position")
    op.drop_column("question_rounds", "source_packet_version_id")
