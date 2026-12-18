"""Uploaded recordings on disk that no call row names.  A report; nothing is deleted.

A push writes its file and then commits its row, so a crash between the two leaves audio the
archive cannot see.  The recorder was never told the call was stored and sends it again, so
an orphan is normally a spare copy — but "normally" is why this only reports: whether to
delete, or to ingest, is the operator's decision with the list in hand.

Deliberately narrow.  It reads ``AUDIO_ROOT/uploads/`` alone (a watched recording tree holds
files ingest refused on purpose), skips ``.incoming`` (:func:`app.audio.sweep_incoming`
clears that) and anything younger than a day, counts a processed copy as accounted for when
its recording is, and asks the database a second time about whatever it is about to report,
because ``keyup refile-audio`` renames a file a moment before its row says so.
"""

from __future__ import annotations

import os
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audio import INCOMING_DIR, PROCESSED_SUFFIX, UPLOADS_DIR
from app.config import Settings
from app.ingest.parser import AUDIO_SUFFIXES
from app.models import Call

__all__ = ["MIN_AGE_HOURS", "find_orphans"]

#: Younger files are left out: an upload in flight has a file and, for a moment, no row.
MIN_AGE_HOURS = 24.0

#: Paths asked about per query.
CHUNK = 1000


def _originals(rel: str) -> list[str]:
    """The ``file_path`` values that account for this file: itself, or a processed copy's source."""
    if not rel.endswith(PROCESSED_SUFFIX):
        return [rel]
    stem = rel.removesuffix(PROCESSED_SUFFIX)
    return [rel, *(stem + suffix for suffix in AUDIO_SUFFIXES)]


def _known(session: Session, paths: list[str]) -> set[str]:
    """Which of ``paths`` a call row accounts for, by ``file_path`` (a unique index)."""
    wanted = {rel: _originals(rel) for rel in paths}
    names = {name for candidates in wanted.values() for name in candidates}
    found = set(session.scalars(select(Call.file_path).where(Call.file_path.in_(names))))
    return {rel for rel, candidates in wanted.items() if found.intersection(candidates)}


def _files(root: Path, cutoff: float) -> Iterator[list[tuple[str, int]]]:
    """``(relative path, size)`` of every old audio file under ``uploads/``, in chunks."""
    batch: list[tuple[str, int]] = []
    for directory, names, files in os.walk(root / UPLOADS_DIR):
        here = Path(directory).relative_to(root)
        names[:] = sorted(name for name in names if str(here / name) != INCOMING_DIR)
        for name in sorted(files):
            if not name.lower().endswith(AUDIO_SUFFIXES):
                continue
            try:
                stat = os.stat(os.path.join(directory, name))
            except OSError:
                continue  # moved or deleted since the listing
            if stat.st_mtime > cutoff:
                continue
            batch.append((str(here / name), stat.st_size))
            if len(batch) >= CHUNK:
                yield batch
                batch = []
    if batch:
        yield batch


def find_orphans(
    session: Session,
    settings: Settings,
    *,
    older_than_hours: float = MIN_AGE_HOURS,
    limit: int = 200,
) -> dict[str, Any]:
    """Count the orphans and list the first ``limit``.  Reads only."""
    root = Path(settings.audio_root)
    cutoff = time.time() - max(0.0, older_than_hours) * 3600.0
    scanned = 0
    suspects: dict[str, int] = {}
    for batch in _files(root, cutoff):
        scanned += len(batch)
        known = _known(session, [rel for rel, _ in batch])
        session.rollback()  # no snapshot held across a walk that can take minutes
        suspects.update({rel: size for rel, size in batch if rel not in known})

    orphans: dict[str, int] = {}
    paths = list(suspects)
    for start in range(0, len(paths), CHUNK):
        chunk = paths[start : start + CHUNK]
        known = _known(session, chunk)
        # ``processed_path`` has no index, so it is asked only about the copies left over.
        copies = [rel for rel in chunk if rel.endswith(PROCESSED_SUFFIX) and rel not in known]
        if copies:
            known |= set(
                session.scalars(select(Call.processed_path).where(Call.processed_path.in_(copies)))
            )
        session.rollback()
        orphans.update(
            {rel: suspects[rel] for rel in chunk if rel not in known and (root / rel).exists()}
        )

    return {
        "root": str(root / UPLOADS_DIR),
        "older_than_hours": older_than_hours,
        "scanned": scanned,
        "orphans": len(orphans),
        #: zero-byte files: a name that was reserved and never written to
        "empty": sum(1 for size in orphans.values() if not size),
        "bytes": sum(orphans.values()),
        "by_day": dict(
            sorted(Counter("/".join(rel.split("/")[1:4]) for rel in orphans).items())
        ),
        "files": [{"path": rel, "bytes": size} for rel, size in list(orphans.items())[:limit]],
    }
