"""radio inference: alias prefix rules and the suggestion columns on radios (P4)

Two things:

``alias_prefix_rules``
    one row per "an alias starting with this prefix belongs to that agency / is that kind
    of radio" rule: ``system_id`` (NULL = every system; ``FK systems ON DELETE CASCADE``),
    ``prefix``, ``agency_code`` (``FK agencies ON DELETE CASCADE``: a rule naming an agency
    that is gone suggests nothing), ``kind`` (``console | portable | mobile`` or NULL),
    ``notes``, ``created_by``, ``created_at``.  A CHECK wants at least one of agency and
    kind; a unique index on ``(COALESCE(system_id, 0), lower(prefix))`` keeps one rule per
    prefix and scope.  The rules are deployment data (the operator's own table, entered in
    Admin -> Radios); the table is created empty.
``radios.agency_suggested`` / ``kind_suggested`` / ``home_system_suggested`` / ``suggestion_meta``
    what :mod:`app.services.radio_inference` *suggests* for a radio — never written into
    ``agency_code``, ``kind`` or ``home_system_id`` until an admin accepts it — and why
    (``suggestion_meta`` JSONB: per field the rule id, evidence and confidence, plus the
    ``rejected`` list).  ``agency_suggested`` is ``FK agencies ON DELETE SET NULL``.

On an existing database: one empty table is created, and four nullable columns with no
default are added to ``radios`` — a catalogue-only change, no rewrite, no backfill; every
radio reads NULL (no suggestion) until the inference first runs.  ``calls`` is not touched.

Locks.  The DDL transaction sets ``lock_timeout = '2s'``: ``ADD COLUMN`` takes a brief
ACCESS EXCLUSIVE lock on ``radios``; the new foreign keys take SHARE ROW EXCLUSIVE on
``radios``, ``agencies`` and ``systems`` for the length of this (millisecond) transaction.
The ``radios.agency_suggested`` key is added ``NOT VALID`` and validated afterwards in a
transaction of its own (SHARE UPDATE EXCLUSIVE on ``radios``: ingest keeps reading and
writing), which scans ``radios`` once — every value is NULL at that point.  On a lock
timeout the migration fails cleanly and can be re-run: every step is ``IF NOT EXISTS`` or
checks the catalogue first.

Downgrade drops the constraint, the four columns and the table (with every rule in it).

Revision ID: 2e36ef4d9073
Revises: f8d50b26d3ec
Create Date: 2026-11-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "2e36ef4d9073"
down_revision: str | None = "f8d50b26d3ec"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

LOCK_TIMEOUT = "2s"
AGENCY_SUGGESTED_FK = "fk_radios_agency_suggested_agencies"


def _constraint_exists(bind: sa.engine.Connection, name: str) -> bool:
    return bool(
        bind.execute(
            sa.text("SELECT 1 FROM pg_constraint WHERE conname = :name AND conrelid = 'radios'::regclass"),
            {"name": name},
        ).scalar()
    )


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.create_table(
        "alias_prefix_rules",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("system_id", sa.Integer(), nullable=True),
        sa.Column("prefix", sa.Text(), nullable=False),
        sa.Column("agency_code", sa.Text(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["system_id"], ["systems.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["agency_code"], ["agencies.code"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "kind IS NULL OR kind IN ('console', 'portable', 'mobile')", name="ck_alias_prefix_rules_kind"
        ),
        sa.CheckConstraint(
            "agency_code IS NOT NULL OR kind IS NOT NULL", name="ck_alias_prefix_rules_suggests"
        ),
        sa.CheckConstraint("length(btrim(prefix)) > 0", name="ck_alias_prefix_rules_prefix"),
        sa.PrimaryKeyConstraint("id"),
        if_not_exists=True,
    )
    op.create_index(
        "uq_alias_prefix_rules_scope_prefix",
        "alias_prefix_rules",
        [sa.text("COALESCE(system_id, 0)"), sa.text("lower(prefix)")],
        unique=True,
        if_not_exists=True,
    )

    op.add_column("radios", sa.Column("agency_suggested", sa.Text(), nullable=True), if_not_exists=True)
    op.add_column("radios", sa.Column("kind_suggested", sa.Text(), nullable=True), if_not_exists=True)
    op.add_column(
        "radios", sa.Column("home_system_suggested", sa.Integer(), nullable=True), if_not_exists=True
    )
    op.add_column(
        "radios",
        sa.Column("suggestion_meta", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        if_not_exists=True,
    )
    if not _constraint_exists(op.get_bind(), AGENCY_SUGGESTED_FK):
        op.execute(
            f"ALTER TABLE radios ADD CONSTRAINT {AGENCY_SUGGESTED_FK} FOREIGN KEY (agency_suggested) "
            "REFERENCES agencies (code) ON DELETE SET NULL NOT VALID"
        )

    # Commit the DDL (and its ACCESS EXCLUSIVE lock), then validate the key on its own.
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        bind.exec_driver_sql(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
        try:
            bind.exec_driver_sql(f"ALTER TABLE radios VALIDATE CONSTRAINT {AGENCY_SUGGESTED_FK}")
        finally:
            bind.exec_driver_sql("RESET lock_timeout")


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.execute(f"ALTER TABLE radios DROP CONSTRAINT IF EXISTS {AGENCY_SUGGESTED_FK}")
    op.drop_column("radios", "suggestion_meta")
    op.drop_column("radios", "home_system_suggested")
    op.drop_column("radios", "kind_suggested")
    op.drop_column("radios", "agency_suggested")
    op.drop_index("uq_alias_prefix_rules_scope_prefix", table_name="alias_prefix_rules")
    op.drop_table("alias_prefix_rules")
