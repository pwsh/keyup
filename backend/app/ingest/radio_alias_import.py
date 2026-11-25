"""Import radio aliases from an outside list, dry run first (P3).

Three list shapes are read, each into the same :class:`AliasRecord`:

``sighting_csv``
    A passive monitor's radio database, header
    ``Date,System,Site,Name,RadioID,Alias,Talkgroup,WACN,NETSYS,NAC,CNTRL,FREQ``.  ``WACN``,
    ``NETSYS`` and ``NAC`` are **hexadecimal** (``BEE01`` is WACN 781825); the
    date is local time in either ``YYYY/MM/DD HH:MM`` or ``M/D/YYYY[ H:MM]``, and
    ``1/1/1980`` is the tool's "never heard" placeholder, read as no date at all.  ``Site``
    and ``Name`` are two spellings of where the radio was last heard and both are kept.
    ``CNTRL`` is that site's control channel in MHz; ``FREQ`` is ignored.  The format cuts
    aliases at seven characters, so a seven-character alias from it is ``head7``.
``generic_csv``
    ``radio_id,alias[,system,wacn,home_system,agency_code,unit_id,kind,last_heard,site,tgid]``
    with a header row; numbers are decimal, ``0x`` marks hex.
``sdrtrunk_xml``
    sdrtrunk's ``default.xml``, read by :func:`app.ingest.playlist_import.parse_playlist`:
    every APCO25 radio id of an alias, with the alias's ``list`` as the system hint.

:func:`plan` turns records into an :class:`ImportPlan` **without writing anything**:

* The system comes from an explicit ``system_map`` (list system name -> keyup system name,
  or ``skip``); ``*`` maps records that name no system.  An unmapped name is a rejected row,
  never a guess, and a record is only ever matched inside the one system it maps to.
* The radio is matched against every row keyup holds for ``(system, radio_id)``: the exact
  ``(wacn, home_system)`` form, else the single row whose home system is the list's
  ``NETSYS``, else the only row; several rows with nothing to choose between them are all
  proposed and the record is flagged ``ambiguous``.
* A radio keyup has **never heard** is reported as ``not_heard`` and skipped: this importer
  does not create radios (owner decision 2026-11-11).
* Each proposal is evaluated with :func:`app.services.alias.decide` as source ``import``
  against the radio's current alias, carried forward in memory so two records for one radio
  see each other's outcome, exactly as a commit would apply them in order.
* What a commit would also store — an external sighting (``radio_sightings``, source
  ``import``; never ``radios.last_seen_at`` / ``last_site_id`` / ``last_tgid`` /
  ``call_count``) — is counted, not written.

:func:`build_report` turns the plan into the JSON the batch row keeps;
:func:`create_dry_run_batch` writes that one ``radio_import_batches`` row and nothing else.
The row also keeps the parsed records (``report["records"]``), so a later commit re-plans
the very list that was reviewed without the file: committing a batch and reverting it are
:mod:`app.ingest.radio_alias_commit`.
"""

from __future__ import annotations

import csv
import io
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ingest.playlist_import import parse_playlist
from app.models import Radio, RadioImportBatch, Site, System, Talkgroup
from app.services.alias import HEAD7, clean, decide, normalise
from app.services.alias_quality import has_corrupt_chars, is_numeric_only

__all__ = [
    "FORMATS",
    "REPORT_HOOKS",
    "SKIP",
    "WILDCARD",
    "AliasRecord",
    "ImportPlan",
    "PlanRow",
    "build_report",
    "create_dry_run_batch",
    "dump_records",
    "load_records",
    "detect_format",
    "match_rows",
    "parse_generic_csv",
    "parse_sdrtrunk_xml",
    "parse_sighting_csv",
    "plan",
    "read_records",
    "report_csv",
    "resolve_system_map",
]

FORMATS = ("sighting_csv", "generic_csv", "sdrtrunk_xml")
#: the system-map target that drops a list system's rows on purpose
SKIP = "skip"
#: the system-map key for records whose list names no system
WILDCARD = "*"
#: P25 unit ids are 24 bits; 0 is "no unit"
MAX_RADIO_ID = 0xFFFFFF
#: the sighting CSV tool's "never heard" placeholder date
NULL_DATE = (1980, 1, 1)
#: an alias carried by more than this many ids is listed as shared (consoles, test lists),
#: the same test as the suspect-alias report's ``suspect_shared_alias_min``
SHARED_ALIAS_MIN = 10
#: how many examples a list section of the report keeps
REPORT_LIST_CAP = 500

SIGHTING_COLUMNS = (
    "date",
    "system",
    "site",
    "name",
    "radioid",
    "alias",
    "talkgroup",
    "wacn",
    "netsys",
    "nac",
    "cntrl",
    "freq",
)
GENERIC_COLUMNS = (
    "radio_id",
    "alias",
    "system",
    "wacn",
    "home_system",
    "agency_code",
    "unit_id",
    "kind",
    "last_heard",
    "site",
    "tgid",
)
DATE_FORMATS = (
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M",
    "%m/%d/%Y %I:%M:%S %p",
    "%m/%d/%Y %I:%M %p",
    "%m/%d/%Y",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
)

# Numeric-only and corrupt-character checks (``?``, ``~``, ``*``: where a decoder lost a
# character) are :mod:`app.services.alias_quality`'s, shared with promotion and the
# suspect-alias report.


# ---------------------------------------------------------------------------------------
# records
# ---------------------------------------------------------------------------------------


@dataclass
class AliasRecord:
    """One proposed ``radio_id -> alias`` from a list, in every format's common shape.

    ``reject`` is set by the adapter when the row cannot be used (``bad_id``, ``bad_hex``,
    ``bad_number``, ``bad_date``, ``null_date``, ``empty_alias``, ``corrupt_text``); the planner adds the
    system-map reasons.  ``home_system`` is the list's system id (``NETSYS``) — where the
    radio was *heard*, used only to choose between several rows of one id.
    """

    line_no: int
    source_format: str
    radio_id: int | None
    alias: str | None
    system_hint: str | None = None
    wacn: int | None = None
    home_system: int | None = None
    nac: int | None = None
    last_heard: datetime | None = None
    site_text: str | None = None
    site_name: str | None = None
    tgid: int | None = None
    control_freq_hz: int | None = None
    agency_code: str | None = None
    unit_id: str | None = None
    kind: str | None = None
    reject: str | None = None
    #: per-cell problems that did not reject the row (``bad_talkgroup``, ``bad_cntrl``)
    warnings: list[str] = field(default_factory=list)

    @property
    def confidence(self) -> str:
        """``head7`` for a seven-character alias from the format that truncates there."""
        if self.source_format == "sighting_csv" and self.alias and len(normalise(self.alias)) == HEAD7:
            return "head7"
        return "unknown"


def dump_records(records: Iterable[AliasRecord]) -> list[dict[str, Any]]:
    """The records as JSON-ready dicts (kept on the dry-run batch for its commit)."""
    out: list[dict[str, Any]] = []
    for record in records:
        item = asdict(record)
        item["last_heard"] = record.last_heard.isoformat() if record.last_heard else None
        out.append(item)
    return out


def load_records(items: Iterable[dict[str, Any]]) -> list[AliasRecord]:
    """:func:`dump_records` read back."""
    known = {f.name for f in fields(AliasRecord)}
    records: list[AliasRecord] = []
    for item in items:
        values = {k: v for k, v in item.items() if k in known}
        if values.get("last_heard"):
            values["last_heard"] = datetime.fromisoformat(values["last_heard"])
        values["warnings"] = list(values.get("warnings") or [])
        records.append(AliasRecord(**values))
    return records


def _cell(value: str | None) -> str | None:
    text = (value or "").strip()
    return text or None


def _decimal(value: str | None) -> int | None:
    """A decimal cell (``0x`` marks hex); ``None`` when blank; ``ValueError`` when not a number."""
    text = _cell(value)
    if text is None:
        return None
    if text.lower().startswith("0x"):
        return int(text[2:], 16)
    return int(text, 10)


def _hex(value: str | None) -> int | None:
    """A hexadecimal cell, with or without ``0x``; ``None`` when blank."""
    text = _cell(value)
    if text is None:
        return None
    if text.lower().startswith("0x"):
        text = text[2:]
    return int(text, 16)


def _mhz(value: str | None) -> int | None:
    text = _cell(value)
    if text is None:
        return None
    try:
        hz = Decimal(text) * 1_000_000
    except InvalidOperation as exc:
        raise ValueError(text) from exc
    return int(hz.to_integral_value())


def parse_date(value: str | None, tz: ZoneInfo) -> tuple[datetime | None, str | None]:
    """``(instant, problem)`` for a list's local date cell.

    Blank gives ``(None, None)``; the 1980 placeholder ``(None, "null_date")``; a spelling
    none of :data:`DATE_FORMATS` reads ``(None, "bad_date")``.  ISO 8601 with an offset is
    read as such; everything else is local time in ``tz``.
    """
    text = _cell(value)
    if text is None:
        return None, None
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for spelling in DATE_FORMATS:
            try:
                parsed = datetime.strptime(text, spelling)  # noqa: DTZ007 - local, zoned below
            except ValueError:
                continue
            break
    if parsed is None:
        return None, "bad_date"
    if (parsed.year, parsed.month, parsed.day) == NULL_DATE:
        return None, "null_date"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(UTC), None


def _radio_id(value: str | None) -> int | None:
    try:
        radio_id = _decimal(value)
    except ValueError:
        return None
    if radio_id is None or not 0 < radio_id <= MAX_RADIO_ID:
        return None
    return radio_id


def _check_alias(record: AliasRecord) -> None:
    if record.reject:
        return
    if record.radio_id is None:
        record.reject = "bad_id"
    elif record.alias is None:
        record.reject = "empty_alias"
    elif has_corrupt_chars(record.alias):
        record.reject = "corrupt_text"


def _header(row: Sequence[str]) -> list[str]:
    return [(cell or "").strip().lstrip("﻿").lower() for cell in row]


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Windows monitoring tools write their code page; latin-1 maps every byte.
        return data.decode("latin-1")


def detect_format(data: bytes, filename: str | None = None) -> str:
    """Which of :data:`FORMATS` ``data`` is, from its content (the filename only breaks ties).

    ``ValueError`` when it is none of them.
    """
    text = _decode(data[:65536]).lstrip()
    if text.startswith("<"):
        if "<playlist" in text or "<alias" in text:
            return "sdrtrunk_xml"
        raise ValueError("an XML file that is not an sdrtrunk playlist")
    first = next(csv.reader(io.StringIO(text)), [])
    header = _header(first)
    if {"date", "system", "radioid", "alias", "wacn", "netsys"} <= set(header):
        return "sighting_csv"
    if {"radio_id", "alias"} <= set(header):
        return "generic_csv"
    suffix = Path(filename or "").suffix.lower()
    raise ValueError(
        "unrecognised radio list"
        + (f" ({suffix} file)" if suffix else "")
        + ": expected the header Date,System,Site,Name,RadioID,Alias,Talkgroup,WACN,NETSYS,NAC,CNTRL,FREQ, "
        "a CSV with radio_id and alias columns, or an sdrtrunk default.xml"
    )


def _rows(text: str) -> Iterable[tuple[int, dict[str, str]]]:
    reader = csv.reader(io.StringIO(text))
    header = _header(next(reader, []))
    for row in reader:
        if not any((cell or "").strip() for cell in row):
            continue
        yield reader.line_num, dict(zip(header, row, strict=False))


def parse_sighting_csv(text: str, tz: ZoneInfo) -> list[AliasRecord]:
    """The monitor's sighting CSV (module docstring); one record per non-blank row."""
    records: list[AliasRecord] = []
    for line_no, row in _rows(text):
        record = AliasRecord(
            line_no=line_no,
            source_format="sighting_csv",
            radio_id=_radio_id(row.get("radioid")),
            alias=clean(row.get("alias")),
            system_hint=_cell(row.get("system")),
            site_text=_cell(row.get("site")),
            site_name=_cell(row.get("name")),
        )
        try:
            record.wacn = _hex(row.get("wacn"))
            record.home_system = _hex(row.get("netsys"))
            record.nac = _hex(row.get("nac"))
        except ValueError:
            record.reject = "bad_hex"
        record.last_heard, problem = parse_date(row.get("date"), tz)
        if problem and not record.reject:
            record.reject = problem
        try:
            record.tgid = _decimal(row.get("talkgroup"))
        except ValueError:
            record.warnings.append("bad_talkgroup")
        try:
            record.control_freq_hz = _mhz(row.get("cntrl"))
        except ValueError:
            record.warnings.append("bad_cntrl")
        _check_alias(record)
        records.append(record)
    return records


def parse_generic_csv(text: str, tz: ZoneInfo) -> list[AliasRecord]:
    """``radio_id,alias[,…]`` (module docstring); one record per non-blank row."""
    records: list[AliasRecord] = []
    for line_no, row in _rows(text):
        record = AliasRecord(
            line_no=line_no,
            source_format="generic_csv",
            radio_id=_radio_id(row.get("radio_id")),
            alias=clean(row.get("alias")),
            system_hint=_cell(row.get("system")),
            site_text=_cell(row.get("site")),
            agency_code=_cell(row.get("agency_code")),
            unit_id=_cell(row.get("unit_id")),
            kind=_cell(row.get("kind")),
        )
        try:
            record.wacn = _decimal(row.get("wacn"))
            record.home_system = _decimal(row.get("home_system"))
        except ValueError:
            record.reject = "bad_number"
        record.last_heard, problem = parse_date(row.get("last_heard"), tz)
        if problem and not record.reject:
            record.reject = problem
        try:
            record.tgid = _decimal(row.get("tgid"))
        except ValueError:
            record.warnings.append("bad_talkgroup")
        _check_alias(record)
        records.append(record)
    return records


def parse_sdrtrunk_xml(data: bytes) -> list[AliasRecord]:
    """Every APCO25 radio id of every alias in a ``default.xml``; talkgroups are ignored."""
    with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as handle:
        handle.write(data)
        path = Path(handle.name)
    try:
        entries, _ = parse_playlist(path)
    finally:
        path.unlink(missing_ok=True)
    records: list[AliasRecord] = []
    for index, entry in enumerate(entries, start=1):
        for radio_id in entry.radio_ids:
            record = AliasRecord(
                line_no=index,
                source_format="sdrtrunk_xml",
                radio_id=radio_id if 0 < radio_id <= MAX_RADIO_ID else None,
                alias=clean(entry.name),
                system_hint=entry.list_name,
            )
            _check_alias(record)
            records.append(record)
    return records


def read_records(
    data: bytes, *, fmt: str | None = None, filename: str | None = None, tz: ZoneInfo | None = None
) -> tuple[str, list[AliasRecord]]:
    """``(format, records)`` for an uploaded list; ``fmt`` ``None``/``auto`` detects it."""
    if fmt in (None, "", "auto"):
        fmt = detect_format(data, filename)
    if fmt not in FORMATS:
        raise ValueError(f"unknown format {fmt!r}; expected one of {', '.join(FORMATS)} or auto")
    tz = tz or ZoneInfo("UTC")
    if fmt == "sdrtrunk_xml":
        return fmt, parse_sdrtrunk_xml(data)
    text = _decode(data)
    if fmt == "sighting_csv":
        return fmt, parse_sighting_csv(text, tz)
    return fmt, parse_generic_csv(text, tz)


# ---------------------------------------------------------------------------------------
# matching
# ---------------------------------------------------------------------------------------


def resolve_system_map(session: Session, system_map: dict[str, str]) -> dict[str, int | None]:
    """List system name (case-folded) -> keyup ``systems.id``, or ``None`` for ``skip``.

    A target is a keyup system's name (or its numeric id); naming one that does not exist
    is a ``ValueError`` — the operator's map is wrong, and no row is planned against it.
    """
    systems = {name.casefold(): sid for sid, name in session.execute(select(System.id, System.name))}
    ids = set(systems.values())
    resolved: dict[str, int | None] = {}
    for key, target in system_map.items():
        name = (target or "").strip()
        if name.casefold() == SKIP:
            resolved[key.strip().casefold()] = None
            continue
        sid = systems.get(name.casefold())
        if sid is None and name.isdigit() and int(name) in ids:
            sid = int(name)
        if sid is None:
            raise ValueError(f"system map: {key!r} -> {target!r} names no system in this archive")
        resolved[key.strip().casefold()] = sid
    return resolved


@dataclass(frozen=True)
class _RadioState:
    """What a radio row holds, as far as the alias rule needs to know."""

    pk: int
    wacn: int
    home_system_id: int
    alias: str | None
    alias_source: str | None
    alias_confidence: str | None
    alias_updated_at: datetime | None


def match_rows(
    rows: Sequence[tuple[int, int, int]], *, wacn: int | None, home_system: int | None
) -> tuple[str, list[int]]:
    """Which of one id's rows ``(pk, wacn, home_system_id)`` a record names.

    ``("not_heard", [])`` with no rows; ``("matched", [pk])`` for the exact form, the one
    row whose home system is the list's system id, or the only row; otherwise
    ``("ambiguous", every pk)``.  Never consults another system: ``rows`` are one system's.
    """
    if not rows:
        return "not_heard", []
    if len(rows) == 1:
        return "matched", [rows[0][0]]
    target = (int(wacn or 0), int(home_system or 0))
    exact = [pk for pk, row_wacn, row_home in rows if (row_wacn, row_home) == target]
    if exact:
        return "matched", exact[:1]
    if home_system:
        homed = [
            pk
            for pk, row_wacn, row_home in rows
            if row_home == home_system and (not wacn or row_wacn in (0, wacn))
        ]
        if len(homed) == 1:
            return "matched", homed
    return "ambiguous", [pk for pk, _, _ in rows]


@dataclass
class PlanRow:
    """One record's fate, and for each row it names, the alias rule's verdict."""

    record: AliasRecord
    status: str  # rejected | skipped | not_heard | matched | ambiguous
    reason: str | None = None
    system_id: int | None = None
    #: per proposed radio row: ``(pk, outcome, reason, current alias, current source)``
    decisions: list[tuple[int, str, str, str | None, str | None]] = field(default_factory=list)
    site_id: int | None = None
    site_known: bool | None = None
    tgid_known: bool | None = None


@dataclass
class ImportPlan:
    """Everything a dry run found; :func:`build_report` renders it."""

    source_format: str
    system_map: dict[str, str]
    rows: list[PlanRow] = field(default_factory=list)
    shared_alias_min: int = SHARED_ALIAS_MIN

    def count(self, status: str) -> int:
        return sum(1 for row in self.rows if row.status == status)


def _load_radios(session: Session, system_id: int, radio_ids: set[int]) -> dict[int, list[_RadioState]]:
    found: dict[int, list[_RadioState]] = defaultdict(list)
    ordered = sorted(radio_ids)
    for start in range(0, len(ordered), 5000):
        chunk = ordered[start : start + 5000]
        for row in session.execute(
            select(
                Radio.id,
                Radio.radio_id,
                Radio.wacn,
                Radio.home_system_id,
                Radio.alias,
                Radio.alias_source,
                Radio.alias_confidence,
                Radio.alias_updated_at,
            )
            .where(Radio.system_id == system_id, Radio.radio_id.in_(chunk))
            .order_by(Radio.id)
        ):
            found[row.radio_id].append(
                _RadioState(
                    row.id,
                    row.wacn,
                    row.home_system_id,
                    row.alias,
                    row.alias_source,
                    row.alias_confidence,
                    row.alias_updated_at,
                )
            )
    return found


def _site_lookup(session: Session, system_id: int) -> dict[str, int]:
    names: dict[str, int] = {}
    for sid, name in session.execute(select(Site.id, Site.name).where(Site.system_id == system_id)):
        names.setdefault(name.strip().casefold(), sid)
    return names


def _site_for(record: AliasRecord, names: dict[str, int]) -> int | None:
    for text in (record.site_text, record.site_name):
        if not text:
            continue
        candidates = [text, text.rsplit(" - ", 1)[-1]]
        for candidate in candidates:
            sid = names.get(candidate.strip().casefold())
            if sid is not None:
                return sid
    return None


def plan(
    session: Session,
    records: Sequence[AliasRecord],
    *,
    source_format: str,
    system_map: dict[str, str],
    now: datetime | None = None,
    shared_alias_min: int = SHARED_ALIAS_MIN,
) -> ImportPlan:
    """Evaluate ``records`` against the archive without writing (module docstring)."""
    now = now or datetime.now(UTC)
    resolved = resolve_system_map(session, system_map)
    result = ImportPlan(
        source_format=source_format, system_map=dict(system_map), shared_alias_min=shared_alias_min
    )

    by_system: dict[int, list[AliasRecord]] = defaultdict(list)
    for record in records:
        if record.reject:
            result.rows.append(PlanRow(record, "rejected", record.reject))
            continue
        key = (record.system_hint or WILDCARD).strip().casefold()
        if key not in resolved:
            result.rows.append(PlanRow(record, "rejected", "unmapped_system"))
            continue
        system_id = resolved[key]
        if system_id is None:
            result.rows.append(PlanRow(record, "skipped", "system_skipped"))
            continue
        by_system[system_id].append(record)

    for system_id, system_records in by_system.items():
        radios = _load_radios(session, system_id, {r.radio_id for r in system_records if r.radio_id})
        sites = _site_lookup(session, system_id)
        tgids = set(
            session.scalars(select(Talkgroup.tgid).where(Talkgroup.system_id == system_id))
        )
        # The alias each row would hold after the records before this one: a commit applies
        # them in order, and a dry run has to show the same outcome.
        state: dict[int, _RadioState] = {}
        for record in system_records:
            assert record.radio_id is not None  # rejected above otherwise
            rows = radios.get(record.radio_id, [])
            status, pks = match_rows(
                [(r.pk, r.wacn, r.home_system_id) for r in rows],
                wacn=record.wacn,
                home_system=record.home_system,
            )
            entry = PlanRow(record, status, system_id=system_id)
            if record.site_text or record.site_name:
                entry.site_id = _site_for(record, sites)
                entry.site_known = entry.site_id is not None
            if record.tgid is not None:
                entry.tgid_known = record.tgid in tgids
            if status == "not_heard":
                entry.reason = "not_heard_by_this_archive"
            at = record.last_heard or now
            for pk in pks:
                current = state.get(pk) or next(r for r in rows if r.pk == pk)
                outcome, reason = decide(
                    current=current.alias,
                    current_source=current.alias_source,
                    current_confidence=current.alias_confidence,
                    current_at=current.alias_updated_at,
                    value=record.alias,
                    source="import",
                    at=at,
                )
                entry.decisions.append((pk, outcome, reason, current.alias, current.alias_source))
                if outcome == "applied":
                    state[pk] = _RadioState(
                        pk,
                        current.wacn,
                        current.home_system_id,
                        clean(record.alias),
                        "import",
                        record.confidence,
                        at,
                    )
            result.rows.append(entry)
    result.rows.sort(key=lambda row: row.record.line_no)
    return result


# ---------------------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------------------

#: Report sections later steps fill in: name -> ``fn(session, plan) -> dict``.  P4's
#: per-agency inference preview (``inference_preview``, T8) and P7's control-channel
#: cross-check (``control_channels``, T10) register here; until they do, the section says
#: it is not available.
REPORT_HOOKS: dict[str, Callable[[Session, ImportPlan], dict[str, Any]]] = {}
from app.rr.crosscheck import report_section as _control_channels  # noqa: E402 - P7 (T10)

REPORT_HOOKS["control_channels"] = _control_channels
from app.services.radio_inference import import_county_mismatch as _county_mismatch  # noqa: E402 - P4 (T8)
from app.services.radio_inference import import_preview as _inference_preview  # noqa: E402 - P4 (T8)

REPORT_HOOKS["inference_preview"] = _inference_preview
REPORT_HOOKS["county_prefix_mismatch"] = _county_mismatch


def _outcome_label(outcome: str, reason: str) -> str:
    """The report's alias buckets."""
    if outcome == "applied":
        return "truncation_extension" if reason == "truncation_extension" else "applied"
    if reason == "manual_lock":
        return "kept_manual"
    if reason == "kept_longer":
        return "kept_longer"
    if outcome == "candidate_only":
        return "candidate_only"
    if outcome == "no_change":
        return "no_change"
    return "kept"


ROW_COLUMNS = (
    "line_no",
    "system",
    "radio_id",
    "alias",
    "confidence",
    "status",
    "reason",
    "radio_pk",
    "current_alias",
    "current_source",
    "outcome",
    "outcome_reason",
    "site",
    "site_known",
    "tgid",
    "tgid_known",
    "last_heard",
)


def _row_lines(row: PlanRow) -> list[list[Any]]:
    record = row.record
    base = [
        record.line_no,
        record.system_hint,
        record.radio_id,
        record.alias,
        record.confidence,
        row.status,
        row.reason,
    ]
    tail = [
        record.site_text or record.site_name,
        row.site_known,
        record.tgid,
        row.tgid_known,
        record.last_heard.isoformat() if record.last_heard else None,
    ]
    if not row.decisions:
        return [[*base, None, None, None, None, None, *tail]]
    return [
        [*base, pk, current, current_source, _outcome_label(outcome, reason), reason, *tail]
        for pk, outcome, reason, current, current_source in row.decisions
    ]


def build_report(
    session: Session, result: ImportPlan, *, origin: str | None = None
) -> dict[str, Any]:
    """The dry-run report, as stored in ``radio_import_batches.report``."""
    rejected: Counter[str] = Counter()
    skipped: Counter[str] = Counter()
    unmapped: Counter[str] = Counter()
    match: Counter[str] = Counter()
    outcomes: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    warnings: Counter[str] = Counter()
    unknown_sites: Counter[str] = Counter()
    unknown_tgids: Counter[int] = Counter()
    shared: dict[str, set[int]] = defaultdict(set)
    shared_spelling: dict[str, str] = {}
    numeric: list[int] = []
    control: Counter[tuple[Any, ...]] = Counter()
    radios_named: set[int] = set()
    radios_changed: set[int] = set()
    candidates = sightings = 0

    for row in result.rows:
        record = row.record
        warnings.update(record.warnings)
        if row.status == "rejected":
            rejected[row.reason or "unknown"] += 1
            if row.reason == "unmapped_system":
                unmapped[record.system_hint or WILDCARD] += 1
            continue
        if row.status == "skipped":
            skipped[record.system_hint or WILDCARD] += 1
            continue
        match[row.status] += 1
        assert record.alias is not None and record.radio_id is not None
        key = normalise(record.alias)
        shared[key].add(record.radio_id)
        shared_spelling.setdefault(key, record.alias)
        if is_numeric_only(record.alias):
            numeric.append(record.radio_id)
        if row.site_known is False:
            unknown_sites[record.site_text or record.site_name or ""] += 1
        if row.tgid_known is False and record.tgid is not None:
            unknown_tgids[record.tgid] += 1
        if record.control_freq_hz or record.nac or record.home_system:
            control[
                (
                    record.site_text or record.site_name,
                    record.wacn,
                    record.home_system,
                    record.nac,
                    record.control_freq_hz,
                )
            ] += 1
        for pk, outcome, reason, _, _ in row.decisions:
            radios_named.add(pk)
            outcomes[_outcome_label(outcome, reason)] += 1
            reasons[reason] += 1
            candidates += 1  # a commit keeps every value as a candidate
            sightings += 1
            if outcome == "applied":
                radios_changed.add(pk)

    shared_items = sorted(
        (
            {"alias": shared_spelling[key], "radio_ids": len(ids)}
            for key, ids in shared.items()
            # More than the threshold, as the suspect-alias report counts (P8).
            if len(ids) > result.shared_alias_min
        ),
        key=lambda item: (-item["radio_ids"], item["alias"]),
    )
    tuples = [
        {
            "site": site,
            "wacn": wacn,
            "system_id": system_p25,
            "nac": nac,
            "control_frequency_hz": freq,
            "rows": count,
        }
        for (site, wacn, system_p25, nac, freq), count in sorted(
            control.items(), key=lambda item: (str(item[0][0]), -item[1])
        )
    ]
    report: dict[str, Any] = {
        "version": 1,
        "origin": origin,
        "source_format": result.source_format,
        "system_map": result.system_map,
        "rows": {
            "read": len(result.rows),
            "planned": sum(match.values()),
            "rejected": sum(rejected.values()),
            "rejected_by_reason": dict(sorted(rejected.items())),
            "skipped_by_system": dict(sorted(skipped.items())),
            # the list's system names the map did not cover: what an operator maps next
            "unmapped_by_system": dict(sorted(unmapped.items())),
            "warnings": dict(sorted(warnings.items())),
        },
        "match": {
            "matched": match["matched"],
            "not_heard": match["not_heard"],
            "ambiguous": match["ambiguous"],
            "radios": len(radios_named),
        },
        "alias": {
            "by_outcome": {
                label: outcomes[label]
                for label in (
                    "applied",
                    "truncation_extension",
                    "kept_manual",
                    "kept_longer",
                    "candidate_only",
                    "no_change",
                    "kept",
                )
            },
            "by_reason": dict(sorted(reasons.items())),
        },
        "shared_aliases": {
            "min_ids": result.shared_alias_min,
            "count": len(shared_items),
            "items": shared_items[:REPORT_LIST_CAP],
        },
        "numeric_only": {"count": len(numeric), "radio_ids": sorted(numeric)[:REPORT_LIST_CAP]},
        "unknown_sites": [
            {"site": site, "rows": count} for site, count in unknown_sites.most_common(REPORT_LIST_CAP)
        ],
        "unknown_talkgroups": [
            {"tgid": tgid, "rows": count} for tgid, count in unknown_tgids.most_common(REPORT_LIST_CAP)
        ],
        "would_change": {
            "radio_aliases": len(radios_changed),
            "alias_candidates": candidates,
            "external_sightings": sightings,
            "radios_created": 0,
        },
        # Hooks for later steps; each says plainly that it has not run.
        "county_prefix_mismatch": {"available": False, "note": "needs the county-prefix rule (P4)"},
        "inference_preview": {"available": False, "note": "agency inference preview arrives with P4"},
        "control_channels": {
            "available": False,
            "note": (
                "cross-check against keyup and RadioReference arrives with P7; "
                "external corroboration only"
            ),
            "tuples": tuples[:REPORT_LIST_CAP],
        },
        "row_columns": list(ROW_COLUMNS),
        "row_detail": [line for row in result.rows for line in _row_lines(row)],
    }
    for name, hook in REPORT_HOOKS.items():
        report[name] = {"available": True, **hook(session, result)}
    return report


def report_csv(report: dict[str, Any]) -> str:
    """The per-row table of a stored report, as CSV (header :data:`ROW_COLUMNS`)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(report.get("row_columns") or ROW_COLUMNS)
    for line in report.get("row_detail") or []:
        writer.writerow(["" if cell is None else cell for cell in line])
    return buffer.getvalue()


def create_dry_run_batch(
    session: Session,
    result: ImportPlan,
    *,
    sha256: str,
    filename: str | None,
    origin: str | None,
    created_by: str | None,
    options: dict[str, Any] | None = None,
) -> RadioImportBatch:
    """Store the dry run as one ``radio_import_batches`` row (status ``dry_run``) — the only
    write a dry run makes.  The report keeps the parsed records under ``records`` for the
    commit (:mod:`app.ingest.radio_alias_commit`).  Flushes; does not commit."""
    report = build_report(session, result, origin=origin)
    report["records"] = dump_records(row.record for row in result.rows)
    batch = RadioImportBatch(
        created_by=created_by,
        origin=origin,
        source_format=result.source_format,
        filename=filename,
        sha256=sha256,
        system_map=result.system_map,
        options=options or {},
        status="dry_run",
        rows=len(result.rows),
        report=report,
    )
    session.add(batch)
    session.flush()
    return batch
