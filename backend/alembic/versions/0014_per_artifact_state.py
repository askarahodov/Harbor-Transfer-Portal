"""per-artifact state for partial transfer and retry (#637)

Adds the per-artifact state columns required by ADR-010 §6 on the existing
``artifact_results`` table (no parallel entity):

- ``artifact_id``      stable Bundle v2 manifest id (indexed, nullable);
- ``attempts``         processing attempt counter (default 0, backfilled);
- ``payload_path``     operation-scoped staging payload relative path;
- ``payload_size``     published payload size in bytes;
- ``payload_checksum`` published payload SHA-256 (hex);
- ``payload_ready_at`` timestamp of the atomic publish step.

No rows are deleted or rewritten. ``status`` remains a free-form string enum, so
the added READY/INVALID values need no column change; existing rows keep their
current values. ``attempts`` is backfilled to 1 for artifacts that already
started, so historic effort stays visible.
"""

import sqlalchemy as sa

from alembic import op

revision = "0014_per_artifact_state"
down_revision = "0013_legacy_signing_trust"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("artifact_results") as batch:
        batch.add_column(sa.Column("artifact_id", sa.String(128), nullable=True))
        batch.add_column(
            sa.Column(
                "attempts",
                sa.Integer(),
                nullable=False,
                server_default="0",
            )
        )
        batch.add_column(sa.Column("payload_path", sa.String(1024), nullable=True))
        batch.add_column(sa.Column("payload_size", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("payload_checksum", sa.String(64), nullable=True))
        batch.add_column(sa.Column("payload_ready_at", sa.DateTime(), nullable=True))
        batch.create_index(
            "ix_artifact_results_artifact_id",
            ["artifact_id"],
        )
    op.execute(
        sa.text(
            "UPDATE artifact_results SET attempts = 1 "
            "WHERE started_at IS NOT NULL AND attempts = 0"
        )
    )


def downgrade() -> None:
    with op.batch_alter_table("artifact_results") as batch:
        batch.drop_index("ix_artifact_results_artifact_id")
        batch.drop_column("payload_ready_at")
        batch.drop_column("payload_checksum")
        batch.drop_column("payload_size")
        batch.drop_column("payload_path")
        batch.drop_column("attempts")
        batch.drop_column("artifact_id")
