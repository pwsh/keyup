"""Credentials that travel in a URL, masked before the URL reaches a log line.

Three do, because the clients that use them cannot send a header:

* a feed's token is its path — ``/api/feeds/<token>.rss`` and ``.atom`` (app/api/feeds.py);
* the audio enclosure a feed signs carries it as ``?feed=<token>``;
* an ``upload``-scope API token rides as ``?key=`` on the upload routes and the recorder
  socket (``/api/upload/flow?key=kup_…``, ``/api/recorder/stream?key=…``).

uvicorn writes the full path and query of every request to ``uvicorn.access``, and of every
WebSocket handshake to ``uvicorn.error``; :class:`RedactUrlCredentials` rewrites those
records' arguments in place.  nginx does the same for its own access log with a ``map`` and
a ``log_format`` (frontend/nginx.conf); the two patterns are kept in step by hand, and
``tests/test_log_redact.py`` pins both.

The other direction is the requests this application *makes*.  Some of those URLs are
credentials too - the Broadcastify owner API takes its login as ``u=``/``p=``, a chat webhook
is its own secret - and httpx logs every request's full URL at INFO.  :func:`configure` is the
one way a process here sets up its log: it silences that line and masks a login in anything
else that quotes a URL, tracebacks included.
"""

from __future__ import annotations

import logging
import re
from typing import TextIO

#: What a masked value becomes.  Fixed, so a log line still shows *that* a credential was
#: sent (and which route), never which one.
MASK = "REDACTED"

#: ``/api/feeds/<token>.rss|atom``.  ``[^/?.]`` keeps the built-in ``/api/feeds/preset/…``
#: routes (a second path segment) and ``/api/feeds/presets`` (no extension) unmasked.
_FEED_PATH = re.compile(r"(/api/feeds/)[^/?.\s\"]+(\.(?:rss|atom))")
#: ``feed=``, ``key=`` and ``token=`` anywhere in a query string.
_QUERY = re.compile(r"([?&](?:feed|key|token)=)[^&#\s\"]*")


def redact(text: str) -> str:
    """``text`` with every URL-borne credential replaced by :data:`MASK`."""
    if "/api/feeds/" in text:
        text = _FEED_PATH.sub(rf"\g<1>{MASK}\g<2>", text)
    if "=" in text:
        text = _QUERY.sub(rf"\g<1>{MASK}", text)
    return text


class RedactUrlCredentials(logging.Filter):
    """Mask credentials in a record's string arguments (and its message, if it has none).

    Never drops a record.  The arguments are rewritten rather than the formatted message so
    uvicorn's own formatter — which colours the request line from ``args`` — keeps working.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and args:
            record.args = tuple(redact(a) if isinstance(a, str) else a for a in args)
        elif isinstance(args, dict) and args:
            record.args = {k: redact(v) if isinstance(v, str) else v for k, v in args.items()}
        elif isinstance(record.msg, str):
            record.msg = redact(record.msg)
        return True


#: The loggers uvicorn writes request URLs to: the access log, and the handshake line of a
#: WebSocket (``'%s - "WebSocket %s" [accepted]'``), which goes to ``uvicorn.error``.
UVICORN_LOGGERS = ("uvicorn.access", "uvicorn.error")


def install(loggers: tuple[str, ...] = UVICORN_LOGGERS) -> None:
    """Attach the filter to each logger, once.  Safe to call on every start-up."""
    for name in loggers:
        logger = logging.getLogger(name)
        if not any(isinstance(f, RedactUrlCredentials) for f in logger.filters):
            logger.addFilter(RedactUrlCredentials())


#: The HTTP client's own loggers: one INFO line per request, with the whole URL in it.
HTTP_LOGGERS = ("httpx", "httpcore")

#: Two INFO lines per run of every scheduled job, some of them each few seconds: nine tenths
#: of the worker's log.  A missed or failed run is a warning and is still written.
SCHEDULER_LOGGER = "apscheduler.executors"

#: A login in the query of a URL we requested.  Not part of :func:`redact`: no route of ours
#: takes one, and that pattern is shared with nginx and Caddy.
_LOGIN = re.compile(r"([?&](?:u|p|pw|user|username|password)=)[^&#\s\"]*", re.IGNORECASE)

FORMAT = "%(asctime)s %(levelname)-5.5s [%(name)s] %(message)s"


class RedactingFormatter(logging.Formatter):
    """Mask the finished line, so an argument that is not a string and a traceback count too."""

    def format(self, record: logging.LogRecord) -> str:
        return _LOGIN.sub(rf"\g<1>{MASK}", redact(super().format(record)))


def configure(level: int | str, *, stream: TextIO | None = None, force: bool = False) -> None:
    """``logging.basicConfig`` for every process of this application."""
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingFormatter(FORMAT))
    logging.basicConfig(level=level, handlers=[handler], force=force)
    for name in (*HTTP_LOGGERS, SCHEDULER_LOGGER):
        logging.getLogger(name).setLevel(logging.WARNING)
    install()


__all__ = [
    "HTTP_LOGGERS",
    "MASK",
    "UVICORN_LOGGERS",
    "RedactUrlCredentials",
    "RedactingFormatter",
    "configure",
    "install",
    "redact",
]
