"""Streaming exports and the asynchronous bundle (§4.1)."""

from __future__ import annotations

import csv
import io
import json
import threading
import zipfile
from pathlib import Path

from tests.api.conftest import bearer
from tests.conftest import requires_db

pytestmark = requires_db


def settle(job_id: str, timeout: float = 30.0) -> None:
    """Wait for the worker thread ``POST /api/exports`` already started for this job.

    Every test below posts the job — which spawns ``export.start_job`` — and *then* runs
    ``run_job`` inline so it can pass its own settings.  Those are two runs of one job,
    serialized by the build lock but in whichever order the scheduler picks, so without
    this the API's run can finish after the inline one and leave behind the very zip the
    inline run just cleaned up.  Joining first makes the inline run the last word.
    """
    for thread in threading.enumerate():
        if thread.name == f"export-{job_id}":
            thread.join(timeout)


def test_csv_export_streams_every_matching_row(client, archive) -> None:
    response = client.get("/api/calls/export", params={"format": "csv"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(response.text)))
    assert len(rows) == len(archive.call_ids)
    assert rows[0]["system"] == "Example System"
    assert rows[0]["audio_url"].startswith("/api/calls/")
    assert "started_at" in rows[0] and "started_local" in rows[0]


def test_export_respects_the_filter(client, archive) -> None:
    response = client.get("/api/calls/export", params={"format": "csv", "talkgroup": 1701})
    assert len(list(csv.DictReader(io.StringIO(response.text)))) == 3


def test_ndjson_export_is_one_object_per_line(client, archive) -> None:
    response = client.get("/api/calls/export", params={"format": "ndjson"})
    assert response.headers["content-type"].startswith("application/x-ndjson")
    lines = [json.loads(line) for line in response.text.strip().splitlines()]
    assert len(lines) == len(archive.call_ids)
    assert set(lines[0]) == set(csv.DictReader(io.StringIO(
        client.get("/api/calls/export", params={"format": "csv"}).text
    )).fieldnames)


def test_json_export_is_a_single_array(client, archive) -> None:
    body = client.get("/api/calls/export", params={"format": "json"}).json()
    assert isinstance(body, list)
    assert len(body) == len(archive.call_ids)


def test_export_filename_carries_the_date_range(client, archive) -> None:
    response = client.get(
        "/api/calls/export", params={"format": "csv", "date_from": "2026-08-29", "date_to": "2026-08-29"}
    )
    assert "keyup-calls-20260829-20260829.csv" in response.headers["content-disposition"]


def test_export_can_be_a_hand_picked_selection(client, archive) -> None:
    """"Export selected": the ids a reader ticked, and nothing else."""
    picked = archive.call_ids[:2]
    response = client.get(
        "/api/calls/export", params={"format": "csv", "ids": picked}
    )

    rows = list(csv.DictReader(io.StringIO(response.text)))
    assert sorted(int(row["id"]) for row in rows) == sorted(picked)
    # Named for what it is: the date range would describe where the picks came from.
    assert "keyup-calls-selected-2.csv" in response.headers["content-disposition"]


def test_a_selection_narrows_the_filters_rather_than_replacing_them(client, archive) -> None:
    """"These, out of those" — otherwise a stale tick could resurrect a filtered-out call."""
    on_1701 = archive.by_tgid[1701]
    elsewhere = [i for i in archive.call_ids if i not in on_1701]
    assert on_1701 and elsewhere

    rows = list(
        csv.DictReader(
            io.StringIO(
                client.get(
                    "/api/calls/export",
                    params={"format": "csv", "talkgroup": 1701, "ids": [*on_1701, *elsewhere]},
                ).text
            )
        )
    )
    assert sorted(int(row["id"]) for row in rows) == sorted(on_1701)


def test_a_selection_works_in_every_format_and_on_the_playlist(client, archive) -> None:
    picked = archive.call_ids[:2]
    assert len(client.get("/api/calls/export", params={"format": "json", "ids": picked}).json()) == 2
    ndjson = client.get("/api/calls/export", params={"format": "ndjson", "ids": picked}).text
    assert len(ndjson.strip().splitlines()) == 2
    m3u = client.get("/api/calls/playlist.m3u", params={"ids": picked}).text
    assert m3u.count("#EXTINF") == 2


def test_too_many_ids_is_refused_rather_than_truncated(client, archive) -> None:
    from app.api.filters import MAX_FILTER_IDS

    ok = client.get(
        "/api/calls/export", params={"format": "csv", "ids": list(range(1, MAX_FILTER_IDS + 1))}
    )
    assert ok.status_code == 200

    over = client.get(
        "/api/calls/export", params={"format": "csv", "ids": list(range(1, MAX_FILTER_IDS + 2))}
    )
    assert over.status_code == 422
    assert "at most" in over.text


def test_bundle_job_zips_audio_and_metadata(client, archive, write_token, tmp_path, monkeypatch) -> None:
    from app import exports
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(exports, "export_dir", lambda s=None: tmp_path)

    created = client.post("/api/exports", params={"talkgroup": 1701}, headers=bearer(write_token))
    assert created.status_code == 202
    job_id = created.json()["id"]
    assert created.json()["filters"]["talkgroup"] == [1701]

    settle(job_id)
    exports.run_job(job_id, settings)  # the inline run is the one whose settings are under test

    status = client.get(f"/api/exports/{job_id}", headers=bearer(write_token)).json()
    assert status["status"] == "done"
    assert status["call_count"] == 3
    assert status["download_url"] == f"/api/exports/{job_id}/download"
    assert status["created_by"].startswith("token:")

    download = client.get(f"/api/exports/{job_id}/download", headers=bearer(write_token))
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/zip"

    bundle = zipfile.ZipFile(io.BytesIO(download.content))
    names = bundle.namelist()
    assert "calls.csv" in names
    assert "transcripts.json" in names
    assert "README.txt" in names
    assert sum(1 for n in names if n.startswith("audio/")) == 3
    assert len(list(csv.DictReader(io.StringIO(bundle.read("calls.csv").decode())))) == 3

    audio = next(n for n in names if n.startswith("audio/"))
    assert bundle.read(audio).startswith(b"ID3") or len(bundle.read(audio)) > 1000


def test_bundle_status_404s_and_download_409s_while_queued(client, archive, write_token) -> None:
    assert client.get("/api/exports/nope", headers=bearer(write_token)).status_code == 404
    created = client.post("/api/exports", params={"talkgroup": 1701}, headers=bearer(write_token))
    job_id = created.json()["id"]
    # The worker thread may already have finished; only assert the queued case when it has not.
    status = client.get(f"/api/exports/{job_id}", headers=bearer(write_token)).json()["status"]
    if status != "done":
        assert client.get(f"/api/exports/{job_id}/download", headers=bearer(write_token)).status_code == 409


def test_bundle_records_a_failure_on_the_job(client, archive, write_token, monkeypatch) -> None:
    from app import exports

    monkeypatch.setattr(exports, "export_dir", lambda s=None: Path("/proc/not-writable"))
    created = client.post("/api/exports", headers=bearer(write_token))
    job_id = created.json()["id"]
    settle(job_id)
    exports.run_job(job_id)
    body = client.get(f"/api/exports/{job_id}", headers=bearer(write_token)).json()
    assert body["status"] == "failed"
    assert body["error"]


def test_creating_a_bundle_needs_a_credential(client, archive) -> None:
    assert client.post("/api/exports", headers={"X-Requested-With": "keyup", "Origin": "http://testserver"}).status_code == 401


def test_a_guest_can_neither_list_nor_read_a_bundle(client, archive, write_token) -> None:
    """A bundle is built with its creator's view: radio names, notes, hidden talkgroups."""
    job_id = client.post("/api/exports", params={"talkgroup": 1701}, headers=bearer(write_token)).json()["id"]
    settle(job_id)

    for path in ("/api/exports", f"/api/exports/{job_id}", f"/api/exports/{job_id}/download", "/api/exports/nope"):
        assert client.get(path).status_code == 401, path


def test_a_recorder_token_cannot_read_a_bundle(client, archive, write_token, session) -> None:
    from app.auth import create_api_token

    _, upload_token = create_api_token(session, "tests-recorder", ["upload"], created_by="tests")
    job_id = client.post("/api/exports", params={"talkgroup": 1701}, headers=bearer(write_token)).json()["id"]
    settle(job_id)

    for path in ("/api/exports", f"/api/exports/{job_id}", f"/api/exports/{job_id}/download"):
        assert client.get(path, headers=bearer(upload_token)).status_code == 403, path


def test_guest_downloads_are_limited_and_give_their_place_back(client, archive, read_token) -> None:
    """Each one holds a pooled connection for as long as the client takes to read it."""
    from app import exports

    held = [exports.GuestStream(iter([b"x"])) for _ in range(exports.GUEST_STREAMS)]
    for path in ("/api/calls/export", "/api/calls/transcript"):
        refused = client.get(path)
        assert refused.status_code == 503 and refused.headers["retry-after"]
        assert client.get(path, headers=bearer(read_token)).status_code == 200

    assert list(held.pop()) == [b"x"]  # read to the end
    held.pop()  # dropped without a byte read
    for _ in range(exports.GUEST_STREAMS + 1):
        assert client.get("/api/calls/export").status_code == 200


def test_bundles_cut_short_by_a_restart_are_failed_and_cleaned_up(session, tmp_path, monkeypatch) -> None:
    """The build runs in a thread of the API process, so a restart ends it with nobody left to say so."""
    from app import exports
    from app.models import ExportJob

    monkeypatch.setattr(exports, "export_dir", lambda s=None: tmp_path)
    for job_id, status in (("cut", "running"), ("waiting", "queued"), ("kept", "done")):
        path = tmp_path / f"keyup-export-{job_id}.zip"
        path.write_bytes(b"zip")
        session.add(
            ExportJob(id=job_id, status=status, filters={}, file_path=str(path) if status == "done" else None)
        )
    (tmp_path / "someone-elses.zip").write_bytes(b"zip")
    session.commit()

    assert exports.fail_interrupted(session) == 2

    session.expire_all()
    cut = session.get(ExportJob, "cut")
    assert cut.status == "failed" and "restarted" in cut.error and cut.finished_at is not None
    assert session.get(ExportJob, "waiting").status == "failed"
    assert session.get(ExportJob, "kept").status == "done"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keyup-export-kept.zip", "someone-elses.zip"]
    assert exports.fail_interrupted(session) == 0


def test_a_bundle_is_capped_on_the_number_of_calls(client, archive, write_token, tmp_path, monkeypatch) -> None:
    """M5: "every call that matches" is a filter an operator can write by accident."""
    from app import exports
    from app.config import get_settings

    monkeypatch.setattr(exports, "export_dir", lambda s=None: tmp_path)
    settings = get_settings().model_copy(update={"export_max_calls": 2})

    job_id = client.post("/api/exports", headers=bearer(write_token)).json()["id"]
    settle(job_id)
    exports.run_job(job_id, settings)

    body = client.get(f"/api/exports/{job_id}", headers=bearer(write_token)).json()
    assert body["status"] == "failed"
    assert "more than 2 calls" in body["error"]
    assert not list(tmp_path.glob("*.zip"))  # the half-built zip is not left behind


def test_a_bundle_is_capped_on_the_bytes_of_audio(client, archive, write_token, tmp_path, monkeypatch) -> None:
    from app import exports
    from app.config import get_settings

    monkeypatch.setattr(exports, "export_dir", lambda s=None: tmp_path)
    settings = get_settings().model_copy(update={"export_max_bytes": 1024})

    job_id = client.post("/api/exports", headers=bearer(write_token)).json()["id"]
    settle(job_id)
    exports.run_job(job_id, settings)

    body = client.get(f"/api/exports/{job_id}", headers=bearer(write_token)).json()
    assert body["status"] == "failed"
    assert "bytes of audio" in body["error"]


def test_the_nightly_vacuum_removes_old_bundles(client, archive, session, write_token, tmp_path, monkeypatch) -> None:
    """M5: the export directory is the largest thing this deployment writes."""
    from datetime import UTC, datetime, timedelta

    from app import exports
    from app.config import get_settings
    from app.models import ExportJob

    monkeypatch.setattr(exports, "export_dir", lambda s=None: tmp_path)
    settings = get_settings()

    job_id = client.post("/api/exports", headers=bearer(write_token)).json()["id"]
    settle(job_id)
    exports.run_job(job_id, settings)
    bundle = tmp_path / f"keyup-export-{job_id}.zip"
    assert bundle.is_file()

    # Nothing is old enough yet.
    assert exports.vacuum_bundles(session, settings) == 0
    assert bundle.is_file()

    session.expire_all()
    row = session.get(ExportJob, job_id)
    row.created_at = datetime.now(UTC) - timedelta(days=settings.export_keep_days + 1)
    session.commit()

    assert exports.vacuum_bundles(session, settings) == 1
    assert not bundle.exists()

    body = client.get(f"/api/exports/{job_id}", headers=bearer(write_token)).json()
    assert body["status"] == "done" and body["download_url"] is None
    assert client.get(f"/api/exports/{job_id}/download", headers=bearer(write_token)).status_code == 410


def _out_of_id_order(session, archive) -> list[int]:
    """The three 1701 calls, re-timed so time order is the reverse of id order."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from app.models import Call, Talkgroup

    session.query(Talkgroup).filter(Talkgroup.tgid == 1701).one().alias = "FIRE DISPATCH"
    ids = sorted(archive.by_tgid[1701], reverse=True)
    start = datetime(2026, 8, 29, 14, 2, 17)
    for n, call_id in enumerate(ids):
        call = session.get(Call, call_id)
        local = start + timedelta(minutes=n)
        call.started_local = local
        call.started_at = local.replace(tzinfo=ZoneInfo("America/Winnipeg"))
        call.ended_at = call.started_at + timedelta(seconds=float(call.duration_s or 1))
    session.commit()
    return ids


def _bundle(client, write_token, tmp_path, monkeypatch) -> zipfile.ZipFile:
    from app import exports
    from app.config import get_settings

    monkeypatch.setattr(exports, "export_dir", lambda s=None: tmp_path)
    job_id = client.post("/api/exports", params={"talkgroup": 1701}, headers=bearer(write_token)).json()["id"]
    settle(job_id)
    exports.run_job(job_id, get_settings())
    assert client.get(f"/api/exports/{job_id}", headers=bearer(write_token)).json()["status"] == "done"
    return zipfile.ZipFile(io.BytesIO(client.get(f"/api/exports/{job_id}/download", headers=bearer(write_token)).content))


def test_bundle_names_audio_in_incident_order(
    client, session, archive, write_token, tmp_path, monkeypatch
) -> None:
    ids = _out_of_id_order(session, archive)
    bundle = _bundle(client, write_token, tmp_path, monkeypatch)
    audio = [n for n in bundle.namelist() if n.startswith("audio/")]
    assert audio == [
        f"audio/0001_140217_FIRE-DISPATCH_{ids[0]}.mp3",
        f"audio/0002_140317_FIRE-DISPATCH_{ids[1]}.mp3",
        f"audio/0003_140417_FIRE-DISPATCH_{ids[2]}.mp3",
    ]


def test_bundle_audio_name_slugs_the_label() -> None:
    from datetime import datetime

    from app.exports import bundle_audio_name

    row = {
        "id": 42,
        "started_local": datetime(2026, 8, 29, 9, 5, 7),
        "talkgroup_alias": "Fire / EMS  dispatch: north-west & south-east county ops",
    }
    name = bundle_audio_name(7, row, Path("/x/rec.M4A"))
    assert name == "audio/0007_090507_FIRE-EMS-DISPATCH-NORTH-WEST-SOU_42.M4A"
    assert bundle_audio_name(1, {"id": 3, "started_local": None, "tgid": 1701}, Path("a.mp3")) == (
        "audio/0001_000000_1701_3.mp3"
    )


def test_bundle_contains_transcripts(
    client, session, archive, write_token, tmp_path, monkeypatch
) -> None:
    _out_of_id_order(session, archive)
    bundle = _bundle(client, write_token, tmp_path, monkeypatch)
    names = bundle.namelist()
    for name in ("calls.csv", "transcripts.json", "transcript.txt", "transcript.html", "README.txt"):
        assert name in names
    text = bundle.read("transcript.txt").decode()
    route = client.get(
        "/api/calls/transcript", params={"talkgroup": 1701, "format": "txt"}, headers=bearer(write_token)
    ).text
    # Same lines as the route (the headers differ only in when they were generated).
    assert text.partition("\n\n")[2] == route.partition("\n\n")[2]
    assert "FIRE DISPATCH (3)" in text
    html = bundle.read("transcript.html").decode()
    assert "@media print" in html and html.count("<li>") == 3
    readme = bundle.read("README.txt").decode()
    assert "transcript.txt" in readme and "transcript.html" in readme


def test_bundle_audio_names_widen_past_9999_so_they_still_sort() -> None:
    from datetime import datetime

    from app.exports import bundle_audio_name

    row = {"id": 5, "started_local": datetime(2026, 8, 29, 14, 0, 0), "tgid": 1701}
    assert bundle_audio_name(7, row, Path("a.mp3"), total=12_000) == "audio/00007_140000_1701_5.mp3"
    assert bundle_audio_name(7, row, Path("a.mp3"), total=9_999) == "audio/0007_140000_1701_5.mp3"
    names = [bundle_audio_name(n, {**row, "id": n}, Path("a.mp3"), total=12_000) for n in (999, 1000, 10000)]
    assert sorted(names) == names


def test_bundle_pins_an_open_window(client, session, archive, write_token, tmp_path, monkeypatch) -> None:
    """The bundle reads the calls more than once; with no ``date_to`` every read is pinned to
    the job's start, so a call recorded meanwhile is in none of the files rather than some."""
    from app import exports, transcript_export

    seen = []
    real = transcript_export.build

    def spy(session_, f, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        seen.append(f.date_to)
        return real(session_, f, *args, **kwargs)

    monkeypatch.setattr(exports, "build_transcript", spy)
    _bundle(client, write_token, tmp_path, monkeypatch)
    assert seen and all(d is not None for d in seen)
