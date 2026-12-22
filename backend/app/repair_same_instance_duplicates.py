"""Free the calls reconciliation hid behind another transmission from the same recorder.

The fourth of the duplicate repairs, and the same machinery as
:mod:`app.repair_fragment_duplicates` with a different question about which rows to ask.

What happened
-------------
:func:`app.ingest.reconcile.matches` keyed on talkgroup (or frequency) and time alone.  Two
real key-ups close together on one talkgroup, recorded by the *same* receiver on the same
site, were ruled one transmission, and the loser was hidden behind ``duplicate_of`` with
its transcription cancelled.  One receiver hears each transmission once, so such a pair can
never be a second receiver's copy: on production all 283 duplicate pairs of one 30-day
window had the same ``source_instance`` on both sides, 79 of them did not even overlap in
time, and 65 hid an encrypted metadata-only call behind a 0.144 s clear blip.  The same
rules also matched a clear call with an encrypted one, and the loose ``short-call`` and
``fragment inside`` rungs matched across two traffic frequencies at one site.

``matches`` now refuses all three (docs/RECONCILIATION.md §1).  This module is for the rows
ruled before that.

The repair
----------
:func:`unmerge_same_instance` selects the duplicates whose pair touches one of the new
refusals — the same non-null ``source_instance`` and site with different bytes, ``encrypted``
flags that disagree, or two known frequencies at the same known site under a stored
``short-call`` / ``fragment inside`` ruling — over the archive's whole history by default, and hands them to
:func:`app.repair_fragment_duplicates.repair_fragment_duplicates`, which re-judges each with
the fixed rules and frees only the ones they refuse:

* ``duplicate_of`` cleared, ``reconcile_reason`` replaced by a
  ``repair:same-instance-duplicate`` record keeping the old ruling under ``previous``;
* offered to reconciliation again against its other neighbours (a second receiver's copy
  of it is still a copy);
* back in its conversation (whose ``call_count`` that keeps honest), its transcription
  queued in the backlog band when the audio is present and the call is not encrypted —
  otherwise left ``skipped`` as a fresh audio-less or encrypted call would be — and an
  audio pass when it never had one;
* the export ledger released only inside the live export window, never published from
  history.

Nothing announces a historical call: no ``call.new``, no webhook.  ``call.updated`` goes out
only for a row that started within the last day, which an open page may be showing; and the
requeued transcription of an older one finishes quietly
(:func:`app.stt.worker.quiet_completion`), so neither the webhooks nor the alert rules
hear about weeks-old traffic.

The directory's ``call_count`` columns (talkgroups, radios, patches) are left as they are:
reconciliation never decremented them for a loser, and whether a loser was counted when it
was stored is not recorded on the row.

Committed every ``batch`` pairs, resumable and idempotent: a freed row is no longer a
duplicate, and a re-matched one carries a ruling the fixed rules made.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.config import Settings
from app.ingest.reconcile import Interval, same_recording
from app.models import Call
from app.repair_fragment_duplicates import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_REQUEUE_PRIORITY,
    FragmentRepairReport,
    Progress,
    Selection,
    repair_fragment_duplicates,
)

__all__ = [
    "DEFAULT_BATCH_SIZE",
    "LOOSE_RULES",
    "REPAIR_RULE",
    "SAME_INSTANCE_SELECTION",
    "unmerge_same_instance",
]

#: The ``reconcile_reason.rule`` a freed row carries.  The ``repair:`` prefix is what makes
#: its requeued transcription finish quietly (:func:`app.stt.worker.quiet_completion`).
REPAIR_RULE = "repair:same-instance-duplicate"

#: The rungs that match on so little that a frequency disagreement refuses them.
LOOSE_RULES = ("short-call", "fragment inside")


def _same_recorder(dup: Any, target: Any) -> Any:
    """Wider than the rule: an encrypted call sent twice is selected and :func:`_reasons` drops it."""
    return and_(
        dup.source_instance.isnot(None),
        dup.source_instance == target.source_instance,
        dup.site_id.isnot(None),
        dup.site_id == target.site_id,
        or_(dup.sha256.is_(None), target.sha256.is_(None), dup.sha256 != target.sha256),
    )


def _encryption_differs(dup: Any, target: Any) -> Any:
    return and_(dup.encrypted.isnot(None), target.encrypted.isnot(None), dup.encrypted != target.encrypted)


def _frequency_differs(dup: Any, target: Any) -> Any:
    """Two frequencies at one site; across sites a call is on a different channel at each."""
    return and_(
        dup.frequency_hz.isnot(None),
        target.frequency_hz.isnot(None),
        dup.frequency_hz != target.frequency_hz,
        dup.site_id.isnot(None),
        dup.site_id == target.site_id,
        Call.reconcile_reason["match"]["rule"].astext.in_(LOOSE_RULES),
    )


def _where(target: Any) -> list[Any]:
    return [
        or_(
            _same_recorder(Call, target),
            _encryption_differs(Call, target),
            _frequency_differs(Call, target),
        )
    ]


def _reasons(dup: Call, target: Call | None) -> list[str]:
    """Which of the new refusals this pair touches, on the rows in hand."""
    if target is None:
        return []
    found = []
    if (
        dup.source_instance is not None
        and dup.source_instance == target.source_instance
        and dup.site_id is not None
        and dup.site_id == target.site_id
        and not same_recording(Interval.of(dup), Interval.of(target))
    ):
        found.append("same recorder")
    if dup.encrypted is not None and target.encrypted is not None and dup.encrypted != target.encrypted:
        found.append("encryption differs")
    rule = ((dup.reconcile_reason or {}).get("match") or {}).get("rule")
    if (
        dup.frequency_hz is not None
        and target.frequency_hz is not None
        and dup.frequency_hz != target.frequency_hz
        and dup.site_id is not None
        and dup.site_id == target.site_id
        and rule in LOOSE_RULES
    ):
        found.append("frequency differs")
    return found


def _label(dup: Call, target: Call | None) -> str:
    return " + ".join(_reasons(dup, target)) or "?"


SAME_INSTANCE_SELECTION = Selection(
    rule=REPAIR_RULE,
    note=(
        "ruled a duplicate of call {primary} on a rule the tightened check refuses: the same "
        "receiver on the same site recorded both with different bytes, one was encrypted and "
        "the other clear, or a short-call / fragment ruling joined two traffic frequencies "
        "at one site"
    ),
    name="unmerge-same-instance",
    where=_where,
    accepts=lambda dup, target: bool(_reasons(dup, target)),
    label=_label,
)


def unmerge_same_instance(
    session: Session,
    settings: Settings,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    dry_run: bool = True,
    batch: int = DEFAULT_BATCH_SIZE,
    requeue_priority: str = DEFAULT_REQUEUE_PRIORITY,
    progress: Progress | None = None,
) -> FragmentRepairReport:
    """Re-judge every duplicate the new refusals touch and free the ones they refuse.

    ``since``/``until`` bound the duplicate's ``started_at``; both ``None`` (the default) is
    the whole archive.  ``dry_run`` (the default) reads and counts and writes nothing.
    """
    return repair_fragment_duplicates(
        session,
        settings,
        since=since,
        until=until,
        dry_run=dry_run,
        batch=batch,
        requeue_priority=requeue_priority,
        progress=progress,
        selection=SAME_INSTANCE_SELECTION,
    )
