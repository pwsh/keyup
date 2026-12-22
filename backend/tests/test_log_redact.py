"""URL-borne credentials never reach an access log line (app/log_redact.py)."""

from __future__ import annotations

import io
import logging
from pathlib import Path

import httpx
import pytest

from app.log_redact import HTTP_LOGGERS, MASK, RedactUrlCredentials, configure, install, redact

TOKEN = "Zq3_x-9aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789"


@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        (f"/api/feeds/{TOKEN}.rss", f"/api/feeds/{MASK}.rss"),
        (f"/api/feeds/{TOKEN}.atom?limit=5", f"/api/feeds/{MASK}.atom?limit=5"),
        (f"/api/calls/12/audio?feed={TOKEN}", f"/api/calls/12/audio?feed={MASK}"),
        (f"/api/calls/12/audio?raw=1&feed={TOKEN}&x=2", f"/api/calls/12/audio?raw=1&feed={MASK}&x=2"),
        ("/api/upload/flow?key=kup_secret", f"/api/upload/flow?key={MASK}"),
        ("/api/recorder/stream?instance=a&key=s3cret", f"/api/recorder/stream?instance=a&key={MASK}"),
        (f"/api/calls/1/audio?feed={TOKEN}&key=kup_x", f"/api/calls/1/audio?feed={MASK}&key={MASK}"),
        # left alone: the built-in feeds, the admin routes, look-alike parameter names
        ("/api/feeds/preset/emergency.rss", "/api/feeds/preset/emergency.rss"),
        ("/api/feeds/presets", "/api/feeds/presets"),
        ("/api/feeds/12/rotate", "/api/feeds/12/rotate"),
        ("/api/calls?monkey=1&feedback=2", "/api/calls?monkey=1&feedback=2"),
    ],
)
def test_redact(raw: str, masked: str) -> None:
    assert redact(raw) == masked


def test_the_uvicorn_access_record_is_masked_through_its_arguments() -> None:
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("192.0.2.5:1234", "GET", f"/api/feeds/{TOKEN}.rss", "1.1", 200), None,
    )  # fmt: skip
    assert RedactUrlCredentials().filter(record) is True
    line = record.getMessage()
    assert TOKEN not in line
    assert f"/api/feeds/{MASK}.rss" in line


def test_install_attaches_one_filter_to_each_uvicorn_logger(caplog) -> None:  # noqa: ANN001
    install()
    install()  # every start-up calls it; it must not stack
    for name in ("uvicorn.access", "uvicorn.error"):
        filters = [f for f in logging.getLogger(name).filters if isinstance(f, RedactUrlCredentials)]
        assert len(filters) == 1
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        logging.getLogger("uvicorn.error").info(
            '%s - "WebSocket %s" [accepted]', "192.0.2.5:1", "/api/recorder/stream?key=kup_zzz"
        )
    assert "kup_zzz" not in caplog.text
    assert f"key={MASK}" in caplog.text


# ------------------------------------------------- the process log (worker, CLI, API) ---


@pytest.fixture
def process_log():  # noqa: ANN201
    """``configure`` pointed at a buffer; the root and HTTP loggers put back afterwards."""
    root = logging.getLogger()
    http = [logging.getLogger(name) for name in HTTP_LOGGERS]
    before = (root.level, root.handlers[:], [logger.level for logger in http])
    stream = io.StringIO()
    root.handlers[:] = []  # not force=True, which would close the ones pytest installed
    configure("INFO", stream=stream)
    yield stream
    root.setLevel(before[0])
    root.handlers[:] = before[1]
    for logger, level in zip(http, before[2], strict=True):
        logger.setLevel(level)


def test_a_request_the_http_client_makes_is_not_logged(process_log) -> None:  # noqa: ANN001
    """httpx logs every request's full URL at INFO, and some carry a login or a token."""
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    client.get("https://api.example.test/owner/", params={"a": "feed", "u": "someone", "p": "hunter2"})
    client.post("https://hooks.example.test/services/T0KEN")
    logging.getLogger("app.worker").info("still here")
    text = process_log.getvalue()
    assert "still here" in text
    for secret in ("hunter2", "someone", "T0KEN", "HTTP Request"):
        assert secret not in text


def test_a_login_in_a_url_is_masked_wherever_it_is_logged(process_log) -> None:  # noqa: ANN001
    log = logging.getLogger("app.somewhere")
    url = httpx.URL("https://api.example.test/owner/?a=feed&u=someone&p=hunter2&feedId=9")
    log.warning("could not reach %s", url)  # not a str: masking the arguments would miss it
    try:
        raise RuntimeError(f"failed for {url}")
    except RuntimeError:
        log.exception("poll failed")
    text = process_log.getvalue()
    assert "hunter2" not in text and "someone" not in text
    assert text.count(f"u={MASK}&p={MASK}&feedId=9") >= 2


def test_every_process_configures_its_log_here() -> None:
    """A bare ``basicConfig`` is how the worker came to log a password."""
    app = Path(__file__).resolve().parents[1] / "app"
    found = {
        path.relative_to(app).as_posix()
        for path in app.rglob("*.py")
        if "logging.basicConfig(" in path.read_text()
    }
    # ov_server is a separate image that receives audio and requests nothing.
    assert found == {"log_redact.py", "stt/ov_server.py"}
