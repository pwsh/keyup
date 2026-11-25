"""Per-system transcription settings: the prompt, the vocabulary and the hotwords.

One prompt for every job was right while every call came off one P25 system.  An airband
system is not that system — a tower frequency biased toward fire-ground talkgroups and the
unit roster only gets worse — so a system may carry its own lead, its own terms and a switch
that keeps the archive-wide vocabulary out.  A system with none of it set must get exactly
the prompt it got before (docs/STT.md, "Per-system prompts").
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models import Call, Person, System, Talkgroup, Transcript, TranscriptionJob, Unit
from app.stt.types import Quality, QualityAssessment
from app.stt.worker import SttWorker
from tests.conftest import requires_db
from tests.test_stt_worker import FakeRouter, make_result, seed_call

pytestmark = requires_db


@pytest.fixture
def worker(session, settings, tmp_path):  # noqa: ANN001, ANN201, ARG001
    from app.db import SessionLocal

    return SttWorker(
        router=FakeRouter(make_result()),
        settings=settings,
        session_factory=SessionLocal,
        worker_name="test-worker",
        audio_root=tmp_path,
    )


def seed_on(session, root: Path, system: System, tgid: int, alias: str) -> Call:  # noqa: ANN001
    """One queued call on ``system`` / ``tgid``, its audio on disk."""
    talkgroup = Talkgroup(system_id=system.id, tgid=tgid, alias=alias, call_count=5)
    session.add(talkgroup)
    session.flush()
    started = datetime.now(UTC) - timedelta(minutes=5)
    file_path = f"20260829/{alias}/{tgid}.mp3"
    call = Call(
        system_id=system.id,
        talkgroup_id=talkgroup.id,
        talkgroup_ids=[tgid],
        recorded_at=started,
        started_at=started,
        started_local=started.replace(tzinfo=None),
        ended_at=started + timedelta(seconds=3),
        duration_s=Decimal("3.0"),
        file_path=file_path,
        file_name=Path(file_path).name,
        talkgroup_alias_at_record=alias,
        transcript_status="queued",
    )
    session.add(call)
    session.flush()
    session.add(
        TranscriptionJob(
            call_id=call.id,
            status="queued",
            priority=100,
            max_attempts=3,
            scheduled_at=datetime.now(UTC) - timedelta(seconds=1),
        )
    )
    session.commit()
    target = root / file_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfb\x90d" + b"\x00" * 64)
    return call


@pytest.fixture
def two_systems(session, tmp_path):  # noqa: ANN001, ANN201
    """The P25 system with its roster, and an airband system beside it."""
    seed_call(session, root=tmp_path, tgid=1101)  # "Example System", talkgroup EC EVENT 6
    session.add_all([Unit(callsign="E7", name="Engine 7"), Person(name="Halvorsen")])
    airband = System(name="Example Airband", protocol="AM")
    session.add(airband)
    session.commit()
    return airband


def claim_for(worker: SttWorker, call: Call):  # noqa: ANN201
    """Claim jobs until the one for ``call`` comes up."""
    for _ in range(5):
        job = worker.claim()
        if job is not None and job.call_id == call.id:
            return job
    raise AssertionError(f"no job for call {call.id}")


def test_a_system_with_nothing_set_gets_the_archive_wide_prompt(session, worker, two_systems, tmp_path) -> None:  # noqa: ANN001
    call = seed_on(session, tmp_path, two_systems, 100100, "Approach")
    job = claim_for(worker, call)
    assert job.system_id == two_systems.id

    options = worker.options_for(job)

    assert options.prompt == worker.prompt()
    assert options.prompt.startswith("Public safety radio traffic.")
    assert options.hotwords is None


def test_an_airband_system_gets_only_its_own_terms(session, worker, two_systems, tmp_path) -> None:  # noqa: ANN001
    two_systems.stt_prompt_lead = "air traffic control radio"
    two_systems.stt_vocabulary = "squawk, holding short\nrunway"
    two_systems.stt_global_vocabulary = False
    session.commit()
    call = seed_on(session, tmp_path, two_systems, 100100, "Approach")

    prompt = worker.options_for(claim_for(worker, call)).prompt

    assert prompt.startswith("Example Airband air traffic control radio.")
    assert "Vocabulary: Approach, squawk, holding short, runway." in prompt
    for elsewhere in ("EC EVENT 6", "E7", "Engine 7", "Halvorsen", "Units:", "public safety"):
        assert elsewhere not in prompt


def test_own_terms_lead_and_the_global_vocabulary_follows(session, worker, two_systems, tmp_path) -> None:  # noqa: ANN001
    two_systems.stt_vocabulary = "squawk"
    session.commit()
    call = seed_on(session, tmp_path, two_systems, 100100, "Approach")

    prompt = worker.options_for(claim_for(worker, call)).prompt

    assert prompt.startswith("Example Airband public safety radio traffic.")
    vocabulary = prompt.split("Vocabulary: ")[1].split(".")[0].split(", ")
    assert vocabulary[:2] == ["Approach", "squawk"]
    assert "EC EVENT 6" in vocabulary[2:]
    assert "Units: " in prompt and "Halvorsen" in prompt


def test_hotwords_come_from_the_system(session, worker, two_systems, tmp_path) -> None:  # noqa: ANN001
    two_systems.stt_hotwords = "Approach, Tower\nGround"
    session.commit()
    call = seed_on(session, tmp_path, two_systems, 100100, "Approach")

    options = worker.options_for(claim_for(worker, call))

    assert options.hotwords == "Approach Tower Ground"
    # hotwords alone do not make the prompt the system's own
    assert options.prompt == worker.prompt()


def test_each_system_keeps_its_own_cached_prompt(session, worker, two_systems, tmp_path) -> None:  # noqa: ANN001
    two_systems.stt_global_vocabulary = False
    session.commit()
    p25 = session.execute(select(System).where(System.name == "Example System")).scalar_one()

    airband = worker.prompt(system_id=two_systems.id)
    archive = worker.prompt(system_id=p25.id)

    assert airband != archive
    assert archive == worker.prompt()
    # cached: a change is not seen until the TTL runs out
    two_systems.stt_prompt_lead = "aviation radio"
    session.commit()
    assert worker.prompt(system_id=two_systems.id) == airband


def test_the_transcript_records_the_systems_prompt(session, worker, two_systems, tmp_path) -> None:  # noqa: ANN001
    two_systems.stt_prompt_lead = "air traffic control radio"
    two_systems.stt_global_vocabulary = False
    session.commit()
    call = seed_on(session, tmp_path, two_systems, 100100, "Approach")
    job = claim_for(worker, call)

    worker.complete(
        job,
        make_result("Approach, roger."),
        QualityAssessment(quality=Quality.GOOD, reasons=[], cleaned_text="Approach, roger."),
    )

    session.expire_all()
    transcript = session.execute(select(Transcript).where(Transcript.call_id == call.id)).scalar_one()
    assert transcript.prompt_used.startswith("Example Airband air traffic control radio.")
