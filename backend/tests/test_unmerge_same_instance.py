"""``keyup unmerge-same-instance`` — :mod:`app.repair_same_instance_duplicates`.

Reconciliation used to match two calls on talkgroup and time alone, so two key-ups close
together on one talkgroup, heard by the *same* receiver on the same site, were ruled one
transmission and one of them was hidden — 283 such pairs in 30 days of production, every
one same-instance.  It also hid encrypted calls behind clear blips, and matched short calls
across two traffic frequencies.  The repair frees the duplicates the fixed rules refuse.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import Call, TranscriptionJob, WebhookDelivery
from app.repair_same_instance_duplicates import REPAIR_RULE, unmerge_same_instance
from tests.conftest import requires_db
from tests.test_fragment_duplicates import _hidden, _trunkd
from tests.test_reconcile import BASE

pytestmark = requires_db

OLD = BASE - timedelta(days=90)  # history, far outside every live window


def _site(session, call: Call) -> int:  # noqa: ANN001
    from app.ingest.service import upsert_site

    return upsert_site(session, call.system_id, "Site A")


def _pair(session, *, dup_kwargs=None, primary_kwargs=None, start=OLD, gap: float = 1.0):  # noqa: ANN001, ANN202
    """Two recordings by one receiver on one site, the second hidden behind the first."""
    primary = _trunkd(session, start, 8.0, source_instance="rec-01", **{"sha256": "aa", **(primary_kwargs or {})})
    dup = _trunkd(
        session, start + timedelta(seconds=gap), 2.0, source_instance="rec-01", **{"sha256": "bb", **(dup_kwargs or {})}
    )
    site = _site(session, primary)
    primary.site_id = dup.site_id = site
    _hidden(session, primary, dup, rule="interval overlap")
    session.commit()
    return primary, dup


@pytest.fixture
def events(monkeypatch):  # noqa: ANN001, ANN201
    """Every bus event the repair and the reconciliation it calls put out."""
    import app.ingest.reconcile as reconcile_module
    import app.repair_fragment_duplicates as fragment_module

    seen: list[str] = []
    for module in (reconcile_module, fragment_module):
        real = module.notify

        def spy(session, event, payload, _real=real):  # noqa: ANN001, ANN202
            seen.append(event)
            _real(session, event, payload)

        monkeypatch.setattr(module, "notify", spy)
    return seen


def test_the_dry_run_counts_and_changes_nothing(session, settings) -> None:  # noqa: ANN001
    _, dup = _pair(session)

    report = unmerge_same_instance(session, settings, dry_run=True).as_dict()

    assert (report["examined"], report["refused_by_new_rules"], report["repaired"]) == (1, 1, 0)
    assert report["transcription_queued"] == 1
    assert report["refused_sample_ids"] == [dup.id]
    session.expire_all()
    assert session.get(Call, dup.id).duplicate_of is not None


def test_apply_restores_the_hidden_call_as_a_primary(session, settings, events) -> None:  # noqa: ANN001
    primary, dup = _pair(session)

    report = unmerge_same_instance(session, settings, dry_run=False).as_dict()

    assert (report["refused_by_new_rules"], report["repaired"]) == (1, 1)
    session.expire_all()
    row = session.get(Call, dup.id)
    assert row.duplicate_of is None
    assert row.reconcile_reason["rule"] == REPAIR_RULE
    assert row.reconcile_reason["primary_was"] == primary.id
    assert row.conversation_id is not None
    assert row.transcript_status == "queued"
    job = session.scalar(select(TranscriptionJob).where(TranscriptionJob.call_id == dup.id))
    assert job.status == "queued" and job.priority >= 500  # behind the live feed
    # history: no call.new on the bus, nothing for the webhooks
    assert "call.new" not in events
    assert "call.updated" not in events
    assert session.scalar(select(WebhookDelivery.id)) is None
    # …and nothing left to do
    assert unmerge_same_instance(session, settings, dry_run=False).examined == 0


def test_a_retransmit_stays_a_duplicate(session, settings) -> None:  # noqa: ANN001
    _, dup = _pair(session, dup_kwargs={"sha256": "aa"})
    dup.duration_s = 8.0
    session.commit()

    report = unmerge_same_instance(session, settings, dry_run=False)

    assert report.repaired == 0
    session.expire_all()
    assert session.get(Call, dup.id).duplicate_of is not None


def test_an_encrypted_call_behind_a_clear_blip_comes_back_without_a_transcription(  # noqa: ANN001
    session, settings
) -> None:
    clear = _trunkd(session, OLD, 0.144, source_instance="rec-01", sha256="aa", encrypted=False)
    secret = _trunkd(
        session,
        OLD,
        2.3,
        source_instance="rec-02",
        encrypted=True,
        audio_state="purged",
        frequency_hz=851012500,
    )
    _hidden(session, clear, secret, rule="fragment inside")
    session.commit()

    report = unmerge_same_instance(session, settings, dry_run=False)

    assert report.repaired == 1
    session.expire_all()
    row = session.get(Call, secret.id)
    assert (row.duplicate_of, row.transcript_status) == (None, "skipped")
    assert session.scalar(select(TranscriptionJob).where(TranscriptionJob.call_id == secret.id)) is None


def test_an_encrypted_recording_with_audio_is_not_transcribed(session, settings) -> None:  # noqa: ANN001
    _, dup = _pair(session, dup_kwargs={"encrypted": True}, primary_kwargs={"encrypted": False})

    unmerge_same_instance(session, settings, dry_run=False)

    session.expire_all()
    row = session.get(Call, dup.id)
    assert (row.duplicate_of, row.transcript_status) == (None, "skipped")


def test_two_receivers_copies_are_left_alone(session, settings) -> None:  # noqa: ANN001
    primary = _trunkd(session, OLD, 8.0, source_instance="rec-01", sha256="aa")
    dup = _trunkd(session, OLD + timedelta(seconds=1), 7.0, source_instance="rec-02", sha256="bb")
    _hidden(session, primary, dup, rule="interval overlap")
    session.commit()

    report = unmerge_same_instance(session, settings, dry_run=True)

    assert report.examined == 0


def test_the_restored_calls_transcription_is_quiet(session, settings, monkeypatch) -> None:  # noqa: ANN001
    """The requeued transcription of a weeks-old call must not reach the webhooks or the
    alert rules when it finishes, as a fresh call's would."""
    from app import webhooks
    from app.db import SessionLocal
    from app.stt import worker as worker_module
    from app.stt.types import Quality, QualityAssessment, TranscriptResult

    _, dup = _pair(session)
    unmerge_same_instance(session, settings, dry_run=False)

    sent: list[str] = []
    monkeypatch.setattr(webhooks, "enqueue_call_event", lambda *a, **k: sent.append(a[1]))
    monkeypatch.setattr(worker_module, "notify", lambda s, event, payload: sent.append(event))

    stt = worker_module.SttWorker(router=None, settings=settings, session_factory=SessionLocal)
    job_row = session.scalar(select(TranscriptionJob).where(TranscriptionJob.call_id == dup.id))
    job = worker_module.Job(
        id=job_row.id,
        call_id=dup.id,
        path="unused.mp3",
        priority=job_row.priority,
        duration_s=2.0,
        claimed_at=None,
    )
    job_row.status = "running"
    session.commit()
    result = TranscriptResult(
        text="Engine 4 on scene.", language="en", duration=2.0, engine="openai_compatible",
        backend_name="t", model="m", processing_ms=10,
    )
    stt.complete(job, result, QualityAssessment(quality=Quality.GOOD, reasons=[], cleaned_text=result.text))

    session.expire_all()
    assert session.get(Call, dup.id).transcript_text == "Engine 4 on scene."
    assert sent == []


def test_the_cli_is_a_dry_run_unless_told_to_apply(session) -> None:  # noqa: ANN001
    from typer.testing import CliRunner

    from app.cli import app

    _, dup = _pair(session)

    dry = CliRunner().invoke(app, ["unmerge-same-instance"])
    assert dry.exit_code == 0, dry.output
    body = json.loads(dry.stdout)
    assert (body["dry_run"], body["refused_by_new_rules"], body["repaired"]) == (True, 1, 0)
    session.expire_all()
    assert session.get(Call, dup.id).duplicate_of is not None

    applied = CliRunner().invoke(app, ["unmerge-same-instance", "--apply"])
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.stdout)["repaired"] == 1
    session.expire_all()
    assert session.get(Call, dup.id).duplicate_of is None


def test_a_cross_site_copy_on_another_frequency_stays_a_duplicate(session, settings) -> None:  # noqa: ANN001
    """Two sites carry one transmission on two voice channels: not a pair to free."""
    from app.ingest.service import upsert_site

    outer = _trunkd(session, OLD, 8.0, source_instance="rec-01", sha256="aa")
    fragment = _trunkd(
        session, OLD + timedelta(seconds=7.5), 1.2, source_instance="rec-02", sha256="bb", frequency_hz=851012500
    )
    outer.site_id = upsert_site(session, outer.system_id, "Site A")
    fragment.site_id = upsert_site(session, outer.system_id, "Site B")
    _hidden(session, outer, fragment, rule="fragment inside")
    session.commit()

    assert unmerge_same_instance(session, settings, dry_run=True).examined == 0


def test_a_same_site_fragment_on_another_frequency_is_freed(session, settings) -> None:  # noqa: ANN001
    from app.ingest.service import upsert_site

    outer = _trunkd(session, OLD, 8.0, source_instance="rec-01", sha256="aa")
    fragment = _trunkd(
        session, OLD + timedelta(seconds=7.5), 1.2, source_instance="rec-02", sha256="bb", frequency_hz=851012500
    )
    outer.site_id = fragment.site_id = upsert_site(session, outer.system_id, "Site A")
    _hidden(session, outer, fragment, rule="fragment inside")
    session.commit()

    report = unmerge_same_instance(session, settings, dry_run=True)
    assert (report.examined, report.refused_by_new_rules) == (1, 1)


def _complete(session, settings, call_id: int, monkeypatch) -> list[str]:  # noqa: ANN001
    """Finish the call's queued transcription; return every event it announced."""
    from app import webhooks
    from app.db import SessionLocal
    from app.stt import worker as worker_module
    from app.stt.types import Quality, QualityAssessment, TranscriptResult

    sent: list[str] = []
    monkeypatch.setattr(webhooks, "enqueue_call_event", lambda *a, **k: sent.append(a[1]))
    monkeypatch.setattr(worker_module, "notify", lambda s, event, payload: sent.append(event))
    job_row = session.scalar(
        select(TranscriptionJob).where(
            TranscriptionJob.call_id == call_id, TranscriptionJob.status == "queued"
        )
    )
    assert job_row is not None, "the restored call has a transcription queued"
    job_row.status = "running"
    session.commit()
    stt = worker_module.SttWorker(router=None, settings=settings, session_factory=SessionLocal)
    job = worker_module.Job(
        id=job_row.id, call_id=call_id, path="unused.mp3", priority=job_row.priority, duration_s=2.0
    )
    result = TranscriptResult(
        text="Engine 4 on scene.", language="en", duration=2.0, engine="openai_compatible",
        backend_name="t", model="m", processing_ms=10,
    )
    stt.complete(job, result, QualityAssessment(quality=Quality.GOOD, reasons=[], cleaned_text=result.text))
    return sent


def test_a_freed_call_that_re_matches_and_wins_is_still_transcribed_quietly(  # noqa: ANN001
    session, settings, monkeypatch
) -> None:
    """The freed call is another receiver's copy too: the repair re-matches it, it wins the
    seat on score, and the ruling overwrites ``reconcile_reason``.  Its backlog transcription
    of three-month-old traffic must still announce nothing."""
    # the other receiver's copy of the hidden call: stored first, metadata only
    twin = _trunkd(
        session, OLD + timedelta(seconds=1.1), 2.0, source_instance="rec-02", audio_state="purged"
    )
    session.commit()
    _, dup = _pair(session)

    report = unmerge_same_instance(session, settings, dry_run=False)

    assert (report.repaired, report.rematched_elsewhere) == (1, 1)
    session.expire_all()
    freed, other = session.get(Call, dup.id), session.get(Call, twin.id)
    assert freed.duplicate_of is None and other.duplicate_of == freed.id  # it won the seat
    assert not str((freed.reconcile_reason or {}).get("rule", "")).startswith("repair:")

    assert _complete(session, settings, dup.id, monkeypatch) == []


def test_an_encrypted_call_sent_twice_stays_hidden(session, settings) -> None:  # noqa: ANN001
    """No audio, so no bytes to compare: the copy is a retransmit, not a lost transmission."""
    alike = {"sha256": None, "encrypted": True}
    primary = _trunkd(session, OLD, 8.0, source_instance="rec-01", **alike)
    dup = _trunkd(session, OLD, 8.0, source_instance="rec-01", path="synthetic/again.mp3", **alike)
    primary.site_id = dup.site_id = _site(session, primary)
    _hidden(session, primary, dup, rule="interval overlap")
    session.commit()
    unmerge_same_instance(session, settings, dry_run=False)
    session.refresh(dup)
    assert dup.duplicate_of == primary.id
