"""Persist automatic Bananza continuation and immutable answer competition scope.

Revision ID: 0026_bananza_continuation
Revises: 0025_register_7o3x_descriptors
"""

import sqlalchemy as sa
from alembic import op

revision = "0026_bananza_continuation"
down_revision = "0025_register_7o3x_descriptors"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Historical answers remain competitive and finished games stay finished.
    # Activation is a locked gameplay transition, never a migration/read effect.
    op.add_column("games", sa.Column("bananza", sa.Boolean(), nullable=False,
                                   server_default=sa.false()))
    op.add_column("answer_attempts", sa.Column("competitive", sa.Boolean(), nullable=False,
                                             server_default=sa.true()))


def downgrade() -> None:
    op.drop_column("answer_attempts", "competitive")
    op.drop_column("games", "bananza")
