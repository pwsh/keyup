"""radio sightings: where a radio was heard (or reported), and its last site and talkgroup

Three things:

``radio_sightings``
    one rolling row per ``(radio, source, site)`` — ``source`` is ``call | event | import``
    (``app.models.SIGHTING_SOURCES``), the site is ``site_id`` when keyup knows it and
    ``site_text`` when only a name was reported.  The unique index is on the expression
    ``(radio_pk, source, COALESCE(site_id, 0), COALESCE(site_text, ''))``, so the table is
    bounded by radios x sites, not by calls.  ``FK radios ON DELETE CASCADE``, ``FK sites ON
    DELETE SET NULL``; ``batch_id`` has no foreign key (the batches table comes later).
    Indexes ``(radio_pk, last_at DESC)``, ``(site_id, last_at DESC)``, ``(batch_id)``.
    Created empty: nothing writes to it yet (the derivation worker is a later revision).
``radios.last_site_id``
    ``INT NULL``, ``FK sites ON DELETE SET NULL``: the site of the newest call or control
    channel event the archive *heard* from this radio.  Never set by an import.
``radios.last_tgid``
    ``INT NULL``: the talkgroup number (not a ``talkgroups`` row) of that newest sighting.

Both columns are nullable with no default, so adding them is a catalogue-only change: no
table rewrite, no scan, every existing radio reads NULL until ingest next hears it.  No
backfill.  ``calls`` is not touched.

Locks.  The DDL transaction sets ``lock_timeout = '2s'``: ``ADD COLUMN`` needs a brief
ACCESS EXCLUSIVE lock on ``radios``; the two new foreign keys need SHARE ROW EXCLUSIVE on
``radios`` and ``sites`` (which blocks writes to them, not reads, for the length of this
transaction — milliseconds, the table it creates is empty).  The ``radios.last_site_id`` key
is added ``NOT VALID`` (no scan under that lock) and validated afterwards in a transaction
of its own, which holds only SHARE UPDATE EXCLUSIVE on ``radios`` (ingest keeps reading and
writing) and ROW SHARE on ``sites``.  The validation reads every radio once; every row is
NULL at that point, so it is a sequential scan of ``radios`` and nothing else.  On a lock
timeout the migration fails cleanly and can be re-run: every step is ``IF NOT EXISTS`` or
checks the catalogue first.

Downgrade drops the table, the constraint and the two columns.

Revision ID: 6f79e26a5e16
Revises: b1136f03b31c
Create Date: 2026-11-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "6f79e26a5e16"
down_revision: str | None = "b1136f03b31c"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

LOCK_TIMEOUT = "2s"
LAST_SITE_FK = "fk_radios_last_site_id_sites"


def _constraint_exists(bind: sa.engine.Connection, name: str) -> bool:
    return bool(
        bind.execute(
            sa.text("SELECT 1 FROM pg_constraint WHERE conname = :name AND conrelid = 'radios'::regclass"),
            {"name": name},
        ).scalar()
    )


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.add_column("radios", sa.Column("last_site_id", sa.Integer(), nullable=True), if_not_exists=True)
    op.add_column("radios", sa.Column("last_tgid", sa.Integer(), nullable=True), if_not_exists=True)
    if not _constraint_exists(op.get_bind(), LAST_SITE_FK):
        op.execute(
            f"ALTER TABLE radios ADD CONSTRAINT {LAST_SITE_FK} FOREIGN KEY (last_site_id) "
            "REFERENCES sites (id) ON DELETE SET NULL NOT VALID"
        )

    op.create_table(
        "radio_sightings",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("radio_pk", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("batch_id", sa.BigInteger(), nullable=True),
        sa.Column("site_id", sa.Integer(), nullable=True),
        sa.Column("site_text", sa.Text(), nullable=True),
        sa.Column("system_p25", sa.Integer(), nullable=True),
        sa.Column("wacn", sa.BigInteger(), nullable=True),
        sa.Column("nac", sa.Integer(), nullable=True),
        sa.Column("tgid", sa.Integer(), nullable=True),
        sa.Column("control_frequency_hz", sa.BigInteger(), nullable=True),
        sa.Column("first_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("count", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.ForeignKeyConstraint(["radio_pk"], ["radios.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["site_id"], ["sites.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        if_not_exists=True,
    )
    op.create_index(
        "uq_radio_sightings_rolling",
        "radio_sightings",
        ["radio_pk", "source", sa.text("COALESCE(site_id, 0)"), sa.text("COALESCE(site_text, '')")],
        unique=True,
        if_not_exists=True,
    )
    op.create_index(
        "ix_radio_sightings_radio_last",
        "radio_sightings",
        ["radio_pk", sa.text("last_at DESC")],
        if_not_exists=True,
    )
    op.create_index(
        "ix_radio_sightings_site_last",
        "radio_sightings",
        ["site_id", sa.text("last_at DESC")],
        if_not_exists=True,
    )
    op.create_index("ix_radio_sightings_batch", "radio_sightings", ["batch_id"], if_not_exists=True)

    # Commit the DDL (and its ACCESS EXCLUSIVE lock), then validate the key on its own.
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        bind.exec_driver_sql(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
        try:
            bind.exec_driver_sql(f"ALTER TABLE radios VALIDATE CONSTRAINT {LAST_SITE_FK}")
        finally:
            bind.exec_driver_sql("RESET lock_timeout")


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_index("ix_radio_sightings_batch", table_name="radio_sightings")
    op.drop_index("ix_radio_sightings_site_last", table_name="radio_sightings")
    op.drop_index("ix_radio_sightings_radio_last", table_name="radio_sightings")
    op.drop_index("uq_radio_sightings_rolling", table_name="radio_sightings")
    op.drop_table("radio_sightings")
    op.execute(f"ALTER TABLE radios DROP CONSTRAINT IF EXISTS {LAST_SITE_FK}")
    op.drop_column("radios", "last_tgid")
    op.drop_column("radios", "last_site_id")
