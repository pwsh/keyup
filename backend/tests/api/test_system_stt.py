"""A system's transcription settings and default audio profile through ``PATCH /systems/{id}``."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import AudioProfile, System
from tests.api.conftest import bearer
from tests.conftest import requires_db

pytestmark = requires_db


@pytest.fixture
def example(client, archive) -> dict:  # noqa: ANN001, ARG001
    return next(row for row in client.get("/api/systems").json() if row["name"] == "Example System")


@pytest.fixture
def airband_profile(session) -> int:  # noqa: ANN001
    from app.seed import seed_audio_profiles

    seed_audio_profiles(session)
    session.commit()
    return session.scalar(select(AudioProfile.id).where(AudioProfile.name == "AM airband"))


def test_a_system_reads_as_nothing_set_by_default(example) -> None:  # noqa: ANN001
    assert example["stt_prompt_lead"] is None
    assert example["stt_vocabulary"] is None
    assert example["stt_global_vocabulary"] is True
    assert example["stt_hotwords"] is None
    assert example["default_audio_profile_id"] is None
    assert example["default_audio_profile_name"] is None


def test_the_stt_settings_round_trip(client, session, example, airband_profile, write_token) -> None:  # noqa: ANN001
    response = client.patch(
        f"/api/systems/{example['id']}",
        json={
            "stt_prompt_lead": "  air traffic control radio ",
            "stt_vocabulary": "squawk, runway",
            "stt_global_vocabulary": False,
            "stt_hotwords": "Approach",
            "default_audio_profile_id": airband_profile,
        },
        headers=bearer(write_token),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["stt_prompt_lead"] == "air traffic control radio"
    assert body["stt_vocabulary"] == "squawk, runway"
    assert body["stt_global_vocabulary"] is False
    assert body["stt_hotwords"] == "Approach"
    assert body["default_audio_profile_id"] == airband_profile
    assert body["default_audio_profile_name"] == "AM airband"

    # blank text clears; the switch is untouched when absent
    cleared = client.patch(
        f"/api/systems/{example['id']}",
        json={"stt_prompt_lead": "", "default_audio_profile_id": None},
        headers=bearer(write_token),
    ).json()
    assert cleared["stt_prompt_lead"] is None
    assert cleared["default_audio_profile_id"] is None
    assert cleared["stt_global_vocabulary"] is False
    session.expire_all()
    assert session.get(System, example["id"]).stt_prompt_lead is None


def test_an_unknown_default_profile_is_refused(client, example, write_token) -> None:  # noqa: ANN001
    response = client.patch(
        f"/api/systems/{example['id']}",
        json={"default_audio_profile_id": 424242},
        headers=bearer(write_token),
    )
    assert response.status_code == 422
    assert "no audio profile 424242" in response.json()["detail"]


def test_the_global_vocabulary_switch_cannot_be_null(client, example, write_token) -> None:  # noqa: ANN001
    response = client.patch(
        f"/api/systems/{example['id']}", json={"stt_global_vocabulary": None}, headers=bearer(write_token)
    )
    assert response.status_code == 422


def test_a_profile_a_system_defaults_to_cannot_be_deleted(  # noqa: ANN001
    client, session, example, admin_token
) -> None:
    created = client.post(
        "/api/admin/audio/profiles",
        json={"name": "Hiss", "chain": [{"kind": "highpass", "params": {"f": 300}}]},
        headers=bearer(admin_token),
    ).json()
    session.get(System, example["id"]).default_audio_profile_id = created["id"]
    session.commit()

    response = client.delete(f"/api/admin/audio/profiles/{created['id']}", headers=bearer(admin_token))
    assert response.status_code == 409
    assert "system" in response.json()["detail"]


# --------------------------------------------------------------------------------------
# keyup system-stt
# --------------------------------------------------------------------------------------


def test_the_cli_sets_and_clears_a_systems_stt_settings(session) -> None:  # noqa: ANN001
    import json

    from typer.testing import CliRunner

    from app.cli import app as cli
    from app.seed import seed_audio_profiles

    seed_audio_profiles(session)
    session.add(System(name="Example Airband", protocol="AM"))
    session.commit()

    result = CliRunner().invoke(
        cli,
        [
            "system-stt", "Example Airband",
            "--lead", "air traffic control radio",
            "--vocabulary", "squawk, runway",
            "--no-global-vocabulary",
            "--hotwords", "Approach",
            "--default-profile", "AM airband",
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    shown = json.loads(result.output)
    assert shown["stt_prompt_lead"] == "air traffic control radio"
    assert shown["default_audio_profile"] == "AM airband"

    session.expire_all()
    row = session.scalars(select(System).where(System.name == "Example Airband")).one()
    assert (row.stt_vocabulary, row.stt_global_vocabulary, row.stt_hotwords) == ("squawk, runway", False, "Approach")
    assert row.default_audio_profile_id is not None

    cleared = CliRunner().invoke(
        cli, ["system-stt", "Example Airband", "--lead", "", "--default-profile", "", "--global-vocabulary"]
    )
    assert cleared.exit_code == 0, cleared.output
    session.expire_all()
    row = session.get(System, row.id)
    assert (row.stt_prompt_lead, row.default_audio_profile_id, row.stt_global_vocabulary) == (None, None, True)

    # just the name: shows the settings and changes nothing
    shown = CliRunner().invoke(cli, ["system-stt", "Example Airband"])
    assert shown.exit_code == 0 and json.loads(shown.output)["stt_vocabulary"] == "squawk, runway"

    assert CliRunner().invoke(cli, ["system-stt", "No Such System"]).exit_code == 2
    assert CliRunner().invoke(cli, ["system-stt", "Example Airband", "--default-profile", "Nope"]).exit_code == 2
