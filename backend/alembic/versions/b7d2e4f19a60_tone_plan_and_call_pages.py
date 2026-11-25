"""the tone plan, the pages matched against it, and the ``page`` alert kind

``tone_plan_entries``
    one line per department (or all-call tone): which tones mean who was paged — an
    ordered two-tone pair, an unordered warble pair or one long tone — with a tolerance,
    an optional system/talkgroup scope and a role (``department`` / ``general``).
``call_pages``
    one row per page heard in a call, written by the audio pass right after tone
    detection and by ``keyup pages rematch``.  ``entry_id`` NULL is a pair nobody has named
    yet; ``event_id`` groups the copies of one page heard on two channels.

``alert_kind`` gains ``page`` (fired on ``call.paged``).  It is added **first**, in an
``autocommit_block`` (PostgreSQL cannot use an enum value inside the transaction that added
it), so a failure later in the migration cannot leave it half-done in the other order.  It
stays on downgrade, since there is no ``DROP VALUE``; the rules that use it are deleted
instead.

Locks.  Both tables are new, but their foreign keys are not free: creating a key takes a
``SHARE ROW EXCLUSIVE`` lock on the table it references — ``systems`` and ``talkgroups`` for
``tone_plan_entries``, ``calls`` for ``call_pages`` (and ``tone_plan_entries``) — held until
the migration commits.  That lock blocks writes to ``calls`` (ingest) while it is held, which
is only an instant on an empty new table, but *waiting* for it behind a long transaction
would stall ingest for as long as the wait lasts.  So every step runs under
``lock_timeout = '5s'``: a busy archive fails the deploy quickly and cleanly instead.

Re-runnable after such a failure: the enum value is ``IF NOT EXISTS``, the DDL transaction
rolls back as a whole, and every table and index is created ``IF NOT EXISTS`` besides.
Nothing is backfilled here — ``keyup pages rematch`` fills ``call_pages`` from the tones
already stored in ``calls.audio_meta``.

Revision ID: b7d2e4f19a60
Revises: c4e8a1d2b7f6
Create Date: 2026-11-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b7d2e4f19a60"
down_revision: str | None = "c4e8a1d2b7f6"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

LOCK_TIMEOUT = "5s"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        bind.exec_driver_sql(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
        try:
            bind.exec_driver_sql("ALTER TYPE alert_kind ADD VALUE IF NOT EXISTS 'page'")
        finally:
            bind.exec_driver_sql("RESET lock_timeout")
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.create_table(
        "tone_plan_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False, server_default=sa.text("'two_tone'")),
        sa.Column("a_hz", sa.Float(), nullable=False),
        sa.Column("b_hz", sa.Float(), nullable=True),
        sa.Column("tolerance_hz", sa.Float(), nullable=False, server_default=sa.text("15")),
        sa.Column(
            "system_id", sa.Integer(), sa.ForeignKey("systems.id", ondelete="CASCADE"), nullable=True
        ),
        sa.Column(
            "talkgroup_id",
            sa.Integer(),
            sa.ForeignKey("talkgroups.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("role", sa.Text(), nullable=False, server_default=sa.text("'department'")),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False, server_default=sa.text("'manual'")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("kind IN ('two_tone', 'warble', 'single')", name="ck_tone_plan_kind"),
        sa.CheckConstraint("role IN ('department', 'general')", name="ck_tone_plan_role"),
        sa.CheckConstraint("source IN ('manual', 'suggested')", name="ck_tone_plan_source"),
        sa.CheckConstraint("(kind = 'single') = (b_hz IS NULL)", name="ck_tone_plan_b_hz"),
        sa.CheckConstraint("tolerance_hz > 0", name="ck_tone_plan_tolerance"),
        if_not_exists=True,
    )
    op.create_table(
        "call_pages",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "call_id",
            sa.BigInteger(),
            sa.ForeignKey("calls.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "entry_id",
            sa.Integer(),
            sa.ForeignKey("tone_plan_entries.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("seq", sa.SmallInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("start_s", sa.Float(), nullable=False),
        sa.Column("end_s", sa.Float(), nullable=False),
        sa.Column("a_hz", sa.Float(), nullable=False),
        sa.Column("b_hz", sa.Float(), nullable=True),
        sa.Column("page_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("system_id", sa.Integer(), nullable=True),
        sa.Column("talkgroup_id", sa.Integer(), nullable=True),
        sa.Column("event_id", sa.BigInteger(), nullable=False),
        sa.Column("is_test", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("call_id", "seq", name="uq_call_pages_call_seq"),
        if_not_exists=True,
    )
    op.create_index("ix_call_pages_entry_call", "call_pages", ["entry_id", "call_id"], if_not_exists=True)
    op.create_index("ix_call_pages_page_at", "call_pages", [sa.text("page_at DESC")], if_not_exists=True)
    op.create_index("ix_call_pages_event", "call_pages", ["event_id"], if_not_exists=True)
    op.create_index(
        "ix_call_pages_unmatched",
        "call_pages",
        [sa.text("page_at DESC")],
        postgresql_where=sa.text("entry_id IS NULL"),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.execute("DELETE FROM alert_rules WHERE kind = 'page'")
    op.drop_table("call_pages", if_exists=True)
    op.drop_table("tone_plan_entries", if_exists=True)
