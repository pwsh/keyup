"""per-system export destinations and a per-talkgroup Broadcastify slot

Five nullable text columns, no defaults, no backfill:

``systems.bcfy_api_key`` / ``systems.bcfy_system_id``
    a Broadcastify **Calls** account of the system's own.  Both set is a destination; one
    without the other is not, and the system then uses the global account exactly as
    before.  A *conventional* system is published to Calls only through one of these.
``systems.openmhz_short_name`` / ``systems.openmhz_api_key``
    the same for OpenMHz.
``talkgroups.bcfy_slot``
    the Broadcastify frequency-slot id a conventional channel is filed under (sent as
    ``tg`` in place of the channel number).

The two keys are stored the way the global ``broadcastify_api_key`` / ``openmhz_api_key``
runtime settings are, and like them are never returned by the API — only whether one is
set.  NULL everywhere means "no destination of its own": nothing changes for an existing
deployment, and no exporter is switched on by this migration.

On an existing database this is a catalogue-only change (``ADD COLUMN`` of a nullable
column with no default takes a brief ACCESS EXCLUSIVE lock on ``systems`` and
``talkgroups`` and rewrites nothing).  ``lock_timeout = '2s'`` makes a busy table fail the
migration cleanly; every step is ``IF NOT EXISTS`` so it can be re-run.

Downgrade drops the five columns (and with them any per-system credentials entered).

Revision ID: c4e8a1d2b7f6
Revises: 30098a9434be
Create Date: 2026-11-19
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c4e8a1d2b7f6"
down_revision: str | None = "30098a9434be"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

LOCK_TIMEOUT = "2s"

SYSTEM_COLUMNS = ("bcfy_api_key", "bcfy_system_id", "openmhz_short_name", "openmhz_api_key")


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    for name in SYSTEM_COLUMNS:
        op.add_column("systems", sa.Column(name, sa.Text(), nullable=True), if_not_exists=True)
    op.add_column("talkgroups", sa.Column("bcfy_slot", sa.Text(), nullable=True), if_not_exists=True)


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_column("talkgroups", "bcfy_slot")
    for name in reversed(SYSTEM_COLUMNS):
        op.drop_column("systems", name)
