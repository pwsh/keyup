"""Give back the transcription jobs an STT outage failed for good.

The sibling of the other repairs (:mod:`app.repair_self_duplicates` and friends): an operator
command, run by hand, that cleans up rows a since-fixed bug wrote.

What happened
-------------
The router decided "this recording, not the server" when every backend that tried had
*reached* its server and any of them had succeeded on another call in the last ten
minutes.  On 2026-12-04, for about half an hour, one backend answered HTTP 500 to most
requests and 200 to a few.  The stray successes kept the test true, so each job's three
HTTP-500 attempts ended in ``RequestFailedEverywhereError`` and the job was parked with
``parked_reason`` NULL — where :func:`app.stt.worker.unpark_backend_outage` never looks.
297 jobs stayed ``failed`` after the server recovered.

The router now treats 5xx, give-ups after retries and connection errors as outage-class
and wants two healthy witnesses (:meth:`app.stt.router.BackendRouter._request_specific`).
This module exists only for the rows written before that.

The repair
----------
:func:`requeue_outage_failures` selects ``failed`` jobs with no ``parked_reason`` whose
``last_error`` is a ``RequestFailedEverywhereError`` naming **only** outage-class causes
(:func:`outage_only`) — and jobs parked as ``outage_requeue_cap`` whose last error was an
outage too (a partial outage that outlasted the automatic requeues) — and requeues them
through :func:`app.stt.worker.requeue_failed` —
the function ``POST /api/admin/jobs/requeue`` calls, with the same arguments: the job ids,
no reason filter, the error cleared, the attempts reset.  A job whose error mentions
anything else (a timeout, a 4xx bad request) is left alone: some backend may well have
been right about the file.

Committed every ``batch`` jobs.  Idempotent: a requeued job is no longer ``failed``.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app import activity
from app.models import TranscriptionJob
from app.stt.worker import AUTO_REQUEUE_PREFIX, PARKED_OUTAGE_REQUEUE_CAP

log = logging.getLogger("app.repair_outage_failures")

__all__ = ["DEFAULT_BATCH_SIZE", "SAMPLE_SIZE", "outage_only", "requeue_outage_failures"]

DEFAULT_BATCH_SIZE = 500

#: how many job and call ids the report lists
SAMPLE_SIZE = 10

#: what :meth:`app.stt.worker.SttWorker.fail` stored for the router's "the recording" verdict
_PREFIX = "RequestFailedEverywhereError:"

#: …and the sentence before the per-backend details (:meth:`BackendRouter.transcribe`)
_DETAIL_MARK = "while serving others: "

#: One backend's failure that is about the server, never the file: a give-up after retries
#: (only 5xx answers and transport errors are retried), a 5xx, an access or rate-limit 4xx,
#: a connection that was refused, dropped or never resolved.
_OUTAGE = re.compile(
    r"giving up after \d+ attempt"
    r"|\bHTTP (?:5\d\d|401|403|407|408|429)\b"
    r"|connection (?:refused|reset|aborted)"
    r"|all connection attempts failed"
    r"|name or service not known"
    r"|server disconnected"
    r"|service unavailable"
    r"|server unavailable",
    re.IGNORECASE,
)

#: A failure that may be a verdict on the file, which disqualifies the whole row.
_NOT_OUTAGE = re.compile(r"no answer within|\bHTTP 4\d\d\b", re.IGNORECASE)


def _part_is_outage(part: str) -> bool:
    if not _OUTAGE.search(part):
        return False
    # "HTTP 4xx" is a verdict unless it is one of the outage codes
    return all(_OUTAGE.match(part, match.start()) for match in _NOT_OUTAGE.finditer(part))


#: …and what it stored for an outage, the error a job parked at the requeue cap carries
_OUTAGE_PREFIX = "NoBackendAvailableError:"
_LAST_ERROR_MARK = "last error: "
_BUSY = "NoBackendAvailableError: all backends busy"


def outage_only(last_error: str | None) -> bool:
    """Does this stored error name nothing but outage-class causes?

    Two shapes qualify.  The router's ``RequestFailedEverywhereError``, the one failure the
    old rule filed as the recording's fault: its detail is ``"<backend>: <error>"`` per
    backend, joined with ``"; "``, and every one of those has to read as an outage.  And
    the router's ``NoBackendAvailableError`` — what a job parked at the automatic-requeue cap
    carries — when its ``last error`` reads as an outage, or every slot was busy.  The
    unpark pass's ``(auto-requeued after outage)`` prefix is ignored.  A detail that cannot be
    read (truncated, an unexpected shape) does not qualify.
    """
    if not last_error:
        return False
    if last_error.startswith(AUTO_REQUEUE_PREFIX):
        last_error = last_error[len(AUTO_REQUEUE_PREFIX) :]
    if last_error.startswith(_BUSY):
        return True
    if last_error.startswith(_OUTAGE_PREFIX):
        _, mark, detail = last_error.partition(_LAST_ERROR_MARK)
        return bool(mark) and bool(detail.strip()) and _part_is_outage(detail)
    if not last_error.startswith(_PREFIX):
        return False
    _, mark, detail = last_error.partition(_DETAIL_MARK)
    if not mark or not detail.strip():
        return False
    parts = [p for p in detail.split("; ") if p.strip()]
    return bool(parts) and all(_part_is_outage(p) for p in parts)


def _candidates(session: Session) -> list[tuple[int, int, Any]]:
    """``(job id, call id, finished_at)`` of every row :func:`outage_only` accepts."""
    rows = session.execute(
        select(
            TranscriptionJob.id,
            TranscriptionJob.call_id,
            TranscriptionJob.finished_at,
            TranscriptionJob.last_error,
        )
        .where(
            TranscriptionJob.status == "failed",
            # NULL: filed as the recording's fault; the cap: requeued automatically as often
            # as it may be and parked for good.  ``backend_unavailable`` is the unpark pass's.
            or_(
                TranscriptionJob.parked_reason.is_(None),
                TranscriptionJob.parked_reason == PARKED_OUTAGE_REQUEUE_CAP,
            ),
            or_(
                TranscriptionJob.last_error.like(f"{_PREFIX}%"),
                TranscriptionJob.last_error.like(f"%{_OUTAGE_PREFIX}%"),
            ),
        )
        .order_by(TranscriptionJob.id)
    ).all()
    return [(r.id, r.call_id, r.finished_at) for r in rows if outage_only(r.last_error)]


def requeue_outage_failures(
    session: Session, *, dry_run: bool = True, batch: int = DEFAULT_BATCH_SIZE
) -> dict[str, Any]:
    """Select the outage-only failures and, unless ``dry_run``, requeue them."""
    from app.stt.worker import requeue_failed  # noqa: PLC0415

    picked = _candidates(session)
    finished = [f for _, _, f in picked if f is not None]
    report: dict[str, Any] = {
        "dry_run": dry_run,
        "selected": len(picked),
        "sample_job_ids": [job_id for job_id, _, _ in picked[:SAMPLE_SIZE]],
        "sample_call_ids": [call_id for _, call_id, _ in picked[:SAMPLE_SIZE]],
        "first_finished_at": min(finished).isoformat() if finished else None,
        "last_finished_at": max(finished).isoformat() if finished else None,
        "requeued": 0,
        "commits": 0,
    }
    if dry_run:
        session.rollback()
        return report

    ids = [job_id for job_id, _, _ in picked]
    step = max(1, int(batch))
    for start in range(0, len(ids), step):
        # The admin route's call, with its arguments: these ids, error cleared, attempts reset.
        report["requeued"] += requeue_failed(session, job_ids=ids[start : start + step])
        session.commit()
        report["commits"] += 1
    if report["requeued"]:
        activity.record(
            session,
            source="transcribe",
            level="info",
            kind="transcribe.requeued_outage_failures",
            message=(
                f"{report['requeued']} transcription jobs an STT outage had failed for good "
                "were requeued (requeue-outage-failures)"
            ),
            meta={k: v for k, v in report.items() if k != "dry_run"},
        )
        session.commit()
        report["commits"] += 1
    log.info("requeue-outage-failures: selected %s, requeued %s", report["selected"], report["requeued"])
    return report
