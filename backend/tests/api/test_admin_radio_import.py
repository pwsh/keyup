"""``/api/admin/radios/import``: the radio alias list dry run (P3).

Admin-only (guest 401, read/write tokens 403), CSRF for a cookie session like every admin
mutation, dry run only (one batch row, no radio touched), list/detail/report.csv.
Synthetic fixtures only.
"""

from __future__ import annotations

import csv
import io

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import NO_CSRF_PATHS, OPEN_MUTATION_PATHS, hash_password
from app.ingest.radio_alias_import import ROW_COLUMNS
from app.models import Radio, RadioAliasCandidate, RadioImportBatch, RadioSighting, System, User
from tests.api.conftest import CSRF_HEADERS, bearer
from tests.conftest import FIXTURES

URL = "/api/admin/radios/import"
SIGHTING = FIXTURES / "radio_alias_sighting.csv"
SYSTEM_MAP = '{"ALPHA": "Alpha Net", "BETA": "skip"}'


def _seed(session: Session) -> int:
    system = System(name="Alpha Net")
    session.add(system)
    session.flush()
    radio = Radio(system_id=system.id, radio_id=1000001, alias="OLD_A1", alias_source="recorder")
    session.add(radio)
    session.commit()
    return radio.id


def _post(client: TestClient, headers: dict[str, str], **form: str):  # noqa: ANN202
    data = {"system_map": SYSTEM_MAP, "origin": "external monitor, test county", **form}
    return client.post(
        URL,
        headers=headers,
        data=data,
        files={"file": ("list.csv", SIGHTING.read_bytes(), "text/csv")},
    )


def test_the_route_keeps_csrf() -> None:
    assert URL not in NO_CSRF_PATHS and URL not in OPEN_MUTATION_PATHS


def test_guests_and_non_admins_are_refused(
    client: TestClient, session: Session, read_token: str, write_token: str
) -> None:
    _seed(session)
    assert _post(client, CSRF_HEADERS).status_code == 401
    assert _post(client, {}).status_code == 403  # no CSRF proof at all
    assert _post(client, bearer(read_token)).status_code == 403
    assert _post(client, bearer(write_token)).status_code == 403
    for path in (URL, f"{URL}/1", f"{URL}/1/report.csv"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers=bearer(read_token)).status_code == 403
    assert session.scalar(select(func.count()).select_from(RadioImportBatch)) == 0


def test_a_cookie_admin_needs_the_csrf_header(client: TestClient, session: Session) -> None:
    _seed(session)
    session.add(
        User(username="boss", display_name="Boss", password_hash=hash_password("pw-pw-pw-pw-1"), scopes=["admin"])
    )
    session.commit()
    login = client.post(
        "/api/auth/login", json={"username": "boss", "password": "pw-pw-pw-pw-1"}, headers=CSRF_HEADERS
    )
    assert login.status_code == 200
    assert _post(client, {}).status_code == 403
    assert _post(client, CSRF_HEADERS).status_code == 201


def test_a_dry_run_reports_and_changes_nothing(client: TestClient, session: Session, admin_token: str) -> None:
    radio_pk = _seed(session)
    response = _post(client, bearer(admin_token))
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "dry_run"
    assert body["origin"] == "external monitor, test county"
    assert body["source_format"] == "sighting_csv"
    assert body["system_map"] == {"ALPHA": "Alpha Net", "BETA": "skip"}
    assert body["created_by"] == "token:tests-admin"
    assert len(body["sha256"]) == 64 and body["rows"] == 10
    report = body["report"]
    assert "row_detail" not in report
    assert report["match"]["matched"] == 1 and report["match"]["not_heard"] == 3
    assert report["rows"]["skipped_by_system"] == {"BETA": 1}
    assert report["would_change"]["radios_created"] == 0

    session.expire_all()
    assert session.get(Radio, radio_pk).alias == "OLD_A1"
    assert session.scalar(select(func.count()).select_from(Radio)) == 1
    assert session.scalar(select(func.count()).select_from(RadioAliasCandidate)) == 0
    assert session.scalar(select(func.count()).select_from(RadioSighting)) == 0

    listing = client.get(URL, headers=bearer(admin_token)).json()
    assert listing["total"] == 1 and listing["items"][0]["id"] == body["id"]
    assert "report" not in listing["items"][0]
    detail = client.get(f"{URL}/{body['id']}", headers=bearer(admin_token)).json()
    assert detail["report"]["origin"] == "external monitor, test county"

    csv_response = client.get(f"{URL}/{body['id']}/report.csv", headers=bearer(admin_token))
    assert csv_response.status_code == 200
    assert csv_response.headers["content-type"].startswith("text/csv")
    lines = list(csv.reader(io.StringIO(csv_response.text)))
    assert tuple(lines[0]) == ROW_COLUMNS and len(lines) == 11
    assert client.get(f"{URL}/999999", headers=bearer(admin_token)).status_code == 404


def test_pairs_work_as_a_system_map(client: TestClient, session: Session, admin_token: str) -> None:
    _seed(session)
    response = _post(client, bearer(admin_token), system_map="ALPHA=Alpha Net\nBETA=skip")
    assert response.status_code == 201
    assert response.json()["system_map"] == {"ALPHA": "Alpha Net", "BETA": "skip"}


def test_bad_input_is_a_422(client: TestClient, session: Session, admin_token: str) -> None:
    _seed(session)
    headers = bearer(admin_token)
    assert _post(client, headers, system_map="").status_code == 422
    assert _post(client, headers, system_map="ALPHA").status_code == 422
    assert _post(client, headers, system_map='{"ALPHA": 3}').status_code == 422
    missing = _post(client, headers, system_map='{"ALPHA": "Nowhere"}')
    assert missing.status_code == 422 and "names no system" in missing.json()["detail"]
    assert _post(client, headers, format="unitrunker").status_code == 422
    junk = client.post(
        URL, headers=headers, data={"system_map": SYSTEM_MAP}, files={"file": ("x.csv", b"a,b\n1,2\n")}
    )
    assert junk.status_code == 422
    assert session.scalar(select(func.count()).select_from(RadioImportBatch)) == 0


# ---- commit and revert (T6) -----------------------------------------------------------


def _dry(client: TestClient, admin_token: str) -> int:
    response = _post(client, bearer(admin_token))
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_commit_and_revert_routes_keep_csrf() -> None:
    for path in (f"{URL}/1/commit", f"{URL}/1/revert"):
        assert path not in NO_CSRF_PATHS and path not in OPEN_MUTATION_PATHS


def test_commit_and_revert_are_admin_only(
    client: TestClient, session: Session, admin_token: str, read_token: str, write_token: str
) -> None:
    _seed(session)
    batch_id = _dry(client, admin_token)
    for action in ("commit", "revert"):
        path = f"{URL}/{batch_id}/{action}"
        assert client.post(path, headers=CSRF_HEADERS).status_code == 401
        assert client.post(path).status_code in (401, 403)
        assert client.post(path, headers=bearer(read_token)).status_code == 403
        assert client.post(path, headers=bearer(write_token)).status_code == 403
    session.expire_all()
    assert session.get(RadioImportBatch, batch_id).status == "dry_run"


def test_commit_then_revert_over_the_api(client: TestClient, session: Session, admin_token: str) -> None:
    radio_pk = _seed(session)
    headers = bearer(admin_token)
    batch_id = _dry(client, admin_token)

    assert client.post(f"{URL}/{batch_id}/revert", headers=headers).status_code == 409  # not committed
    committed = client.post(f"{URL}/{batch_id}/commit", headers=headers)
    assert committed.status_code == 200, committed.text
    body = committed.json()
    assert body["status"] == "committed" and body["committed_at"]
    assert body["report"]["commit"]["radios_changed"] == 1
    assert body["report"]["commit"]["by"] == "token:tests-admin"
    assert "records" not in body["report"]
    session.expire_all()
    radio = session.get(Radio, radio_pk)
    assert (radio.alias, radio.alias_source, radio.alias_batch_id) == ("UNIT_A1", "import", batch_id)
    assert radio.last_seen_at is None and radio.call_count == 0  # an outside report is not a hearing

    again = client.post(f"{URL}/{batch_id}/commit", headers=headers)
    assert again.status_code == 409 and "only a dry run" in again.json()["detail"]

    reverted = client.post(f"{URL}/{batch_id}/revert", headers=headers)
    assert reverted.status_code == 200 and reverted.json()["status"] == "reverted"
    session.expire_all()
    assert session.get(Radio, radio_pk).alias == "OLD_A1"
    assert session.scalar(select(func.count()).select_from(RadioSighting)) == 0
    assert client.post(f"{URL}/{batch_id}/revert", headers=headers).status_code == 409
    assert client.post(f"{URL}/999999/commit", headers=headers).status_code == 404
    assert client.post(f"{URL}/999999/revert", headers=headers).status_code == 404


def test_a_second_commit_of_the_same_list_needs_force(client: TestClient, session: Session, admin_token: str) -> None:
    _seed(session)
    headers = bearer(admin_token)
    first = _dry(client, admin_token)
    assert client.post(f"{URL}/{first}/commit", headers=headers).status_code == 200
    second = _dry(client, admin_token)
    refused = client.post(f"{URL}/{second}/commit", headers=headers)
    assert refused.status_code == 409
    assert refused.json()["duplicate_of"] == first
    assert "already committed" in refused.json()["detail"]
    forced = client.post(f"{URL}/{second}/commit", headers=headers, params={"force": "true"})
    assert forced.status_code == 200 and forced.json()["report"]["commit"]["forced"] is True


def test_a_drifted_plan_is_a_409(client: TestClient, session: Session, admin_token: str) -> None:
    radio_pk = _seed(session)
    headers = bearer(admin_token)
    batch_id = _dry(client, admin_token)
    response = client.patch(f"/api/radios/{radio_pk}", headers=headers, json={"alias": "OPERATOR"})
    assert response.status_code == 200, response.text
    drifted = client.post(f"{URL}/{batch_id}/commit", headers=headers, params={"force": "true"})
    assert drifted.status_code == 409
    assert "run a new dry run" in drifted.json()["detail"]
    drift = drifted.json()["drift"]
    assert drift["rows_changed"] == 1 and drift["now"][0]["outcome"] == "kept_manual"
    session.expire_all()
    assert session.get(RadioImportBatch, batch_id).status == "dry_run"
    assert session.get(Radio, radio_pk).alias == "OPERATOR"


def test_a_commit_that_stopped_part_way_shows_progress_and_resumes(
    client: TestClient, session: Session, admin_token: str, monkeypatch
) -> None:  # noqa: ANN001
    """T6b: commit runs a chunk of radios per transaction; a run that stopped part way shows
    ``progress`` (``status`` still ``dry_run``) and committing again finishes it."""
    import pytest

    from app.ingest import radio_alias_commit as rc
    from app.models import RadioImportChange

    system_id = session.get(Radio, _seed(session)).system_id
    session.add(Radio(system_id=system_id, radio_id=1000002))
    session.commit()
    headers = bearer(admin_token)
    batch_id = _dry(client, admin_token)

    real, calls = rc._apply_chunk, []

    def crash_second(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("killed")
        return real(*args, **kwargs)

    monkeypatch.setattr(rc, "_apply_chunk", crash_second)
    with pytest.raises(RuntimeError):
        rc.commit(session, batch_id, by="tests", chunk=1)
    session.rollback()
    monkeypatch.undo()

    detail = client.get(f"{URL}/{batch_id}", headers=headers).json()
    assert detail["status"] == "dry_run"
    assert detail["progress"]["state"] == "committing"
    assert (detail["progress"]["radios_done"], detail["progress"]["radios_total"]) == (1, 2)
    listed = {b["id"]: b for b in client.get(URL, headers=headers).json()["items"]}
    assert listed[batch_id]["progress"]["state"] == "committing"

    resumed = client.post(f"{URL}/{batch_id}/commit", headers=headers)
    assert resumed.status_code == 200, resumed.text
    body = resumed.json()
    assert body["status"] == "committed" and body["progress"] is None
    assert body["report"]["commit"]["resumed"] == 1
    session.expire_all()
    pks = set(session.scalars(select(RadioImportChange.radio_pk).where(RadioImportChange.batch_id == batch_id)))
    assert len(pks) == 2
    reverted = client.post(f"{URL}/{batch_id}/revert", headers=headers).json()
    assert reverted["status"] == "reverted" and reverted["progress"] is None
