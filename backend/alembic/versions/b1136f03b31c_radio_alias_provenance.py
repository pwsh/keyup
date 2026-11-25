"""radio alias provenance: where ``radios.alias`` came from, and every value proposed for it

Two things:

``radios.alias_source`` / ``alias_confidence`` / ``alias_updated_at`` / ``alias_batch_id``
    who set the stored alias (``manual | talker | import | playlist | recorder``,
    ``app.models.ALIAS_SOURCES``), whether it is the whole alias (``full | head7 |
    unknown``, ``app.models.ALIAS_CONFIDENCES``), when it last changed, and the import batch
    that wrote it.  Text, not native enums, so a new source is a code change.  All four are
    nullable with no default, so adding them is a catalogue-only change: no table rewrite,
    no scan.  ``alias_batch_id`` has no foreign key (the batches table comes later).
``radio_alias_candidates``
    one row per ``(radio, source, value)`` anything has proposed, so a value that lost to a
    stronger source survives.  ``FK radios ON DELETE CASCADE``; unique ``(radio_pk, source,
    value)``; index ``(radio_pk, last_seen_at DESC)``.  Created empty.

Backfill: every radio that already has an alias and no source is marked ``recorder`` /
``unknown`` — before this revision ingest was the only automated writer (the recorder's
alias, stored once), and nothing records whether an older value was typed in or imported,
so the weakest claim is the honest one.  ``alias_updated_at`` stays NULL (the time is not
known).  No other column is touched; ``updated_at`` is set by the ORM, not by a trigger, so
it keeps its value.  The UPDATE runs outside the DDL transaction in id ranges of
:data:`BATCH` rows, each its own short transaction under ``lock_timeout = '2s'``, so ingest
upserting the same radios waits at most one batch.  It is idempotent (``alias_source IS
NULL`` in the predicate), so a run interrupted mid-backfill finishes on the next attempt;
the DDL is ``IF NOT EXISTS`` for the same reason.

The DDL transaction also sets ``lock_timeout = '2s'``: ``ADD COLUMN`` needs a brief ACCESS
EXCLUSIVE lock on ``radios`` and the candidates FK a SHARE ROW EXCLUSIVE one, and without the
cap a lock queued behind a long reader would stall every ingest upsert behind it.  On
timeout the migration fails cleanly and can be re-run.  ``calls`` is not touched.

Downgrade drops the table and the four columns (the provenance is lost; the aliases are not).

Revision ID: b1136f03b31c
Revises: 3506d783396e
Create Date: 2026-11-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b1136f03b31c"
down_revision: str | None = "3506d783396e"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

#: Radios per backfill transaction (an id range, so a batch may hold fewer).
BATCH = 5_000
LOCK_TIMEOUT = "2s"

#: Values written by the backfill, copied here so a later change to
#: ``app.models.ALIAS_SOURCES`` cannot change what this revision did.
BACKFILL_SOURCE = "recorder"
BACKFILL_CONFIDENCE = "unknown"

#: The new ``radios`` columns: name -> type.  All nullable, no default.
NEW_COLUMNS: dict[str, sa.types.TypeEngine] = {
    "alias_source": sa.Text(),
    "alias_confidence": sa.Text(),
    "alias_updated_at": sa.DateTime(timezone=True),
    "alias_batch_id": sa.BigInteger(),
}


def backfill(bind: sa.engine.Connection, batch: int = BATCH) -> int:
    """Mark every legacy alias ``recorder`` / ``unknown``; the number of radios changed."""
    bounds = bind.execute(
        sa.text("SELECT min(id), max(id) FROM radios WHERE alias IS NOT NULL AND alias_source IS NULL")
    ).one()
    if bounds[0] is None:
        return 0
    changed = 0
    low, high = int(bounds[0]), int(bounds[1])
    update = sa.text(
        "UPDATE radios SET alias_source = :source, alias_confidence = :confidence "
        "WHERE id >= :low AND id < :high AND alias IS NOT NULL AND alias_source IS NULL"
    )
    while low <= high:
        result = bind.execute(
            update,
            {"source": BACKFILL_SOURCE, "confidence": BACKFILL_CONFIDENCE, "low": low, "high": low + batch},
        )
        changed += result.rowcount or 0
        low += batch
    return changed


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    for name, type_ in NEW_COLUMNS.items():
        op.add_column("radios", sa.Column(name, type_, nullable=True), if_not_exists=True)

    op.create_table(
        "radio_alias_candidates",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("radio_pk", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Text(), server_default=sa.text("'unknown'"), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sightings", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("batch_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["radio_pk"], ["radios.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "radio_pk", "source", "value", name="uq_radio_alias_candidates_radio_source_value"
        ),
        if_not_exists=True,
    )
    op.create_index(
        "ix_radio_alias_candidates_radio_last_seen",
        "radio_alias_candidates",
        ["radio_pk", sa.text("last_seen_at DESC")],
        if_not_exists=True,
    )

    # Commit the DDL, then backfill in short transactions of its own.
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        bind.exec_driver_sql(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
        try:
            backfill(bind)
        finally:
            bind.exec_driver_sql("RESET lock_timeout")


def downgrade() -> None:
    # The same cap as the upgrade: DROP COLUMN needs ACCESS EXCLUSIVE on ``radios``.
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_index("ix_radio_alias_candidates_radio_last_seen", table_name="radio_alias_candidates")
    op.drop_table("radio_alias_candidates")
    for name in reversed(list(NEW_COLUMNS)):
        op.drop_column("radios", name)
