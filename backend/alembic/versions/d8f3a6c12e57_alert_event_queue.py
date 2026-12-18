"""``alert_events`` and the delivery state on ``notifications``: alerts that survive a restart

docs/ARCHITECTURE.md §3.4.

The alert rules were driven by ``NOTIFY`` alone: an event announced while the worker was
restarting, or while its LISTEN connection was down, was evaluated by nobody, and a delivery
that failed was tried once.  ``alert_events`` is a small queue written in the transaction that
raises the event and emptied by the evaluator; ``notifications`` gains the two columns that
make a failed delivery retryable.

Additive, and quick on any size of archive: one empty table, two columns that are catalog-only
on PostgreSQL 11 and later, and a partial index that starts empty.  The queue starts empty
too, so nothing that happened before the upgrade is ever alerted on.

Revision ID: d8f3a6c12e57
Revises: b7d2e4f19a60
Create Date: 2026-12-18
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d8f3a6c12e57"
down_revision: str | None = "b7d2e4f19a60"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "alert_events",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("event", sa.Text(), nullable=False),
        sa.Column("call_id", sa.BigInteger(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
    )
    op.add_column(
        "notifications", sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("1"))
    )
    op.add_column("notifications", sa.Column("next_at", TZ, nullable=True))
    op.create_index(
        "ix_notifications_next_at", "notifications", ["next_at"], postgresql_where=sa.text("next_at IS NOT NULL")
    )


def downgrade() -> None:
    op.drop_index("ix_notifications_next_at", table_name="notifications")
    op.drop_column("notifications", "next_at")
    op.drop_column("notifications", "attempts")
    op.drop_table("alert_events")
