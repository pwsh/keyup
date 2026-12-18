"""Which worker process holds a job, and whether that process is still alive.

A claimed job is a row marked ``running`` with the claimer's name in ``locked_by``.  When
the process dies, nothing on the row says so; the stale reapers only find out once
``locked_at`` is old enough (10 minutes for transcription, 30 for audio).  A restarted worker
cannot simply take every ``running`` row either: a second ``--stt-only`` worker on another
host may be working on some of them right now.

So each worker process has a name of its own (:data:`PROCESS_MARK` in it, a random token
after it) and holds a session-level advisory lock on that name, on a connection used for
nothing else.  PostgreSQL drops the lock the moment the connection goes, however the process
ended.  :func:`dead_owners` reads the names on the ``running`` rows and tries each lock: one
it can take belongs to nobody.

Names without the mark — an older build, a test, a command run by hand — hold no lock and
are never judged here; their jobs are the stale reapers' to recover, as before.
"""

from __future__ import annotations

import logging
import os
import secrets
import socket
import threading
import zlib

import psycopg
from sqlalchemy import func, select, union
from sqlalchemy.orm import Session

from app.models import AudioJob, TranscriptionJob

log = logging.getLogger("app.worker_presence")

__all__ = ["PRESENCE_LOCK_CLASS", "PROCESS_MARK", "Presence", "dead_owners", "owner_name"]

#: ``pg_advisory_lock(4249, crc32(name))``.  4242-4248 are taken (app/services/pages.py).
PRESENCE_LOCK_CLASS = 4249
#: in every name that is backed by a lock, and in no other
PROCESS_MARK = "#"

#: the presence this process holds, once it holds one
_held: Presence | None = None


def _key(name: str) -> int:
    """The name as the signed 32-bit integer an advisory lock takes."""
    value = zlib.crc32(name.encode())
    return value - (1 << 32) if value >= 1 << 31 else value


class Presence:
    """This process' name and the advisory lock that says it is alive."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.name = f"{socket.gethostname()}:{os.getpid()}{PROCESS_MARK}{secrets.token_hex(4)}"
        self._conn: psycopg.Connection | None = None
        self._lock = threading.Lock()

    def ensure(self) -> None:
        """Take the lock, or take it again if its connection was lost.  Raises when it cannot."""
        global _held
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.execute("SELECT 1")
                    return
                except psycopg.Error:
                    log.warning("worker presence: connection lost; taking the lock again")
                    self._drop()
            conn = psycopg.connect(self.dsn, autocommit=True, application_name="keyup-worker-presence")
            try:
                conn.execute("SELECT pg_advisory_lock(%s, %s)", (PRESENCE_LOCK_CLASS, _key(self.name)))
            except BaseException:
                conn.close()
                raise
            self._conn = conn
        _held = self

    def renew(self) -> None:
        """:meth:`ensure`, for a presence that was taken before; otherwise nothing."""
        if self._conn is not None:
            self.ensure()

    def _drop(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def close(self) -> None:
        global _held
        with self._lock:
            self._drop()
        if _held is self:
            _held = None


def owner_name() -> str:
    """What a queue worker in this process writes to ``locked_by``.

    The process' own name while it holds its presence lock, and the unmarked
    ``host:thread`` otherwise, so that no row ever claims a lock nobody took.
    """
    held = _held
    return held.name if held is not None else f"{socket.gethostname()}:{threading.get_ident()}"


def dead_owners(session: Session) -> list[str]:
    """The marked names on ``running`` jobs whose process is gone.  Ends the transaction."""
    mine = _held.name if _held is not None else None
    running = union(
        *(
            select(model.locked_by).where(
                model.status == "running", model.locked_by.contains(PROCESS_MARK, autoescape=True)
            )
            for model in (TranscriptionJob, AudioJob)
        )
    )
    names = sorted(name for name in session.execute(running).scalars() if name != mine)
    dead = [
        name
        for name in names
        if session.scalar(select(func.pg_try_advisory_xact_lock(PRESENCE_LOCK_CLASS, _key(name))))
    ]
    session.rollback()  # which releases them
    return dead
