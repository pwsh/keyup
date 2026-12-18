"""``keyup orphan-audio``: uploaded recordings on disk that no call row names."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app.config import Settings
from app.models import Call, System
from app.orphan_audio import find_orphans
from tests.conftest import TEST_DATABASE_URL, requires_db

pytestmark = requires_db

DAY = "uploads/2026/08/29/ab"


@pytest.fixture
def audio_settings(tmp_path) -> Settings:  # noqa: ANN001
    return Settings(_env_file=None, database_url=TEST_DATABASE_URL, audio_root=tmp_path)


def put(root: Path, rel: str, *, hours_old: float = 48, data: bytes = b"audio") -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    stamp = time.time() - hours_old * 3600
    os.utime(path, (stamp, stamp))
    return rel


def row(session, rel: str, *, processed: str | None = None) -> None:  # noqa: ANN001
    system = session.query(System).first() or System(name="Example System")
    session.add(system)
    session.flush()
    at = datetime(2026, 8, 29, 9, 3, tzinfo=UTC)
    session.add(
        Call(
            system_id=system.id,
            talkgroup_ids=[],
            recorded_at=at,
            started_at=at,
            started_local=at.replace(tzinfo=None),
            ended_at=at + timedelta(seconds=3),
            duration_s=3,
            file_path=rel,
            file_name=Path(rel).name,
            processed_path=processed,
        )
    )
    session.commit()


def test_only_an_old_upload_with_no_row_is_reported(session, audio_settings, tmp_path) -> None:  # noqa: ANN001
    row(session, put(tmp_path, f"{DAY}/kept.mp3"))
    put(tmp_path, f"{DAY}/kept.proc.mp3")  # the processed copy of a call we have
    row(session, put(tmp_path, f"{DAY}/moved.mp3"), processed=f"{DAY}/elsewhere.proc.mp3")
    put(tmp_path, f"{DAY}/elsewhere.proc.mp3")  # named by processed_path alone
    put(tmp_path, f"{DAY}/fresh.mp3", hours_old=1)  # may be an upload still in flight
    put(tmp_path, "uploads/.incoming/ff/body.mp3")  # the incoming sweep's business
    put(tmp_path, "Example/20260829_090300.mp3")  # a watched tree: ingest's business
    put(tmp_path, f"{DAY}/notes.txt")
    lost = put(tmp_path, f"{DAY}/lost.mp3", data=b"12345678")
    empty = put(tmp_path, f"{DAY}/reserved.m4a", data=b"")

    report = find_orphans(session, audio_settings)

    assert [item["path"] for item in report["files"]] == [lost, empty]
    assert (report["orphans"], report["empty"], report["bytes"]) == (2, 1, 8)
    assert report["by_day"] == {"2026/08/29": 2}


def test_it_deletes_nothing_and_caps_the_list(session, audio_settings, tmp_path) -> None:  # noqa: ANN001
    for n in range(5):
        put(tmp_path, f"{DAY}/lost-{n}.mp3")
    before = sorted(tmp_path.rglob("*"))
    report = find_orphans(session, audio_settings, limit=2)
    assert report["orphans"] == 5
    assert len(report["files"]) == 2
    assert sorted(tmp_path.rglob("*")) == before


def test_a_row_written_while_the_scan_ran_is_not_an_orphan(session, audio_settings, tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """``refile-audio`` renames a file and commits its row a batch later: look twice."""
    from app import orphan_audio

    rel = put(tmp_path, f"{DAY}/moving.mp3")
    real = orphan_audio._known  # noqa: SLF001
    asked: list[int] = []

    def known(db, paths):  # noqa: ANN001, ANN202
        asked.append(len(paths))
        found = real(db, paths)
        if len(asked) == 1:
            row(session, rel)
        return found

    monkeypatch.setattr(orphan_audio, "_known", known)
    assert find_orphans(session, audio_settings)["orphans"] == 0
    assert len(asked) == 2


def test_the_command_prints_the_report(session, audio_settings, tmp_path, monkeypatch) -> None:  # noqa: ANN001
    from app import cli

    put(tmp_path, f"{DAY}/lost.mp3")
    monkeypatch.setattr(cli, "get_settings", lambda: audio_settings)
    result = CliRunner().invoke(cli.app, ["orphan-audio"])
    assert result.exit_code == 0, result.output
    assert f"{DAY}/lost.mp3" in result.output
    assert (tmp_path / DAY / "lost.mp3").exists()
