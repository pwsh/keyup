"""Per-system export destinations through the API, and the Calls flag rule that follows them.

* ``PATCH /systems/{id}`` sets and clears a system's own Broadcastify Calls account and
  OpenMHz destination; the keys are write-only (``*_set`` flags, never the value) and
  editing them needs an admin.
* ``export_bcfy_calls`` is held false on a conventional system's talkgroups — at ingest
  creation as well as on every directory write — **unless** the system carries its own
  Calls account.
* ``bcfy_slot`` is an ordinary talkgroup field.
* ``GET /admin/exports`` lists every system with what each service could do with it.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select

from app.models import System, Talkgroup
from tests.api.conftest import bearer
from tests.conftest import requires_db

pytestmark = requires_db


def _first_system(session) -> System:  # noqa: ANN001
    return session.scalars(select(System).order_by(System.id)).first()


def _talkgroups(client) -> dict[int, dict]:  # noqa: ANN001
    return {row["tgid"]: row for row in client.get("/api/talkgroups").json()["items"]}


# --------------------------------------------------------------------------------------
# the system's own destinations
# --------------------------------------------------------------------------------------


def test_a_system_takes_destinations_and_never_returns_the_keys(
    client, archive, session, admin_token, read_token  # noqa: ANN001, ARG001
) -> None:
    system = _first_system(session)
    response = client.patch(
        f"/api/systems/{system.id}",
        json={
            "bcfy_api_key": "own-bcfy-secret",
            "bcfy_system_id": "9001",
            "openmhz_short_name": "ownsys",
            "openmhz_api_key": "own-omhz-secret",
        },
        headers=bearer(admin_token),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["bcfy_system_id"] == "9001"
    assert body["bcfy_api_key_set"] is True
    assert body["has_bcfy_destination"] is True
    assert body["openmhz_short_name"] == "ownsys"
    assert body["openmhz_api_key_set"] is True
    assert body["has_openmhz_destination"] is True
    assert "own-bcfy-secret" not in response.text
    assert "own-omhz-secret" not in response.text

    listed = client.get("/api/systems", headers=bearer(read_token))
    assert "own-bcfy-secret" not in listed.text and "own-omhz-secret" not in listed.text
    session.expire_all()
    assert session.get(System, system.id).bcfy_api_key == "own-bcfy-secret"


def test_a_blank_key_keeps_the_stored_one_and_null_clears_it(
    client, archive, session, admin_token  # noqa: ANN001, ARG001
) -> None:
    system = _first_system(session)
    system.bcfy_api_key, system.bcfy_system_id = "kept", "9001"
    session.commit()

    kept = client.patch(
        f"/api/systems/{system.id}", json={"bcfy_api_key": ""}, headers=bearer(admin_token)
    )
    assert kept.json()["bcfy_api_key_set"] is True
    session.expire_all()
    assert session.get(System, system.id).bcfy_api_key == "kept"

    cleared = client.patch(
        f"/api/systems/{system.id}",
        json={"bcfy_api_key": None, "bcfy_system_id": None},
        headers=bearer(admin_token),
    )
    assert cleared.json()["bcfy_api_key_set"] is False
    assert cleared.json()["has_bcfy_destination"] is False
    session.expire_all()
    assert session.get(System, system.id).bcfy_api_key is None


def test_destinations_need_an_admin(client, archive, session, write_token) -> None:  # noqa: ANN001, ARG001
    system = _first_system(session)
    refused = client.patch(
        f"/api/systems/{system.id}", json={"bcfy_api_key": "x"}, headers=bearer(write_token)
    )
    assert refused.status_code == 403
    # …while a writer can still rename.
    renamed = client.patch(
        f"/api/systems/{system.id}", json={"description": "ok"}, headers=bearer(write_token)
    )
    assert renamed.status_code == 200


# --------------------------------------------------------------------------------------
# export_bcfy_calls follows the destination
# --------------------------------------------------------------------------------------


def test_a_conventional_system_with_its_own_account_may_tick_calls(
    client, archive, session, admin_token  # noqa: ANN001, ARG001
) -> None:
    system = _first_system(session)
    system.trunked = False
    session.commit()
    row = next(iter(_talkgroups(client).values()))

    held = client.patch(
        f"/api/talkgroups/{row['id']}", json={"export_bcfy_calls": True}, headers=bearer(admin_token)
    )
    assert held.json()["export_bcfy_calls"] is False

    client.patch(
        f"/api/systems/{system.id}",
        json={"bcfy_api_key": "own", "bcfy_system_id": "9001"},
        headers=bearer(admin_token),
    )
    allowed = client.patch(
        f"/api/talkgroups/{row['id']}",
        json={"export_bcfy_calls": True, "bcfy_slot": "12"},
        headers=bearer(admin_token),
    )
    assert allowed.json()["export_bcfy_calls"] is True
    assert allowed.json()["bcfy_slot"] == "12"

    copied = client.post(
        "/api/admin/talkgroups/export-flags/copy",
        json={"source": "export_broadcastify", "destination": "export_bcfy_calls", "all": True},
        headers=bearer(admin_token),
    ).json()
    assert copied["skipped_not_trunked"] == 0

    # Taking the account away holds every one of the system's Calls flags false again.
    client.patch(
        f"/api/systems/{system.id}", json={"bcfy_api_key": None}, headers=bearer(admin_token)
    )
    assert all(r["export_bcfy_calls"] is False for r in _talkgroups(client).values())


def test_ingest_creates_a_conventional_talkgroup_with_calls_held_off(session, settings) -> None:  # noqa: ANN001
    from app.ingest.service import upsert_talkgroup

    now = datetime.now(UTC)
    plain = System(name="Example NBFM", protocol="NBFM")
    owned = System(name="Example AM", protocol="AM", bcfy_api_key="k", bcfy_system_id="9")
    trunk = System(name="Example P25", protocol="P25 Phase 1")
    session.add_all([plain, owned, trunk])
    session.flush()

    assert upsert_talkgroup(session, plain.id, 1, alias=None, seen_at=now, settings=settings).export_bcfy_calls is False
    assert upsert_talkgroup(session, owned.id, 1, alias=None, seen_at=now, settings=settings).export_bcfy_calls is True
    assert upsert_talkgroup(session, trunk.id, 1, alias=None, seen_at=now, settings=settings).export_bcfy_calls is True
    session.commit()
    assert session.scalar(
        select(Talkgroup.export_bcfy_calls).where(Talkgroup.system_id == plain.id)
    ) is False


# --------------------------------------------------------------------------------------
# what the Exports page is told
# --------------------------------------------------------------------------------------


def test_the_exports_status_lists_every_system_with_its_destinations(
    client, archive, session, read_token  # noqa: ANN001, ARG001
) -> None:
    trunk = _first_system(session)
    trunk.protocol, trunk.trunked = "P25 Phase 1", None
    session.add(System(name="Example AM", protocol="AM", openmhz_short_name="s", openmhz_api_key="k"))
    session.commit()

    body = client.get("/api/admin/exports", headers=bearer(read_token)).json()
    rows = {row["name"]: row for row in body["export_systems"]}
    assert rows[trunk.name]["trunked"] is True
    assert rows["Example AM"]["trunked"] is False
    assert rows["Example AM"]["openmhz_destination"] is True
    assert rows["Example AM"]["bcfy_destination"] is False
    # The Calls list is unchanged: trunked systems only.
    assert [row["name"] for row in body["trunked_systems"]] == [trunk.name]
    assert "k" not in {str(v) for row in body["export_systems"] for v in row.values()}
