"""Per-system transcription settings, a per-system default audio profile, and "AM airband".

Until conventional channels arrived every call came off one P25 system, and one prompt for
every transcription job was the right shape.  An airband or analog FM system is not that
system: biasing a tower frequency toward fire-ground talkgroup names and the unit roster
only costs accuracy.  So ``systems`` gains:

``stt_prompt_lead``
    Text, NULL.  Replaces "public safety radio traffic" in the prompt's lead sentence.
``stt_vocabulary``
    Text, NULL.  The system's own extra terms, comma- or newline-separated.
``stt_global_vocabulary``
    Boolean NOT NULL DEFAULT true.  Whether the archive-wide vocabulary (every system's
    talkgroups, the unit roster, radio aliases, ``STT_PLACES``, ``STT_PROMPT_EXTRA``) is
    mixed into this system's prompt.  True is today's behaviour.
``stt_hotwords``
    Text, NULL.  Terms sent as ``hotwords`` to a backend whose ``use_hotwords`` is on.
``default_audio_profile_id``
    ``FK audio_profiles ON DELETE SET NULL``.  The profile a call gets when its talkgroup
    names none.

Every new column is nullable or has a constant default, so on PostgreSQL 11+ each
``ADD COLUMN`` is a catalogue-only change: no rewrite and no backfill, and every existing
system reads "nothing set", which the worker treats exactly as before.  ``systems`` holds a
handful of rows, so the foreign key is added and validated in one step.

One builtin audio profile is inserted (``ON CONFLICT (name) DO NOTHING``, the same as the
three in ``a1c7d90f4e62``): "AM airband".  It is not assigned to anything.

Downgrade drops the columns; the profile row stays, as an operator may have assigned it.

Revision ID: 30098a9434be
Revises: 2e36ef4d9073
Create Date: 2026-11-19
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "30098a9434be"
down_revision: str | None = "2e36ef4d9073"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

#: Frozen copy of the builtin as it shipped with this revision; the module's own copy
#: (:data:`app.audioproc.profiles.BUILTIN_PROFILES`) may move on.
AM_AIRBAND = (
    "AM airband",
    (
        "AM voice with carrier hiss behind it: the 300-3000 Hz voice band, a denoise "
        "aimed at broadband hiss, then a gentle gate so the hiss between transmissions "
        "is turned down rather than chopped."
    ),
    [
        {"kind": "highpass", "params": {"f": 300.0}},
        {"kind": "lowpass", "params": {"f": 3000.0}},
        {"kind": "afftdn", "params": {"nf": -30.0, "nr": 15.0}},
        {
            "kind": "agate",
            "params": {"threshold": -45.0, "ratio": 2.0, "attack": 5.0, "release": 300.0},
        },
    ],
)


def upgrade() -> None:
    op.add_column("systems", sa.Column("stt_prompt_lead", sa.Text(), nullable=True))
    op.add_column("systems", sa.Column("stt_vocabulary", sa.Text(), nullable=True))
    op.add_column(
        "systems",
        sa.Column(
            "stt_global_vocabulary", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
    )
    op.add_column("systems", sa.Column("stt_hotwords", sa.Text(), nullable=True))
    op.add_column("systems", sa.Column("default_audio_profile_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_systems_default_audio_profile_id",
        "systems",
        "audio_profiles",
        ["default_audio_profile_id"],
        ["id"],
        ondelete="SET NULL",
    )

    name, description, chain = AM_AIRBAND
    op.get_bind().execute(
        sa.text(
            "INSERT INTO audio_profiles (name, description, chain, builtin) "
            "VALUES (:name, :description, CAST(:chain AS jsonb), true) "
            "ON CONFLICT (name) DO NOTHING"
        ),
        {"name": name, "description": description, "chain": json.dumps(chain)},
    )


def downgrade() -> None:
    op.drop_constraint("fk_systems_default_audio_profile_id", "systems", type_="foreignkey")
    op.drop_column("systems", "default_audio_profile_id")
    op.drop_column("systems", "stt_hotwords")
    op.drop_column("systems", "stt_global_vocabulary")
    op.drop_column("systems", "stt_vocabulary")
    op.drop_column("systems", "stt_prompt_lead")
