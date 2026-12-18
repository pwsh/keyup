"""A readable transcript of the filtered calls: plain text and printable HTML.

The incident-review export.  Somebody reviewing a response after the fact picks a window
and the talkgroups that carried it, and wants to hand a person — not a pipeline — what was
said.  ``transcripts.json`` in the audio bundle is for machines; this is for reading.

Rules the output keeps:

* **Oldest first**, whatever sort the page uses: a transcript is read in the order things
  happened.
* **Every call gets a line**, text or not.  A call with no text says why in words, so a
  silent gap in the transcript is never mistaken for silence on the air.
* **The CSV export's visibility**: rows come from :func:`app.exports._iter_rows`, so a
  guest's transcript leaves out the talkgroups hidden from guests and redacts radio labels
  by ``guest_radio_visibility`` exactly as the CSV does.
* Times are local (``TZ``).  When the window crosses midnight every line carries its date,
  so times never look out of order.
"""

from __future__ import annotations

import html
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, tzinfo
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import Label

from app.api.filters import CALL_COLUMNS, CallFilters, base_call_select, resolve_filter_sets
from app.models import Call

#: The ``CallFilters`` fields the header spells out under "Filters", in words.  The window
#: and the talkgroups have their own header lines; sort never changes which calls these are.
_FILTER_WORDS: dict[str, str] = {
    "q": "search",
    "system": "system",
    "site": "site",
    "category": "category",
    "agency": "agency",
    "radio": "radio",
    "unit": "unit",
    "call_type": "call type",
    "kind": "addressed to",
    "emergency": "emergency",
    "encrypted": "encrypted",
    "tone_detected": "tone",
    "alert": "page",
    "paged": "paged",
    "has_audio": "has audio",
    "min_duration": "at least (s)",
    "max_duration": "at most (s)",
    "transcript_status": "transcript",
    "quality": "quality",
    "tag": "tag",
    "starred": "starred",
    "patch": "patch",
    "conversation": "conversation",
    "time_from": "from time of day",
    "time_to": "to time of day",
    "dow": "day of week",
}

#: The keys a transcript row carries — a slim copy of the denormalized call row, so a long
#: window costs a few small dicts per call rather than the whole ``CALL_COLUMNS`` row.
_ROW_KEYS = (
    "id",
    "started_at",
    "started_local",
    "duration_s",
    "tgid",
    "talkgroup_alias",
    "talkgroup_alias_at_record",
    "patch_label",
    "patch_id",
    "kind",
    "target_radio_label",
    "radio_label",
    "transcript_text",
    "transcript_status",
    "encrypted",
    "audio_state",
)

PRINT_CSS = """
body { font: 14px/1.45 system-ui, sans-serif; margin: 2rem auto; max-width: 60rem; color: #111; }
h1 { font-size: 1.3rem; margin: 0 0 .5rem; }
dl.header { display: grid; grid-template-columns: max-content 1fr; gap: .15rem 1rem; margin: 0 0 1.5rem; }
dl.header dt { font-weight: 600; }
dl.header dd { margin: 0; }
ol.calls { list-style: none; padding: 0; margin: 0; }
ol.calls li { display: grid; grid-template-columns: max-content max-content max-content max-content 1fr;
  gap: 0 .9rem; padding: .3rem 0; border-top: 1px solid #ddd; break-inside: avoid; }
ol.calls a { color: inherit; font-variant-numeric: tabular-nums; }
.tg { font-weight: 600; }
.dur { color: #555; font-variant-numeric: tabular-nums; }
.none { color: #666; font-style: italic; }
@page { margin: 15mm; }
@media print {
  body { margin: 0; max-width: none; font-size: 10.5pt; }
  ol.calls a { text-decoration: none; }
}
@media (max-width: 40rem) {
  ol.calls li { grid-template-columns: max-content 1fr; }
  ol.calls li .text { grid-column: 1 / -1; }
}
"""


@dataclass(frozen=True)
class TranscriptHeader:
    window_from: datetime | None
    window_to: datetime | None
    #: ``(label, calls)``, busiest first.
    talkgroups: list[tuple[str, int]]
    filters_text: str
    call_count: int
    generated_at: datetime
    tz_name: str = ""
    #: ``EXPORT_MAX_ROWS`` cut the transcript at this many calls; ``None`` when it is whole.
    capped_at: int | None = None

    @property
    def multi_day(self) -> bool:
        """The window crosses a local midnight, so each line needs its date."""
        if self.window_from is None or self.window_to is None:
            return False
        return self.window_from.date() != self.window_to.date()


# --------------------------------------------------------------------------------------
# rows
# --------------------------------------------------------------------------------------


def iter_transcript_rows(
    session: Session, f: CallFilters, limit: int | None = None
) -> Iterator[Mapping[str, Any]]:
    """The export's rows (same filters, same visibility), oldest first.

    ``transcript_text`` is the primary transcript — a person's correction once there is
    one, because an edit writes it back to ``calls.transcript_text``.
    """
    from app.exports import _iter_rows  # noqa: PLC0415 - exports imports this module

    for row in _iter_rows(session, f.replace(sort="started_at"), limit):
        yield {key: row.get(key) for key in _ROW_KEYS}


def no_text_reason(row: Mapping[str, Any]) -> str:
    """Why a call has no text, in words a reader understands."""
    status = row.get("transcript_status") or "pending"
    if row.get("encrypted"):
        return "encrypted"
    if status in ("done", "empty"):
        return "no speech"
    if status == "failed":
        return "transcription failed"
    if (row.get("audio_state") or "present") != "present":
        return "no audio"
    if status == "skipped":
        return "not transcribed"
    return "not transcribed yet"


def _one_line(value: Any) -> str:
    """Whitespace runs, newlines included, folded to one space: a label from recorder
    metadata must not split a call's line in two."""
    return " ".join(str(value).split())


def talkgroup_label(row: Mapping[str, Any]) -> str:
    """The talkgroup's alias, else what it was called when recorded, else its number."""
    return _one_line(_talkgroup_label(row)) or "unknown talkgroup"


def _talkgroup_label(row: Mapping[str, Any]) -> str:
    for key in ("talkgroup_alias", "talkgroup_alias_at_record"):
        value = row.get(key)
        if value:
            return str(value)
    if row.get("patch_id") and row.get("patch_label"):
        return str(row["patch_label"])
    if row.get("tgid") is not None:
        return str(row["tgid"])
    if row.get("kind") == "unit":
        target = row.get("target_radio_label")
        return f"private call to {target}" if target else "private call"
    return "unknown talkgroup"


def radio_label(row: Mapping[str, Any]) -> str:
    value = _one_line(row.get("radio_label") or "")
    return value or "unknown radio"


def local_time(row: Mapping[str, Any], tz: tzinfo) -> datetime | None:
    """When the call started, as naive local time."""
    if row.get("started_local") is not None:
        return row["started_local"]
    started = row.get("started_at")
    if started is None:
        return None
    return started.astimezone(tz).replace(tzinfo=None)


def call_text(row: Mapping[str, Any]) -> str | None:
    text = " ".join((row.get("transcript_text") or "").split())
    return text or None


# --------------------------------------------------------------------------------------
# header
# --------------------------------------------------------------------------------------


def _words(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list | tuple):
        return ", ".join(_words(v) for v in value)
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    return str(value)


def filters_in_words(f: CallFilters) -> str:
    echo = f.echo()
    parts = []
    for key, word in _FILTER_WORDS.items():
        if key in echo:
            value = echo[key]
            parts.append(f'{word}: "{value}"' if key == "q" else f"{word}: {_words(value)}")
    if f.ids:
        parts.append(f"hand-picked: {len(f.ids)} calls")
    return "; ".join(parts) or "none"


def _column_name(column: Any) -> str:
    return getattr(column, "name", None) or column.key


#: What the header groups by: every column the talkgroup label is built from, plus the far
#: end's columns a guest's "private call to …" label is redacted from.
_LABEL_KEYS = (
    "talkgroup_alias",
    "talkgroup_alias_at_record",
    "patch_id",
    "patch_label",
    "tgid",
    "kind",
    "target_radio_label",
    "target_unit_id",
    "target_radio_alias",
    "target_radio_alias_source",
    "target_radio_number",
)
_LABEL_COLUMNS = [c for c in CALL_COLUMNS if _column_name(c) in _LABEL_KEYS]


def pin_window(f: CallFilters, now: datetime | None = None) -> CallFilters:
    """``f`` with an open window closed at ``now``.

    The transcript reads the matching set more than once (the header, the lines; the bundle
    a few more).  With no ``date_to`` a call recorded in between would be counted by one
    read and missing from another; pinned, every read is the same set.
    """
    if f.date_to is not None:
        return f
    return f.replace(date_to=now or datetime.now(UTC))


def transcript_header(
    session: Session, f: CallFilters, tz: tzinfo, limit: int | None = None
) -> TranscriptHeader:
    """One aggregate query over the same filtered, visibility-applied set as the lines:
    calls per talkgroup label, and the first and last start — no row is read for it.

    ``limit`` is the cap the lines will be cut at; past it the header says so, rather than
    the transcript silently dropping calls.
    """
    from app.runtime_settings import effective_settings  # noqa: PLC0415
    from app.services.visibility import redact_call_mapping  # noqa: PLC0415

    f = resolve_filter_sets(session, f)
    group = [c.element if isinstance(c, Label) else c for c in _LABEL_COLUMNS]
    stmt = base_call_select(
        f,
        *_LABEL_COLUMNS,
        func.count().label("calls"),
        func.min(Call.started_local).label("first"),
        func.max(Call.started_local).label("last"),
    ).group_by(*group)
    guest = effective_settings(session) if f.guest_radio else None
    counts: Counter[str] = Counter()
    first: datetime | None = None
    last: datetime | None = None
    total = 0
    for row in session.execute(stmt):
        data = dict(row._mapping)
        if guest is not None:
            data = redact_call_mapping(data, guest)
        counts[talkgroup_label(data)] += data["calls"]
        total += data["calls"]
        if data["first"] is not None and (first is None or data["first"] < first):
            first = data["first"]
        if data["last"] is not None and (last is None or data["last"] > last):
            last = data["last"]

    def local(value: datetime | None) -> datetime | None:
        return value.astimezone(tz).replace(tzinfo=None) if value is not None else None

    talkgroups = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return TranscriptHeader(
        window_from=local(f.date_from) or first,
        window_to=local(f.date_to) or last,
        talkgroups=talkgroups,
        filters_text=filters_in_words(f),
        call_count=total,
        generated_at=datetime.now(tz).replace(tzinfo=None, microsecond=0),
        tz_name=str(getattr(tz, "key", "") or tz),
        capped_at=limit if limit and total > limit else None,
    )


def _stamp(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value is not None else "—"


def _header_fields(header: TranscriptHeader) -> list[tuple[str, str]]:
    window = f"{_stamp(header.window_from)} to {_stamp(header.window_to)}"
    if header.tz_name:
        window += f" ({header.tz_name})"
    talkgroups = ", ".join(f"{label} ({count})" for label, count in header.talkgroups) or "none"
    return [
        ("Window", window),
        ("Talkgroups", talkgroups),
        ("Filters", header.filters_text),
        (
            "Calls",
            str(header.call_count)
            if header.capped_at is None
            else f"{header.call_count} (only the first {header.capped_at} are listed: "
            "EXPORT_MAX_ROWS caps this export; narrow the filters to see the rest)",
        ),
        ("Generated", _stamp(header.generated_at)),
    ]


def _when(row: Mapping[str, Any], header: TranscriptHeader, tz: tzinfo) -> str:
    value = local_time(row, tz)
    if value is None:
        return "unknown time"
    return value.strftime("%Y-%m-%d %H:%M:%S" if header.multi_day else "%H:%M:%S")


def _duration(row: Mapping[str, Any]) -> str:
    return f"({float(row.get('duration_s') or 0):.1f} s)"


def _tz(header: TranscriptHeader) -> tzinfo:
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    try:
        return ZoneInfo(header.tz_name) if header.tz_name else ZoneInfo("UTC")
    except (KeyError, ValueError):
        return ZoneInfo("UTC")


# --------------------------------------------------------------------------------------
# renderers
# --------------------------------------------------------------------------------------


def text_line(row: Mapping[str, Any], header: TranscriptHeader) -> str:
    text = call_text(row)
    said = text if text is not None else f"[{no_text_reason(row)}]"
    return "  ".join(
        (_when(row, header, _tz(header)), talkgroup_label(row), radio_label(row), _duration(row), said)
    )


def render_text(header: TranscriptHeader, rows: Iterable[Mapping[str, Any]]) -> Iterator[str]:
    yield "Keyup transcript\n"
    for name, value in _header_fields(header):
        yield f"{name}: {value}\n"
    yield "\n"
    for row in rows:
        yield text_line(row, header) + "\n"


def render_html(
    header: TranscriptHeader, rows: Iterable[Mapping[str, Any]], base_url: str
) -> Iterator[str]:
    esc = html.escape
    base = base_url.rstrip("/")
    tz = _tz(header)
    title = "Keyup transcript"
    if header.window_from is not None:
        title += f" — {_stamp(header.window_from)}"
    yield (
        "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{esc(title)}</title><style>{PRINT_CSS}</style></head><body>\n"
        "<h1>Keyup transcript</h1>\n<dl class=\"header\">\n"
    )
    for name, value in _header_fields(header):
        yield f"<dt>{esc(name)}</dt><dd>{esc(value)}</dd>\n"
    yield "</dl>\n<ol class=\"calls\">\n"
    for row in rows:
        text = call_text(row)
        said = (
            f'<span class="text">{esc(text)}</span>'
            if text is not None
            else f'<span class="text none">[{esc(no_text_reason(row))}]</span>'
        )
        href = f"{base}/calls/{int(row['id'])}"
        yield (
            f'<li><a href="{esc(href)}">{esc(_when(row, header, tz))}</a>'
            f'<span class="tg">{esc(talkgroup_label(row))}</span>'
            f'<span class="radio">{esc(radio_label(row))}</span>'
            f'<span class="dur">{esc(_duration(row))}</span>{said}</li>\n'
        )
    yield "</ol>\n</body></html>\n"


def prepare(
    session: Session, f: CallFilters, settings: Any = None, *, capped: bool = True
) -> tuple[CallFilters, TranscriptHeader, int | None]:
    """The pinned filter, the header and the row cap — everything before the first line.

    The route calls this before its response starts, so a failure here is a 500 rather
    than an empty 200.  ``capped`` applies ``EXPORT_MAX_ROWS`` exactly as the CSV does; the
    audio bundle passes ``False`` because it has its own caps and must describe every call
    it zips.
    """
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    from app.runtime_settings import effective_settings  # noqa: PLC0415

    settings = effective_settings(session, base=settings)
    f = pin_window(f)
    limit = (settings.export_max_rows or None) if capped else None
    return f, transcript_header(session, f, ZoneInfo(settings.tz), limit), limit


def build(
    session: Session, f: CallFilters, settings: Any = None, *, capped: bool = True
) -> tuple[TranscriptHeader, Callable[[], Iterator[Mapping[str, Any]]]]:
    """The header, and a way to read the rows (streamed) for the lines."""
    f, header, limit = prepare(session, f, settings, capped=capped)

    def rows() -> Iterator[Mapping[str, Any]]:
        return iter_transcript_rows(session, f, limit)

    return header, rows


def stream_lines(
    f: CallFilters, header: TranscriptHeader, limit: int | None, fmt: str, base_url: str
) -> Iterator[bytes]:
    """The route's body: the rows streamed once, on a session of its own as the CSV stream
    has (a ``StreamingResponse`` body runs after the request's session is gone)."""
    from app.db import SessionLocal  # noqa: PLC0415

    session = SessionLocal()
    try:
        rows = iter_transcript_rows(session, f, limit)
        parts = render_html(header, rows, base_url) if fmt == "html" else render_text(header, rows)
        buffer: list[str] = []
        size = 0
        for part in parts:
            buffer.append(part)
            size += len(part)
            if size > 64_000:
                yield "".join(buffer).encode("utf-8")
                buffer, size = [], 0
        if buffer:
            yield "".join(buffer).encode("utf-8")
    finally:
        session.close()


__all__ = [
    "TranscriptHeader",
    "build",
    "pin_window",
    "prepare",
    "stream_lines",
    "iter_transcript_rows",
    "no_text_reason",
    "render_html",
    "render_text",
    "talkgroup_label",
    "transcript_header",
]
