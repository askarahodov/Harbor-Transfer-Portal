"""mark signing/trust as legacy audit metadata (ADR-010, #636)

Signing/trust was removed from the 2.0 workflow. Historic signing columns are
NOT dropped: they stay as legacy/audit metadata so already-completed operations
keep their original evidence. This migration only:

- renames the live signing fingerprint column to an explicit ``legacy_*`` name
  (data preserved 1:1, values untouched);
- documents the pre-existing ``handoff_*`` columns as legacy audit metadata;
- adds a marker column so legacy-signed import previews stay readable and are
  explicitly identifiable after the signing model is gone.

No users, Harbor profiles, operations, receipts or history rows are deleted or
rewritten beyond the in-place column rename.
"""

import sqlalchemy as sa

from alembic import op

revision = "0013_legacy_signing_trust"
down_revision = "0012_first_run_admin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("operations") as batch:
        batch.alter_column(
            "bundle_signing_key_fingerprint",
            new_column_name="legacy_bundle_signing_key_fingerprint",
            existing_type=sa.String(64),
            existing_nullable=True,
        )
        batch.add_column(
            sa.Column(
                "legacy_signing_metadata",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
        # A non-empty historic fingerprint marks the operation as produced by
        # the legacy signed Bundle v1 workflow. The value itself is preserved.
        batch.add_column(
            sa.Column(
                "legacy_handoff_metadata",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
    op.execute(
        sa.text(
            "UPDATE operations SET legacy_signing_metadata = 1 "
            "WHERE legacy_bundle_signing_key_fingerprint IS NOT NULL"
        )
    )
    op.execute(
        sa.text(
            "UPDATE operations SET legacy_handoff_metadata = 1 "
            "WHERE handoff_filename IS NOT NULL "
            "OR handoff_sha256 IS NOT NULL "
            "OR handoff_size_bytes IS NOT NULL"
        )
    )


def downgrade() -> None:
    with op.batch_alter_table("operations") as batch:
        batch.drop_column("legacy_handoff_metadata")
        batch.drop_column("legacy_signing_metadata")
        batch.alter_column(
            "legacy_bundle_signing_key_fingerprint",
            new_column_name="bundle_signing_key_fingerprint",
            existing_type=sa.String(64),
            existing_nullable=True,
        )
