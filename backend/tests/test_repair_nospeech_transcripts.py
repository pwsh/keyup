"""``keyup demote-nospeech-transcripts``: engine text on calls the audio pass found silent."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.models import Call, System, Talkgroup, Transcript, WebhookDelivery
from app.repair_nospeech_transcripts import demote_nospeech_transcripts
from tests.conftest import requires_db

pytestmark = requires_db


def _call(session, *, content: str, text: str | None = "Thank you.", status: str = "done", **transcript):  # noqa: ANN001, ANN003, ANN202
    system = session.execute(select(System).where(System.name == "Example System")).scalar_one_or_none()
    if system is None:
        system = System(name="Example System", protocol="P25 Phase 1")
        session.add(system)
        session.flush()
        session.add(Talkgroup(system_id=system.id, tgid=1101, alias="EC EVENT 6"))
        session.flush()
    talkgroup = session.execute(select(Talkgroup).where(Talkgroup.tgid == 1101)).scalar_one()
    started = datetime.now(UTC) - timedelta(days=40)
    count = session.scalar(select(Call.id).order_by(Call.id.desc()).limit(1)) or 0
    call = Call(
        system_id=system.id,
        talkgroup_id=talkgroup.id,
        talkgroup_ids=[1101],
        recorded_at=started,
        started_at=started,
        started_local=started.replace(tzinfo=None),
        ended_at=started + timedelta(seconds=0.6),
        duration_s=Decimal("0.6"),
        file_path=f"20260829/x/{count + 1}.mp3",
        file_name="x.mp3",
        audio_meta={"content": content},
        transcript_status=status,
        transcript_text=text,
        transcript_quality="good" if text else None,
    )
    session.add(call)
    session.flush()
    if text is not None:
        session.add(
            Transcript(
                call_id=call.id,
                engine=transcript.pop("engine", "openai_compatible"),
                text_=text,
                quality="good",
                quality_reasons=[],
                is_primary=True,
                **transcript,
            )
        )
    session.commit()
    return call


def test_the_dry_run_counts_and_changes_nothing(session) -> None:  # noqa: ANN001
    silent = _call(session, content="none")
    noisy = _call(session, content="static", text="you")
    _call(session, content="speech", text="Engine 2 en route.")
    _call(session, content="none", text="Unit 4 clear.", edited_by_user=True, edited_text="Unit 4 clear.")
    _call(session, content="none", text="Engine 2.", engine="manual")
    _call(session, content="none", text=None, status="empty")

    report = demote_nospeech_transcripts(session, dry_run=True)

    assert (report["selected"], report["demoted"], report["dry_run"]) == (2, 0, True)
    assert report["by_content"] == {"none": 1, "static": 1}
    assert report["sample_call_ids"] == [silent.id, noisy.id]
    session.expire_all()
    assert session.get(Call, silent.id).transcript_status == "done"


def test_apply_demotes_and_withdraws_the_pending_webhook(session) -> None:  # noqa: ANN001
    silent = _call(session, content="none")
    edited = _call(
        session, content="none", text="Unit 4 clear.", edited_by_user=True, edited_text="Unit 4 clear."
    )
    session.add(WebhookDelivery(event="call.transcribed", subject_id=silent.id, payload={"id": silent.id}))
    session.commit()

    report = demote_nospeech_transcripts(session, dry_run=False, batch=1)

    assert (report["selected"], report["demoted"], report["webhooks_withdrawn"]) == (1, 1, 1)
    session.expire_all()
    row = session.get(Call, silent.id)
    assert (row.transcript_status, row.transcript_text) == ("skipped", None)
    transcript = session.scalar(select(Transcript).where(Transcript.call_id == silent.id))
    assert (transcript.text_, transcript.quality) == ("Thank you.", "noise")
    assert "audio:no speech" in transcript.quality_reasons
    assert session.get(Call, edited.id).transcript_status == "done"
    assert session.scalar(select(WebhookDelivery).where(WebhookDelivery.subject_id == silent.id)) is None
    # idempotent
    assert demote_nospeech_transcripts(session, dry_run=False)["selected"] == 0


def test_the_cli_is_a_dry_run_unless_told_to_apply(session) -> None:  # noqa: ANN001
    from typer.testing import CliRunner

    from app.cli import app

    silent = _call(session, content="none")

    dry = CliRunner().invoke(app, ["demote-nospeech-transcripts"])
    assert dry.exit_code == 0, dry.output
    assert (json.loads(dry.stdout)["selected"], json.loads(dry.stdout)["dry_run"]) == (1, True)
    session.expire_all()
    assert session.get(Call, silent.id).transcript_status == "done"

    applied = CliRunner().invoke(app, ["demote-nospeech-transcripts", "--apply"])
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.stdout)["demoted"] == 1
    session.expire_all()
    assert session.get(Call, silent.id).transcript_status == "skipped"
