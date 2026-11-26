"""Anki interchange: import review type, classification analysis kind and policy feature.

Revision ID: 0033_anki_interop
Revises: 0032_play_history_revision_index
"""

import json

import sqlalchemy as sa
from alembic import op

revision = "0033_anki_interop"
down_revision = "0032_play_history_revision_index"
branch_labels = None
depends_on = None

ANKI_TAG_CLASSIFICATION = {
    "enabled": False,
    "limit": 20,
    "reset_period": "daily",
    "cache_hit_charging": False,
    "queued_request_cap": 3,
    "in_flight_request_cap": 2,
}


def upgrade():
    # Existing immutable policy versions gain the new managed feature with a
    # disabled default; later versions configure it through the admin AI settings.
    op.execute(
        sa.text(
            "UPDATE training_feature_policies "
            "SET features = jsonb_set("
            "features, '{anki_tag_classification}', CAST(:payload AS jsonb))"
        ).bindparams(sa.bindparam("payload", json.dumps(ANKI_TAG_CLASSIFICATION)))
    )
    op.drop_constraint("ck_knowledge_imports_379cec0cb4bb", "knowledge_imports")
    op.create_check_constraint(
        "ck_knowledge_imports_anki_type",
        "knowledge_imports",
        "type IN ('dissection', 'collection', 'anki')",
    )
    op.drop_constraint("ck_training_analysis_requests_e725ba5b3f51", "training_analysis_requests")
    op.create_check_constraint(
        "ck_training_analysis_requests_anki_kind",
        "training_analysis_requests",
        "kind IN ('dissection', 'best_buzz', 'common_knowledge', 'anki_tag_classification')",
    )
    op.drop_constraint("ck_training_analysis_artifacts_e725ba5b3f51", "training_analysis_artifacts")
    op.create_check_constraint(
        "ck_training_analysis_artifacts_anki_kind",
        "training_analysis_artifacts",
        "kind IN ('dissection', 'best_buzz', 'common_knowledge', 'anki_tag_classification')",
    )


def downgrade():
    # Never delete a live request while abandoning its quota reservation.
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM training_analysis_requests
                     WHERE kind = 'anki_tag_classification' AND status IN ('queued', 'running'))
          THEN RAISE EXCEPTION 'Cancel active Anki classification requests before downgrade';
          END IF;
        END $$;
    """)
    op.execute("""
        UPDATE durable_jobs SET status = 'cancelled', lease_token = NULL, lease_expires_at = NULL
        WHERE kind = 'training.analysis' AND status IN ('queued', 'running')
          AND payload->>'artifact_id' IN
              (SELECT id::text FROM training_analysis_artifacts
               WHERE kind = 'anki_tag_classification')
    """)
    # Classification requests/artifacts of the removed kind are deleted rather than
    # violating the restored constraint; staged anki reviews are removed with them.
    op.execute("DELETE FROM training_analysis_requests WHERE kind = 'anki_tag_classification'")
    op.execute(
        "DELETE FROM training_analysis_artifacts "
        "WHERE kind = 'anki_tag_classification' "
        "AND id NOT IN (SELECT artifact_id FROM training_analysis_requests)"
    )
    op.execute("DELETE FROM knowledge_imports WHERE type = 'anki'")
    op.execute(
        "UPDATE training_feature_policies "
        "SET features = features - 'anki_tag_classification'"
    )
    op.drop_constraint("ck_training_analysis_artifacts_anki_kind", "training_analysis_artifacts")
    op.create_check_constraint(
        "ck_training_analysis_artifacts_e725ba5b3f51",
        "training_analysis_artifacts",
        "kind IN ('dissection', 'best_buzz', 'common_knowledge')",
    )
    op.drop_constraint("ck_training_analysis_requests_anki_kind", "training_analysis_requests")
    op.create_check_constraint(
        "ck_training_analysis_requests_e725ba5b3f51",
        "training_analysis_requests",
        "kind IN ('dissection', 'best_buzz', 'common_knowledge')",
    )
    op.drop_constraint("ck_knowledge_imports_anki_type", "knowledge_imports")
    op.create_check_constraint(
        "ck_knowledge_imports_379cec0cb4bb",
        "knowledge_imports",
        "type IN ('dissection', 'collection')",
    )
