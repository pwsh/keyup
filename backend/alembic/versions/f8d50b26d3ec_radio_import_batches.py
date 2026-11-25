"""radio import batches: a radio alias list's dry run, commit and revert record (P3)

Two new tables, nothing else:

``radio_import_batches``
    one row per uploaded list: ``created_at``, ``created_by``, ``origin`` (free text: where
    the list came from), ``source_format``, ``filename``, ``sha256``, ``system_map`` and
    ``options`` (JSONB), ``status`` (``dry_run | committed | reverted``, a CHECK), ``rows``,
    ``report`` (JSONB, the dry-run report), ``committed_at``, ``reverted_at``.  Indexes on
    ``sha256`` (re-import check) and ``created_at DESC`` (the batch list).
``radio_import_changes``
    one row per value a committed batch changed (``batch_id`` FK ON DELETE CASCADE,
    ``radio_pk``, ``field``, ``old_value``, ``new_value``, ``created_at``), index
    ``(batch_id)``.  ``radio_pk`` has no foreign key, so creating the table takes no lock on
    ``radios``.

On an existing database: two empty tables are created; no existing table is altered,
scanned or locked.  ``lock_timeout = '2s'`` is set anyway, as for every migration in this
series.  Downgrade drops both tables (and with them every batch record).

Revision ID: f8d50b26d3ec
Revises: 6f79e26a5e16
Create Date: 2026-11-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "f8d50b26d3ec"
down_revision: str | None = "6f79e26a5e16"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

LOCK_TIMEOUT = "2s"


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.create_table(
        "radio_import_batches",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column("origin", sa.Text(), nullable=True),
        sa.Column("source_format", sa.Text(), nullable=False),
        sa.Column("filename", sa.Text(), nullable=True),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column(
            "system_map",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "options",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("status", sa.Text(), server_default=sa.text("'dry_run'"), nullable=False),
        sa.Column("rows", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("report", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("committed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reverted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('dry_run', 'committed', 'reverted')", name="ck_radio_import_batches_status"
        ),
        sa.PrimaryKeyConstraint("id"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_radio_import_batches_sha256", "radio_import_batches", ["sha256"], if_not_exists=True
    )
    op.create_index(
        "ix_radio_import_batches_created_at",
        "radio_import_batches",
        [sa.text("created_at DESC")],
        if_not_exists=True,
    )
    op.create_table(
        "radio_import_changes",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("batch_id", sa.BigInteger(), nullable=False),
        sa.Column("radio_pk", sa.BigInteger(), nullable=False),
        sa.Column("field", sa.Text(), nullable=False),
        sa.Column("old_value", sa.Text(), nullable=True),
        sa.Column("new_value", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["batch_id"], ["radio_import_batches.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_radio_import_changes_batch", "radio_import_changes", ["batch_id"], if_not_exists=True
    )


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_index("ix_radio_import_changes_batch", table_name="radio_import_changes")
    op.drop_table("radio_import_changes")
    op.drop_index("ix_radio_import_batches_created_at", table_name="radio_import_batches")
    op.drop_index("ix_radio_import_batches_sha256", table_name="radio_import_batches")
    op.drop_table("radio_import_batches")
