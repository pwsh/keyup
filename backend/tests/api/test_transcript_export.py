"""The readable transcript export: ``GET /api/calls/transcript`` (incident review)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Call, Radio, Talkgroup
from tests.api.conftest import Archive, bearer
from tests.conftest import requires_db

pytestmark = requires_db

FIRE_TGID = 1701
EMS_TGID = 1421
TZ = ZoneInfo("America/Winnipeg")


@dataclass
class Incident:
    fire_pending: int  # 14:00:05, no transcript yet
    ems: int  # 14:01:00, "Medic 2 en route"
    fire_text: int  # 14:02:17, the fixture's transcribed call
    fire_encrypted: int  # 14:03:30, encrypted


def _place(call: Call, local: datetime, duration: float) -> None:
    aware = local.replace(tzinfo=TZ)
    call.started_at = aware
    call.started_local = local
    call.ended_at = aware + timedelta(seconds=duration)
    call.duration_s = duration


@pytest.fixture
def incident(session: Session, archive: Archive) -> Incident:
    fire_ids = list(archive.by_tgid[FIRE_TGID])
    fire_text = archive.transcribed_id
    others = [i for i in fire_ids if i != fire_text]
    fire_pending, fire_encrypted = others[0], others[1]
    ems = archive.by_tgid[EMS_TGID][0]

    for tgid, alias in ((FIRE_TGID, "FIRE DISPATCH"), (EMS_TGID, "EMS OPS")):
        session.query(Talkgroup).filter(Talkgroup.tgid == tgid).one().alias = alias

    day = datetime(2026, 8, 29, 14, 0, 0)
    _place(session.get(Call, fire_pending), day + timedelta(seconds=5), 3.0)
    _place(session.get(Call, ems), day + timedelta(minutes=1), 4.4)
    _place(session.get(Call, fire_text), day + timedelta(minutes=2, seconds=17), 6.2)
    _place(session.get(Call, fire_encrypted), day + timedelta(minutes=3, seconds=30), 2.0)

    pending = session.get(Call, fire_pending)
    pending.transcript_status = "pending"
    pending.transcript_text = None
    pending.encrypted = False
    encrypted = session.get(Call, fire_encrypted)
    encrypted.encrypted = True
    encrypted.transcript_status = "skipped"
    encrypted.transcript_text = None
    medic = session.get(Call, ems)
    medic.transcript_status = "done"
    medic.transcript_text = "Medic 2 en route"
    medic.encrypted = False
    session.commit()
    return Incident(fire_pending, ems, fire_text, fire_encrypted)


PARAMS = {
    "talkgroup": [FIRE_TGID, EMS_TGID],
    "date_from": "2026-08-29",
    "date_to": "2026-08-29",
}


def _body_lines(text: str) -> list[str]:
    """The call lines: everything after the header's blank line."""
    _, _, body = text.partition("\n\n")
    return [line for line in body.splitlines() if line.strip()]


def test_transcript_text_is_oldest_first_and_interleaved(
    client: TestClient, incident: Incident, read_token: str
) -> None:
    response = client.get(
        "/api/calls/transcript",
        params={**PARAMS, "format": "txt", "sort": "-started_at"},
        headers=bearer(read_token),
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    lines = _body_lines(response.text)
    assert [line[:8] for line in lines] == ["14:00:05", "14:01:00", "14:02:17", "14:03:30"]
    assert ["EMS OPS" in line for line in lines] == [False, True, False, False]
    assert "FIRE DISPATCH" in lines[0] and "FIRE DISPATCH" in lines[2]
    assert lines[2] == (
        "14:02:17  FIRE DISPATCH  E1  (6.2 s)  "
        "Engine 1 responding to the structure fire on Cherry Court, heavy smoke showing."
    )


def test_transcript_lines_for_calls_without_text(
    client: TestClient, incident: Incident, read_token: str
) -> None:
    text = client.get(
        "/api/calls/transcript", params={**PARAMS, "format": "txt"}, headers=bearer(read_token)
    ).text
    lines = _body_lines(text)
    assert lines[3].endswith("[encrypted]")
    assert lines[0].endswith("[not transcribed yet]")
    assert lines[1].endswith("(4.4 s)  Medic 2 en route")


def test_transcript_header_lists_talkgroups_with_counts(
    client: TestClient, incident: Incident, read_token: str
) -> None:
    text = client.get(
        "/api/calls/transcript", params={**PARAMS, "format": "txt"}, headers=bearer(read_token)
    ).text
    header, _, _ = text.partition("\n\n")
    assert "FIRE DISPATCH (3)" in header
    assert "EMS OPS (1)" in header
    assert header.index("FIRE DISPATCH (3)") < header.index("EMS OPS (1)")
    assert "Calls: 4" in header
    assert "2026-08-29" in header
    assert "Generated:" in header


def test_transcript_multi_day_lines_carry_date(
    client: TestClient, session: Session, incident: Incident, read_token: str
) -> None:
    _place(session.get(Call, incident.ems), datetime(2026, 8, 28, 23, 59, 0), 4.0)
    session.commit()
    text = client.get(
        "/api/calls/transcript",
        params={**PARAMS, "date_from": "2026-08-28", "format": "txt"},
        headers=bearer(read_token),
    ).text
    lines = _body_lines(text)
    assert lines[0].startswith("2026-08-28 23:59:00  EMS OPS")
    assert lines[1].startswith("2026-08-29 14:00:05  FIRE DISPATCH")
    assert all(line[:4] == "2026" for line in lines)


def test_transcript_falls_back_to_ids(
    client: TestClient, session: Session, incident: Incident, read_token: str
) -> None:
    call = session.get(Call, incident.ems)
    talkgroup = session.get(Talkgroup, call.talkgroup_id)
    talkgroup.alias = None
    call.talkgroup_alias_at_record = None
    radio = session.get(Radio, call.radio_id)
    radio.alias = None
    radio.unit_id = None
    number = radio.radio_id
    session.commit()

    text = client.get(
        "/api/calls/transcript", params={**PARAMS, "format": "txt"}, headers=bearer(read_token)
    ).text
    assert "None" not in text
    line = _body_lines(text)[1]
    assert line.startswith(f"14:01:00  {EMS_TGID}  {number}  ")
    assert f"{EMS_TGID} (1)" in text.partition("\n\n")[0]


def test_transcript_html_escapes_text(
    client: TestClient, session: Session, incident: Incident, read_token: str
) -> None:
    session.get(Call, incident.ems).transcript_text = 'Copy <b>& "quoted"'
    session.commit()
    response = client.get(
        "/api/calls/transcript", params={**PARAMS, "format": "html"}, headers=bearer(read_token)
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    body = response.text
    assert "&lt;b&gt;&amp;" in body
    assert "<b>&" not in body
    assert "&quot;quoted&quot;" in body
    assert "<link" not in body
    assert "@media print" in body
    for call_id in (incident.fire_pending, incident.ems, incident.fire_text, incident.fire_encrypted):
        assert f'/calls/{call_id}">' in body
    assert body.index(f"/calls/{incident.fire_pending}\"") < body.index(f"/calls/{incident.ems}\"")


def test_transcript_guest_respects_hidden_talkgroups(
    client: TestClient, session: Session, incident: Incident
) -> None:
    session.query(Talkgroup).filter(Talkgroup.tgid == EMS_TGID).one().is_hidden = True
    session.commit()
    text = client.get("/api/calls/transcript", params={**PARAMS, "format": "txt"}).text
    assert "EMS OPS" not in text
    assert "Medic 2" not in text
    assert "Calls: 3" in text
    assert len(_body_lines(text)) == 3
    html = client.get("/api/calls/transcript", params={**PARAMS, "format": "html"}).text
    assert "EMS OPS" not in html and f"/calls/{incident.ems}\"" not in html


def test_transcript_attachment_filename(
    client: TestClient, incident: Incident, read_token: str
) -> None:
    txt = client.get(
        "/api/calls/transcript", params={**PARAMS, "format": "txt"}, headers=bearer(read_token)
    )
    assert txt.headers["content-disposition"] == (
        'attachment; filename="keyup-calls-20260829-20260829.transcript.txt"'
    )
    html = client.get(
        "/api/calls/transcript", params={**PARAMS, "format": "html"}, headers=bearer(read_token)
    )
    assert html.headers["content-disposition"] == (
        'inline; filename="keyup-calls-20260829-20260829.transcript.html"'
    )


def test_transcript_rows_are_streamed_not_held(
    client: TestClient, incident: Incident, read_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Final review: a whole-archive transcript (a guest can ask for one) must not sit in
    memory. The rows go past once for the header and once for the lines, never all at once."""
    import weakref

    from app import transcript_export

    class Row(dict):
        __hash__ = object.__hash__  # weak-referenceable and set-able, by identity

    alive: weakref.WeakSet[Row] = weakref.WeakSet()
    peak = [0]
    real = transcript_export.iter_transcript_rows

    def tracked(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        for row in real(*args, **kwargs):
            wrapped = Row(row)
            alive.add(wrapped)
            peak[0] = max(peak[0], len(alive))
            yield wrapped
            del wrapped

    monkeypatch.setattr(transcript_export, "iter_transcript_rows", tracked)
    text = client.get(
        "/api/calls/transcript", params={**PARAMS, "format": "txt"}, headers=bearer(read_token)
    ).text
    assert len(_body_lines(text)) == 4
    assert peak[0] <= 2


def test_transcript_says_when_capped(
    client: TestClient, session: Session, incident: Incident, read_token: str
) -> None:
    """``EXPORT_MAX_ROWS`` cuts the transcript like the CSV, but never silently."""
    from app import runtime_settings
    from app.models import Setting

    session.add(Setting(key="export_max_rows", value=2, updated_by="tests"))
    session.commit()
    runtime_settings.invalidate()
    try:
        text = client.get(
            "/api/calls/transcript", params={**PARAMS, "format": "txt"}, headers=bearer(read_token)
        ).text
        html = client.get(
            "/api/calls/transcript", params={**PARAMS, "format": "html"}, headers=bearer(read_token)
        ).text
    finally:
        runtime_settings.invalidate()
    header = text.partition("\n\n")[0]
    assert len(_body_lines(text)) == 2
    assert "Calls: 4 (only the first 2 are listed" in header
    assert "EXPORT_MAX_ROWS" in header
    assert "only the first 2 are listed" in html


def test_transcript_reads_the_rows_once(
    client: TestClient, incident: Incident, read_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The header comes from one aggregate query; the full rows are streamed once, for the lines."""
    from app import transcript_export

    passes = [0]
    real = transcript_export.iter_transcript_rows

    def counted(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        passes[0] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(transcript_export, "iter_transcript_rows", counted)
    text = client.get(
        "/api/calls/transcript", params={**PARAMS, "format": "txt"}, headers=bearer(read_token)
    ).text
    assert "FIRE DISPATCH (3)" in text and "EMS OPS (1)" in text and "Calls: 4" in text
    assert passes[0] == 1


def test_transcript_header_failure_is_an_error_not_an_empty_200(
    incident: Incident, read_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import transcript_export
    from app.main import app

    def broken(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("header query failed")

    monkeypatch.setattr(transcript_export, "transcript_header", broken)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(
            "/api/calls/transcript", params={**PARAMS, "format": "txt"}, headers=bearer(read_token)
        )
    assert response.status_code == 500


def test_transcript_pins_an_open_window_to_the_request_time(session: Session, incident: Incident) -> None:
    """With no ``date_to`` the header and the lines read the same set: calls that land
    while the transcript is being written are not counted in one and listed in the other."""
    from datetime import UTC
    from datetime import datetime as dt

    from app import transcript_export
    from app.api.filters import CallFilters

    before = dt.now(UTC)
    pinned = transcript_export.pin_window(CallFilters(talkgroup=(FIRE_TGID,)))
    assert pinned.date_to is not None and before <= pinned.date_to <= dt.now(UTC)
    assert pinned.talkgroup == (FIRE_TGID,)
    given = dt(2026, 8, 29, tzinfo=UTC)
    assert transcript_export.pin_window(CallFilters(date_to=given)).date_to == given


def test_transcript_html_is_sandboxed(client: TestClient, incident: Incident, read_token: str) -> None:
    response = client.get(
        "/api/calls/transcript", params={**PARAMS, "format": "html"}, headers=bearer(read_token)
    )
    assert response.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_transcript_text_labels_stay_on_one_line(
    client: TestClient, session: Session, incident: Incident, read_token: str
) -> None:
    call = session.get(Call, incident.ems)
    session.get(Talkgroup, call.talkgroup_id).alias = "EMS\nOPS  NORTH"
    radio = session.get(Radio, call.radio_id)
    radio.unit_id = "Medic\r\n2"
    session.commit()
    text = client.get(
        "/api/calls/transcript", params={**PARAMS, "format": "txt"}, headers=bearer(read_token)
    ).text
    lines = _body_lines(text)
    assert len(lines) == 4
    assert lines[1].startswith("14:01:00  EMS OPS NORTH  Medic 2  (4.4 s)")
    assert "EMS OPS NORTH (1)" in text.partition("\n\n")[0]
