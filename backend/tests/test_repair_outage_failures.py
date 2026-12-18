"""``keyup requeue-outage-failures``: the jobs an STT outage failed for good, given back."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import Call, System, Talkgroup, TranscriptionJob
from app.repair_outage_failures import outage_only, requeue_outage_failures
from tests.conftest import requires_db

#: the shape 297 production rows carry (backend name made up)
OUTAGE_ERROR = (
    "RequestFailedEverywhereError: every STT backend that tried failed on this recording while "
    "serving others: gpu0: gpu0: giving up after 3 attempt(s): HTTP 500 from gpu0: Internal "
    "Server Error"
)
TIMEOUT_ERROR = (
    "RequestFailedEverywhereError: every STT backend that tried failed on this recording while "
    "serving others: gpu0: gpu0: no answer within 110s: timed out; gpu1: gpu1: no answer within "
    "110s: timed out"
)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (OUTAGE_ERROR, True),
        (
            "RequestFailedEverywhereError: every STT backend that tried failed on this recording "
            "while serving others: a: a: giving up after 3 attempt(s): HTTP 503 from a: busy; "
            "b: b: giving up after 3 attempt(s): [Errno 111] Connection refused",
            True,
        ),
        ("RequestFailedEverywhereError: every STT backend that tried failed on this recording "
         "while serving others: a: HTTP 429 from a: slow down", True),
        (TIMEOUT_ERROR, False),
        # one outage, one verdict on the file: not *only* outage-class
        (
            "RequestFailedEverywhereError: every STT backend that tried failed on this recording "
            "while serving others: a: a: giving up after 3 attempt(s): HTTP 500 from a: x; "
            "b: HTTP 422 from b: could not decode",
            False,
        ),
        ("RequestFailedEverywhereError: every STT backend that tried failed on this recording "
         "while serving others: a: HTTP 422 from a: bad audio", False),
        ("RuntimeError: ffmpeg: invalid data found", False),
        ("NoBackendAvailableError: every STT backend failed; last error: x", False),
        (
            "NoBackendAvailableError: every STT backend failed; last error: gpu0: giving up "
            "after 3 attempt(s): HTTP 500 from gpu0: Internal Server Error",
            True,
        ),
        ("NoBackendAvailableError: all backends busy for 300s", True),
        (
            "(auto-requeued after outage) NoBackendAvailableError: every STT backend failed; "
            "last error: gpu0: [Errno 111] Connection refused",
            True,
        ),
        (
            "NoBackendAvailableError: every STT backend failed; last error: gpu0: no answer "
            "within 110s: timed out",
            False,
        ),
        (None, False),
        ("", False),
    ],
)
def test_outage_only_reads_the_stored_error(error, expected) -> None:  # noqa: ANN001
    assert outage_only(error) is expected


def _failed(session, *, error: str, tgid: int = 1101, parked_reason: str | None = None):  # noqa: ANN001, ANN202
    system = session.execute(select(System).where(System.name == "Example System")).scalar_one_or_none()
    if system is None:
        system = System(name="Example System", protocol="P25 Phase 1")
        session.add(system)
        session.flush()
    talkgroup = session.execute(
        select(Talkgroup).where(Talkgroup.system_id == system.id, Talkgroup.tgid == tgid)
    ).scalar_one_or_none()
    if talkgroup is None:
        talkgroup = Talkgroup(system_id=system.id, tgid=tgid, alias="EC EVENT 6")
        session.add(talkgroup)
        session.flush()
    started = datetime.now(UTC) - timedelta(days=5)
    call = Call(
        system_id=system.id,
        talkgroup_id=talkgroup.id,
        talkgroup_ids=[tgid],
        recorded_at=started,
        started_at=started,
        started_local=started.replace(tzinfo=None),
        ended_at=started + timedelta(seconds=3),
        duration_s=Decimal("3.0"),
        file_path=f"20260829/x/{tgid}-{len(error)}-{parked_reason}.mp3",
        file_name="x.mp3",
        transcript_status="failed",
    )
    session.add(call)
    session.flush()
    job = TranscriptionJob(
        call_id=call.id,
        status="failed",
        attempts=3,
        max_attempts=3,
        last_error=error,
        parked_reason=parked_reason,
        finished_at=started,
    )
    session.add(job)
    session.commit()
    return call, job


@requires_db
def test_the_dry_run_counts_and_changes_nothing(session) -> None:  # noqa: ANN001
    outage_call, outage = _failed(session, error=OUTAGE_ERROR)
    _failed(session, error=TIMEOUT_ERROR, tgid=1102)
    _failed(session, error=OUTAGE_ERROR, tgid=1103, parked_reason="backend_unavailable")

    report = requeue_outage_failures(session, dry_run=True)

    assert (report["selected"], report["requeued"], report["dry_run"]) == (1, 0, True)
    assert report["sample_job_ids"] == [outage.id]
    assert report["sample_call_ids"] == [outage_call.id]
    session.expire_all()
    assert session.get(TranscriptionJob, outage.id).status == "failed"


@requires_db
def test_apply_requeues_them_the_way_the_admin_route_does(session) -> None:  # noqa: ANN001
    outage_call, outage = _failed(session, error=OUTAGE_ERROR)
    timeout_call, timeout = _failed(session, error=TIMEOUT_ERROR, tgid=1102)

    report = requeue_outage_failures(session, dry_run=False)

    assert (report["selected"], report["requeued"]) == (1, 1)
    session.expire_all()
    row = session.get(TranscriptionJob, outage.id)
    assert (row.status, row.attempts, row.last_error, row.parked_reason) == ("queued", 0, None, None)
    assert session.get(Call, outage_call.id).transcript_status == "queued"
    assert session.get(TranscriptionJob, timeout.id).status == "failed"
    assert session.get(Call, timeout_call.id).transcript_status == "failed"
    # idempotent: nothing left to move
    assert requeue_outage_failures(session, dry_run=False)["selected"] == 0


@requires_db
def test_the_cli_is_a_dry_run_unless_told_to_apply(session) -> None:  # noqa: ANN001
    from typer.testing import CliRunner

    from app.cli import app

    _, outage = _failed(session, error=OUTAGE_ERROR)

    dry = CliRunner().invoke(app, ["requeue-outage-failures"])
    assert dry.exit_code == 0, dry.output
    body = json.loads(dry.stdout)
    assert (body["dry_run"], body["selected"], body["requeued"]) == (True, 1, 0)
    session.expire_all()
    assert session.get(TranscriptionJob, outage.id).status == "failed"

    applied = CliRunner().invoke(app, ["requeue-outage-failures", "--apply"])
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.stdout)["requeued"] == 1
    session.expire_all()
    assert session.get(TranscriptionJob, outage.id).status == "queued"


@requires_db
def test_jobs_parked_at_the_outage_requeue_cap_are_selected_when_only_outages_parked_them(session) -> None:  # noqa: ANN001
    """A partial outage longer than the automatic requeues parks jobs as
    ``outage_requeue_cap``, which nothing requeues by itself."""
    capped_call, capped = _failed(
        session,
        error=(
            "NoBackendAvailableError: every STT backend failed; last error: gpu0: giving up "
            "after 3 attempt(s): HTTP 500 from gpu0: Internal Server Error"
        ),
        parked_reason="outage_requeue_cap",
    )
    _failed(
        session,
        tgid=1104,
        error="NoBackendAvailableError: every STT backend failed; last error: gpu0: no answer within 110s",
        parked_reason="outage_requeue_cap",
    )
    # the automatic pass's own business, not this command's
    _failed(session, tgid=1105, error=OUTAGE_ERROR, parked_reason="backend_unavailable")

    report = requeue_outage_failures(session, dry_run=False)

    assert (report["selected"], report["requeued"]) == (1, 1)
    session.expire_all()
    assert session.get(TranscriptionJob, capped.id).status == "queued"
    assert session.get(Call, capped_call.id).transcript_status == "queued"
