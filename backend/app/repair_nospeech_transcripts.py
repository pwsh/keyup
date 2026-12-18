"""Take back the transcripts Whisper made of calls the audio pass found silent.

The sibling of the other repairs: an operator command, run by hand, for rows a since-fixed
ordering bug wrote.

What happened
-------------
The only ordering between a call's audio pass and its transcription was a delayed
doorbell ring, which reaches idle threads only.  A thread that had just finished another
job claimed the new call at once, found no ``audio_meta`` yet, and sent the raw recording
to Whisper; when the audio pass then decided ``content = none`` (a mic key-up) or
``static``, it left the transcript standing.  Those are hallucinations — "Thank you." more
often than not — and they fed search, ``call.transcribed`` webhooks and keyword alerts.

The claim now waits for an open audio job (:data:`app.stt.worker.AUDIO_FIRST_MAX_WAIT`),
and the pass demotes what got through anyway
(:func:`app.audioproc.jobs.skip_transcription`).  This module exists for the rows written
before that.

The repair
----------
:func:`demote_nospeech_transcripts` selects calls whose ``audio_meta.content`` is ``none``
or ``static`` and whose ``transcript_status`` is ``done``, leaving out any whose primary
transcript a person wrote or corrected, and runs the same
:func:`~app.audioproc.jobs.skip_transcription` the audio pass runs: the call goes to
``skipped`` with no text, the transcript row keeps its text relabeled ``noise``, and a
``call.transcribed`` still waiting in the outbox is withdrawn.  No live event is sent.

Committed every ``batch`` calls.  Idempotent: a demoted call is no longer ``done``.
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from sqlalchemy import exists, or_, select
from sqlalchemy.orm import Session

from app import activity
from app.audio import NO_CONTENT
from app.db import lock_calls
from app.models import Call, Transcript

log = logging.getLogger("app.repair_nospeech_transcripts")

__all__ = ["DEFAULT_BATCH_SIZE", "SAMPLE_SIZE", "demote_nospeech_transcripts"]

DEFAULT_BATCH_SIZE = 500

#: how many call ids the report lists
SAMPLE_SIZE = 10


def _selection(cursor: int, batch: int):  # noqa: ANN202 - a Select of (Call.id, content)
    content = Call.audio_meta["content"].astext
    by_hand = exists().where(
        Transcript.call_id == Call.id,
        Transcript.is_primary.is_(True),
        or_(Transcript.edited_by_user.is_(True), Transcript.engine == "manual"),
    )
    return (
        select(Call.id, content.label("content"))
        .where(
            Call.id > cursor,
            content.in_(NO_CONTENT),
            Call.transcript_status == "done",
            ~by_hand,
        )
        .order_by(Call.id)
        .limit(batch)
    )


def demote_nospeech_transcripts(
    session: Session, *, dry_run: bool = True, batch: int = DEFAULT_BATCH_SIZE
) -> dict[str, Any]:
    """Select the silent calls that carry engine text and, unless ``dry_run``, demote them."""
    from app.audioproc.jobs import skip_transcription  # noqa: PLC0415 - imports numpy

    step = max(1, int(batch))
    by_content: Counter[str] = Counter()
    sample: list[int] = []
    report: dict[str, Any] = {
        "dry_run": dry_run,
        "selected": 0,
        "by_content": {},
        "sample_call_ids": sample,
        "demoted": 0,
        "jobs_cancelled": 0,
        "webhooks_withdrawn": 0,
        "commits": 0,
    }
    cursor = 0
    while True:
        rows = session.execute(_selection(cursor, step)).all()
        if not rows:
            break
        cursor = rows[-1].id
        report["selected"] += len(rows)
        for row in rows:
            by_content[row.content] += 1
            if len(sample) < SAMPLE_SIZE:
                sample.append(row.id)
        if dry_run:
            continue
        lock_calls(session, [row.id for row in rows])
        for row in rows:
            call = session.get(Call, row.id)
            if call is None:  # pragma: no cover - deleted underneath
                continue
            outcome = skip_transcription(session, call, row.content)
            report["demoted"] += int(outcome["demoted"])
            report["jobs_cancelled"] += outcome["cancelled_jobs"]
            report["webhooks_withdrawn"] += outcome["webhooks_withdrawn"]
        session.commit()
        report["commits"] += 1
    report["by_content"] = dict(sorted(by_content.items()))
    if dry_run:
        session.rollback()
        return report
    if report["demoted"]:
        activity.record(
            session,
            source="stt",
            level="info",
            kind="stt.nospeech_backfill",
            message=(
                f"{report['demoted']} transcripts of calls the audio pass found silent were "
                "demoted to skipped (demote-nospeech-transcripts)"
            ),
            meta={k: v for k, v in report.items() if k not in ("dry_run", "sample_call_ids")},
        )
        session.commit()
        report["commits"] += 1
    log.info("demote-nospeech-transcripts: selected %s, demoted %s", report["selected"], report["demoted"])
    return report
