"""Conventional systems on the exporters: per-system destinations, slots, AM, the Feed list.

A conventional system (NBFM or AM, ``systems.trunked`` false or inferred false) is never
sent to the *global* Broadcastify Calls or OpenMHz account — that account is the trunked
system's.  It may carry a destination of its own, and only then is it published, under
its own credentials (and, for Calls, each channel's own frequency-slot id).  Trunked
systems keep exactly the old behaviour unless they too set a destination of their own.

Nothing here touches the network: every client runs over an ``httpx.MockTransport``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from app.exporters import gate, ledger
from app.exporters.base import SkipCall, facts_for
from app.exporters.broadcastify import BroadcastifyClient, endpoint, metadata_fields
from app.exporters.openmhz import OpenMhzClient, form_fields
from app.exporters.worker import ExportWorker
from app.models import Call, CallExport, System, Talkgroup
from tests.conftest import requires_db
from tests.test_exporters import (  # noqa: F401 - fixtures are found by name
    _parts,
    enable,
    export_settings,
    seed_call,
)

pytestmark = requires_db

MARK_AGO = timedelta(minutes=5)


def _conventional(
    session,  # noqa: ANN001
    call: Call,
    *,
    protocol: str = "NBFM",
    bcfy: tuple[str, str] | None = None,
    openmhz: tuple[str, str] | None = None,
    slot: str | None = None,
    mode: str | None = "nbfm",
) -> System:
    """Move a seeded call and its talkgroup onto a conventional system, optionally with
    destinations of its own, and mark the call the way trunkd does."""
    system = System(name=f"Example {protocol} channels", protocol=protocol)
    if bcfy is not None:
        system.bcfy_api_key, system.bcfy_system_id = bcfy
    if openmhz is not None:
        system.openmhz_short_name, system.openmhz_api_key = openmhz
    session.add(system)
    session.flush()
    talkgroup = session.get(Talkgroup, call.talkgroup_id)
    talkgroup.system_id = system.id
    talkgroup.bcfy_slot = slot
    call.system_id = system.id
    if mode is not None:
        call.raw_meta = {"recorder": "trunkd", "mode": mode, "decoder": mode.upper()}
    session.commit()
    return system


def _mark() -> datetime:
    return datetime.now(UTC) - MARK_AGO


# --------------------------------------------------------------------------------------
# the model
# --------------------------------------------------------------------------------------


def test_a_destination_needs_both_halves() -> None:
    assert System(name="x").has_bcfy_destination is False
    assert System(name="x", bcfy_api_key="k").has_bcfy_destination is False
    assert System(name="x", bcfy_api_key="k", bcfy_system_id=" ").has_bcfy_destination is False
    assert System(name="x", bcfy_api_key="k", bcfy_system_id="77").has_bcfy_destination is True
    assert System(name="x", openmhz_api_key="k").has_openmhz_destination is False
    assert System(name="x", openmhz_api_key="k", openmhz_short_name="s").has_openmhz_destination is True


def test_an_am_system_is_not_trunked() -> None:
    assert System(name="x", protocol="AM").is_trunked is False


# --------------------------------------------------------------------------------------
# AM is analog
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_meta", "analog"),
    [
        ({"mode": "am", "decoder": "AM"}, True),
        ({"decoder": " Am "}, True),
        ({"mode": "nbfm"}, True),
        ({"mode": "digital", "decoder": "P25 Phase 1"}, False),
        ({"mode": "amateur"}, False),
    ],
)
def test_am_is_recognised_as_analog(raw_meta, analog) -> None:  # noqa: ANN001
    assert gate.is_analog_call(Call(raw_meta=raw_meta)) is analog


def test_the_sql_mark_recognises_am_too(session, tmp_path) -> None:  # noqa: ANN001
    calls = []
    for n, meta in enumerate([{"mode": "am", "decoder": "AM"}, {"mode": "digital"}]):
        call = seed_call(session, root=tmp_path, tgid=1701, file_path=f"20260901/am/{n}.mp3")
        call.raw_meta = meta
        calls.append(call)
    session.commit()
    found = set(session.scalars(select(Call.id).where(gate.analog_call_clause())).all())
    assert found == {calls[0].id}


def test_an_am_call_filed_under_a_trunked_system_is_refused_by_calls(
    session,
    export_settings,
    tmp_path,  # noqa: ANN001
) -> None:
    call = seed_call(session, root=tmp_path, tgid=1701)
    call.raw_meta = {"mode": "am", "decoder": "AM"}
    session.commit()

    assert gate.excluded_reason(session, call, export_settings, "broadcastify") == gate.NOT_TRUNKED
    assert ledger.discover(session, service="broadcastify", watermark=_mark(), settings=export_settings) == 0


# --------------------------------------------------------------------------------------
# Broadcastify Calls
# --------------------------------------------------------------------------------------


def test_a_conventional_system_without_a_destination_is_never_sent_to_calls(
    session,
    export_settings,
    tmp_path,  # noqa: ANN001
) -> None:
    call = seed_call(session, root=tmp_path, tgid=1701)
    _conventional(session, call, slot="12")

    assert gate.excluded_reason(session, call, export_settings, "broadcastify") == gate.NOT_TRUNKED
    assert ledger.discover(session, service="broadcastify", watermark=_mark(), settings=export_settings) == 0


def test_a_conventional_system_with_its_own_destination_is_discovered(
    session,
    export_settings,
    tmp_path,  # noqa: ANN001
) -> None:
    call = seed_call(session, root=tmp_path, tgid=1701)
    _conventional(session, call, bcfy=("own-bcfy-key", "9001"), slot="12")

    assert gate.excluded_reason(session, call, export_settings, "broadcastify") is None
    assert ledger.discover(session, service="broadcastify", watermark=_mark(), settings=export_settings) == 1


def test_a_conventional_channel_without_a_slot_is_skipped_with_a_reason(
    session,
    export_settings,
    tmp_path,  # noqa: ANN001
) -> None:
    call = seed_call(session, root=tmp_path, tgid=1701)
    _conventional(session, call, bcfy=("own-bcfy-key", "9001"), slot=None)

    # Discovered — the system has somewhere to go — and then refused per channel, so the
    # ledger says which channel is missing its slot.
    assert ledger.discover(session, service="broadcastify", watermark=_mark(), settings=export_settings) == 1
    assert gate.excluded_reason(session, call, export_settings, "broadcastify") == gate.NO_SLOT


def test_development_never_uses_a_systems_own_destination(
    session,
    export_settings,
    tmp_path,  # noqa: ANN001
) -> None:
    """Per-system accounts are production credentials; the sandbox has its own pair only."""
    dev = export_settings.model_copy(
        update={
            "broadcastify_environment": "development",
            "broadcastify_dev_api_key": "dev-key",
            "broadcastify_dev_system_id": "5",
        }
    )
    call = seed_call(session, root=tmp_path, tgid=1701)
    _conventional(session, call, bcfy=("own-bcfy-key", "9001"), slot="12")

    assert gate.excluded_reason(session, call, dev, "broadcastify") == gate.NOT_TRUNKED
    assert ledger.discover(session, service="broadcastify", watermark=_mark(), settings=dev) == 0


def test_a_conventional_call_registers_with_its_systems_key_and_the_channel_slot(
    session,
    export_settings,
    tmp_path,  # noqa: ANN001
) -> None:
    call = seed_call(session, root=tmp_path, tgid=1701)
    _conventional(session, call, bcfy=("own-bcfy-key", "9001"), slot="12")
    # The global slot is the global system's business and must not leak onto this one.
    settings = export_settings.model_copy(update={"broadcastify_slot": "99"})

    facts = facts_for(session, call, settings)
    assert facts is not None and facts.conventional is True
    fields = metadata_fields(facts, settings)
    assert fields["apiKey"] == "own-bcfy-key"
    assert fields["systemId"] == "9001"
    assert fields["tg"] == "12"
    assert "own-bcfy-key" not in repr(facts)

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(200, text="0 https://upload.example.test/one-time/abc?sig=x")
        return httpx.Response(200)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    BroadcastifyClient(settings, client=http).upload(facts, b"AAC")
    assert str(seen[0].url) == "https://api.broadcastify.test/call-upload"
    assert _parts(seen[0])["apiKey"] == "own-bcfy-key"
    assert _parts(seen[0])["tg"] == "12"


def test_the_client_refuses_a_conventional_call_with_nowhere_to_go(
    session,
    export_settings,
    tmp_path,  # noqa: ANN001
) -> None:
    """Defence in depth: the gate already said no, and the client says it again."""
    call = seed_call(session, root=tmp_path, tgid=1701)
    _conventional(session, call, slot="12")
    facts = facts_for(session, call, export_settings)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        raise AssertionError("nothing may be sent")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(SkipCall) as raised:
        BroadcastifyClient(export_settings, client=http).register(facts)
    assert raised.value.reason == gate.NOT_TRUNKED
    assert endpoint(export_settings, facts).configured() is False


def test_the_client_refuses_a_conventional_call_without_a_slot(
    session,
    export_settings,
    tmp_path,  # noqa: ANN001
) -> None:
    call = seed_call(session, root=tmp_path, tgid=1701)
    _conventional(session, call, bcfy=("own-bcfy-key", "9001"), slot=None)
    facts = facts_for(session, call, export_settings)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        raise AssertionError("nothing may be sent")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(SkipCall) as raised:
        BroadcastifyClient(export_settings, client=http).register(facts)
    assert raised.value.reason == gate.NO_SLOT


def test_a_trunked_call_is_exactly_as_before(session, export_settings, tmp_path) -> None:  # noqa: ANN001
    call = seed_call(session, root=tmp_path, tgid=1701)
    facts = facts_for(session, call, export_settings)
    assert facts.conventional is False

    fields = metadata_fields(facts, export_settings)
    assert (fields["apiKey"], fields["systemId"], fields["tg"]) == ("test-bcfy-key", "34", "1701")
    slotted = export_settings.model_copy(update={"broadcastify_slot": "99"})
    assert metadata_fields(facts, slotted)["tg"] == "99"
    # A talkgroup slot on a trunked channel is not read.
    session.get(Talkgroup, call.talkgroup_id).bcfy_slot = "12"
    session.commit()
    assert metadata_fields(facts_for(session, call, export_settings), export_settings)["tg"] == "1701"


def test_a_trunked_system_may_set_its_own_account(session, export_settings, tmp_path) -> None:  # noqa: ANN001
    call = seed_call(session, root=tmp_path, tgid=1701)
    system = session.get(System, call.system_id)
    system.bcfy_api_key, system.bcfy_system_id = "trunk-own-key", "4242"
    session.commit()

    fields = metadata_fields(facts_for(session, call, export_settings), export_settings)
    assert (fields["apiKey"], fields["systemId"], fields["tg"]) == ("trunk-own-key", "4242", "1701")


def test_a_system_destination_is_enough_without_a_global_account(
    session,
    export_settings,
    tmp_path,  # noqa: ANN001
) -> None:
    """No global key: only the systems that carry their own are discovered."""
    bare = export_settings.model_copy(update={"broadcastify_api_key": "", "broadcastify_system_id": ""})
    trunked = seed_call(session, root=tmp_path, tgid=1701)
    other = seed_call(session, root=tmp_path, tgid=1702, file_path="20260901/other/1.mp3")
    _conventional(session, other, bcfy=("own-bcfy-key", "9001"), slot="12")

    assert gate.excluded_reason(session, trunked, bare, "broadcastify") == gate.NO_DESTINATION
    assert gate.any_own_destination(session, "broadcastify", bare) is True
    assert ledger.discover(session, service="broadcastify", watermark=_mark(), settings=bare) == 1
    rows = session.scalars(select(CallExport.call_id)).all()
    assert rows == [other.id]


# --------------------------------------------------------------------------------------
# OpenMHz
# --------------------------------------------------------------------------------------


def test_openmhz_never_sends_conventional_traffic_to_the_global_system(
    session,
    export_settings,
    tmp_path,  # noqa: ANN001
) -> None:
    call = seed_call(session, root=tmp_path, tgid=1701)
    _conventional(session, call)

    assert gate.excluded_reason(session, call, export_settings, "openmhz") == gate.NOT_TRUNKED
    assert ledger.discover(session, service="openmhz", watermark=_mark(), settings=export_settings) == 0


def test_openmhz_sends_conventional_traffic_to_the_systems_own_destination(
    session,
    export_settings,
    tmp_path,  # noqa: ANN001
) -> None:
    call = seed_call(session, root=tmp_path, tgid=1701)
    _conventional(session, call, protocol="AM", mode="am", openmhz=("ownshort", "own-omhz-key"))

    assert gate.excluded_reason(session, call, export_settings, "openmhz") is None
    assert ledger.discover(session, service="openmhz", watermark=_mark(), settings=export_settings) == 1

    facts = facts_for(session, call, export_settings)
    assert form_fields(facts, export_settings)["api_key"] == "own-omhz-key"
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    OpenMhzClient(export_settings, client=http).upload(facts, b"M4A")
    assert str(seen[0].url) == "https://api.openmhz.test/ownshort/upload"


def test_openmhz_trunked_is_unchanged(session, export_settings, tmp_path) -> None:  # noqa: ANN001
    call = seed_call(session, root=tmp_path, tgid=1701)
    facts = facts_for(session, call, export_settings)
    assert form_fields(facts, export_settings)["api_key"] == "test-omhz-key"
    assert OpenMhzClient(export_settings).url_for(facts) == "https://api.openmhz.test/examplesys/upload"


def test_openmhz_client_refuses_conventional_with_nowhere_to_go(
    session,
    export_settings,
    tmp_path,  # noqa: ANN001
) -> None:
    call = seed_call(session, root=tmp_path, tgid=1701)
    _conventional(session, call)
    facts = facts_for(session, call, export_settings)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        raise AssertionError("nothing may be sent")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(SkipCall):
        OpenMhzClient(export_settings, client=http).upload(facts, b"M4A")


# --------------------------------------------------------------------------------------
# the worker, end to end
# --------------------------------------------------------------------------------------


def test_the_worker_runs_calls_on_a_system_destination_alone(
    session,
    export_settings,
    tmp_path,
    monkeypatch,  # noqa: ANN001
) -> None:
    """Global account blank, one conventional system with its own: it is uploaded there."""
    from app.db import SessionLocal
    from app.exporters import worker as worker_module

    monkeypatch.setattr(worker_module, "transcode_to_m4a", lambda *a, **k: b"AAC")
    bare = export_settings.model_copy(
        update={"broadcastify_api_key": "", "broadcastify_system_id": "", "broadcastify_skew_limit_s": 0.0}
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(200, text="0 https://upload.example.test/one-time/abc")
        return httpx.Response(200)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    built = ExportWorker(
        settings=bare,
        session_factory=SessionLocal,
        clients=[BroadcastifyClient(bare, client=http)],
        audio_root=tmp_path,
    )
    enable(session, "broadcastify")
    built.cycle()
    call = seed_call(session, root=tmp_path, tgid=1701)
    _conventional(session, call, bcfy=("own-bcfy-key", "9001"), slot="12")

    built.cycle()

    posts = [r for r in seen if r.method == "POST"]
    assert len(posts) == 1
    assert _parts(posts[0])["apiKey"] == "own-bcfy-key"
    assert _parts(posts[0])["tg"] == "12"
    session.expire_all()
    row = session.scalar(select(CallExport).where(CallExport.call_id == call.id))
    assert row is not None and row.status == "uploaded"


# --------------------------------------------------------------------------------------
# the Feed's own system list
# --------------------------------------------------------------------------------------


def test_the_feed_follows_the_calls_list_until_it_has_its_own(export_settings) -> None:  # noqa: ANN001
    calls = export_settings.model_copy(update={"export_broadcastify_systems": "1,2"})
    assert gate.systems_for(calls, "broadcastify_feed") == {1, 2}

    own = calls.model_copy(update={"export_broadcastify_feed_systems": "3"})
    assert gate.systems_for(own, "broadcastify_feed") == {3}
    assert gate.systems_for(own, "broadcastify") == {1, 2}

    every = calls.model_copy(update={"export_broadcastify_feed_systems": "all"})
    assert gate.systems_for(every, "broadcastify_feed") == set()


def test_the_feed_is_not_gated_on_trunked(session, export_settings, tmp_path) -> None:  # noqa: ANN001
    call = seed_call(session, root=tmp_path, tgid=1701)
    _conventional(session, call, protocol="AM", mode="am")
    assert gate.excluded_reason(session, call, export_settings, "broadcastify_feed") is None
