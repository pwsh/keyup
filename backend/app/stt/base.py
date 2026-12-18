"""Backend protocol and shared errors.

A backend is a small synchronous object.  Synchronous on purpose: both implementations are
blocking (an httpx request, a CTranslate2 call), so the router runs them in a thread pool and
the async API layer stays free of engine-specific plumbing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel

from .types import TranscribeOptions, TranscriptResult

__all__ = [
    "BackendError",
    "BackendHealth",
    "BackendUnavailableError",
    "ModelNotInstalledError",
    "RequestTimeoutError",
    "STTBackend",
    "TranscriptionError",
]


class BackendHealth(BaseModel):
    """Outcome of a cheap liveness probe."""

    ok: bool
    latency_ms: float | None = None
    detail: str = ""


class BackendError(RuntimeError):
    """Base class for every failure raised by an STT backend.

    ``reached`` says whether the server *answered this request* (or accepted it and then sat
    on it past the deadline), as opposed to never being reachable at all.  The router needs
    the difference to tell an outage from a recording every backend chokes on: a refused
    connection says nothing about the audio, a read timeout on a server that is busily
    transcribing everybody else's calls says a great deal (``app.stt.router``).
    """

    #: the class default; an instance may say otherwise (see ``BackendUnavailableError``)
    reached: bool = False
    #: Is this failure about the *server* rather than the recording — HTTP 5xx, a refused
    #: or dropped connection, a server that gave up after its retries, a wrong key, a rate
    #: limit?  ``None`` derives it: a failure that never reached a server is an outage.  An
    #: outage-class failure is never evidence against the recording (``app.stt.router``).
    outage_class: bool | None = None
    #: Did the server (or the local decoder) positively reject *this input* — a 4xx bad
    #: request, a decode error — as opposed to failing in a way that could have been about
    #: anything (a read timeout)?  Only a definite rejection lets a lone backend fail a job
    #: for good (:meth:`app.stt.router.BackendRouter._request_specific`).
    definite: bool = False

    def __init__(
        self,
        message: str,
        *,
        backend: str = "",
        reached: bool | None = None,
        outage: bool | None = None,
        definite: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.backend = backend
        if reached is not None:
            self.reached = reached
        if outage is not None:
            self.outage_class = outage
        if definite is not None:
            self.definite = definite

    @property
    def outage(self) -> bool:
        """``True`` when this failure says nothing about the recording (see ``outage_class``)."""
        if self.outage_class is not None:
            return self.outage_class
        return not self.reached


class BackendUnavailableError(BackendError):
    """The backend could not be reached, or gave up after exhausting its retries.

    ``reached=True`` when every one of those retries got as far as the server (HTTP 5xx,
    a dropped response) rather than failing to connect.  Either way it is outage-class: a
    server answering 5xx is a server in trouble, whatever the file (2026-12-04: one server
    answered HTTP 500 to most requests for half an hour, and its stray successes made 297
    jobs look like bad recordings).
    """

    outage_class = True


class ModelNotInstalledError(BackendError):
    """The server is reachable but does not have the requested model.

    Speaches answers with HTTP 404 and a body like::

        {"detail": "Model 'Systran/faster-whisper-medium' is not installed locally.
                    You can download the model using `POST /v1/models`"}

    This is a configuration error, never a transient one, so the router must not retry or fail
    over on the assumption the next attempt will work — it disqualifies the backend instead.
    """

    outage_class = True

    def __init__(self, message: str, *, backend: str = "", model: str = "") -> None:
        super().__init__(message, backend=backend)
        self.model = model


class TranscriptionError(BackendError):
    """The backend was reachable but the transcription itself failed.

    A definite verdict on the input unless the raiser says otherwise: a 4xx bad request,
    a decode error, a missing file.  A 401/403/429 is raised with ``outage=True``.
    """

    reached = True
    definite = True


class RequestTimeoutError(TranscriptionError):
    """The server accepted the request and did not answer within the client's deadline.

    Raised at once rather than retried on the same server: the deadline is already scaled
    to the clip (``app.stt.worker.request_timeout_s``), so a server that used all of it on
    this file will very likely use all of it again, and each retry holds one of its slots
    for the whole deadline.  The router fails over to the next backend instead.

    Not ``definite``: a wedged server times out on every file, so a timeout on its own
    cannot tell "this file" from "this server".
    """

    definite = False


@runtime_checkable
class STTBackend(Protocol):
    """What the router needs from any speech-to-text engine."""

    name: str
    """Configured instance name, unique within a deployment (e.g. ``whisper``)."""

    kind: str
    """Implementation family: ``openai_compatible`` | ``faster_whisper_local`` | ``openvino_genai``."""

    model: str
    """Model identifier as the engine knows it."""

    concurrency: int
    """Maximum simultaneous in-flight transcriptions for this backend."""

    priority: int
    """Higher wins.  The router prefers the highest-priority healthy backend with a free slot."""

    def transcribe(self, path: str | Path, options: TranscribeOptions) -> TranscriptResult:
        """Transcribe one audio file.  Blocking; raises a :class:`BackendError` subclass."""
        ...

    def health(self) -> BackendHealth:
        """Cheap liveness + model-availability probe.  Must not raise."""
        ...
