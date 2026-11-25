"""The neighbour control-channel cross-check (P7): an outside list against keyup and RR.

A passive monitor's radio list (the ``sighting_csv`` format of
:mod:`app.ingest.radio_alias_import`) names, on every row, the site the radio was heard on
and that site's ``NETSYS``, ``NAC`` and control channel (``CNTRL``).  Read over the whole
list that is an independent observation of each site's control channel, and keyup already
holds three of its own:

* ``site_frequencies`` — the control roles (primary/alternate) of the matched keyup site,
  per source (``observed`` / ``configured`` / ``radioreference``);
* ``adjacent_sites`` — what the recorded sites' control channels announce about the
  neighbour (matched by ``system_id_p25``);
* ``rr_sites`` — RadioReference's cached site list (matched by NAC).

:func:`crosscheck_control_channels` puts the list's majority value for each site beside
those three and says one of:

``agree``
    every source that holds a value holds the list's majority control channel, and
    RadioReference knows the site.
``disagree``
    at least one source holds control channels and the list's majority is not among them
    (``disagrees_with`` names which).
``unknown_to_keyup``
    neither a keyup site nor an announced neighbour matches the list's NAC/NETSYS.
``unknown_to_rr``
    keyup knows the site and nothing contradicts the list, but no ``rr_sites`` row has
    that NAC.

The list is external corroboration only (owner decision 2026-11-11): nothing here writes
to the database.  The result is the ``control_channels`` section of the import dry-run
report (:data:`app.ingest.radio_alias_import.REPORT_HOOKS`) and the output of
``keyup sites crosscheck FILE``.

This module deliberately does not import :mod:`app.ingest.radio_alias_import` at import
time: that module registers :func:`report_section` from here.
"""

from __future__ import annotations

import csv
import io
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AdjacentSite, RrSite, Site, SiteFrequency, System
from app.rr.audit import CONTROL_ROLES, _known_sites, resolve_known_site

if TYPE_CHECKING:
    from app.ingest.radio_alias_import import AliasRecord, ImportPlan

__all__ = [
    "FINDING_KINDS",
    "SOURCES",
    "Finding",
    "crosscheck_control_channels",
    "findings_csv",
    "gather",
    "report_section",
    "summarise",
]

FINDING_KINDS = ("agree", "disagree", "unknown_to_keyup", "unknown_to_rr")
#: the three keyup-side sources, in the order the report shows them
SOURCES = ("site_frequencies", "adjacent_sites", "rr_sites")

#: one gathered observation: ``(site_text, wacn, netsys, nac, control_hz) -> rows``
TupleKey = tuple[str | None, int | None, int | None, int | None, int | None]


def _hex(value: int | None, width: int = 3) -> str | None:
    return None if value is None else f"{value:0{width}X}"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _mhz(hz: int | None) -> str | None:
    return None if hz is None else f"{hz / 1_000_000:.5f}".rstrip("0").rstrip(".")


# ---------------------------------------------------------------------------------------
# gathering
# ---------------------------------------------------------------------------------------


def gather(records: Iterable[AliasRecord]) -> Counter[TupleKey]:
    """Count the list's ``(site, wacn, netsys, nac, control_hz)`` tuples.

    The same key :func:`app.ingest.radio_alias_import.build_report` lists under
    ``control_channels.tuples``; a row with none of NETSYS, NAC and CNTRL says nothing
    about a site and is left out, as is a row whose hex cells did not parse.
    """
    counts: Counter[TupleKey] = Counter()
    for record in records:
        if record.reject == "bad_hex":
            continue
        if not (record.control_freq_hz or record.nac or record.home_system):
            continue
        counts[
            (
                record.site_text or record.site_name,
                record.wacn,
                record.home_system,
                record.nac,
                record.control_freq_hz,
            )
        ] += 1
    return counts


def _normalise_tuples(
    tuples: Mapping[TupleKey, int] | Iterable[Sequence[Any] | Mapping[str, Any]],
) -> list[tuple[TupleKey, int]]:
    """Accept a :func:`gather` counter, ``(site, wacn, netsys, nac, hz, rows)`` sequences,
    or the report's tuple dicts (``site``/``wacn``/``system_id``/``nac``/
    ``control_frequency_hz``/``rows``)."""
    if isinstance(tuples, Mapping):
        return [(tuple(key), int(count)) for key, count in tuples.items()]  # type: ignore[misc]
    out: list[tuple[TupleKey, int]] = []
    for item in tuples:
        if isinstance(item, Mapping):
            key: TupleKey = (
                item.get("site"),
                item.get("wacn"),
                item.get("system_id"),
                item.get("nac"),
                item.get("control_frequency_hz"),
            )
            out.append((key, int(item.get("rows") or 1)))
        else:
            site, wacn, netsys, nac, hz, *rest = item
            out.append(((site, wacn, netsys, nac, hz), int(rest[0]) if rest else 1))
    return out


@dataclass
class _ListSite:
    """The list's view of one site, aggregated over every row naming it (per WACN)."""

    site_text: str | None
    rows: int = 0
    control: Counter[int] = field(default_factory=Counter)
    nac: Counter[int] = field(default_factory=Counter)
    netsys: Counter[int] = field(default_factory=Counter)
    wacn: Counter[int] = field(default_factory=Counter)


def _majority(counter: Counter[int]) -> int | None:
    """The most frequent value; ties go to the lowest, so the answer is stable."""
    if not counter:
        return None
    return min(counter.items(), key=lambda item: (-item[1], item[0]))[0]


def _aggregate(tuples: list[tuple[TupleKey, int]]) -> list[_ListSite]:
    groups: dict[tuple[str, int | None, int | None], _ListSite] = {}
    for (site_text, wacn, netsys, nac, hz), count in tuples:
        text = (site_text or "").strip()
        # One site per name *within one WACN*: two networks in one list may share a site
        # name.  A row without a site name is grouped by its NAC instead of being merged
        # with every other nameless row.
        key = (text.casefold(), wacn, None) if text else ("", wacn, nac)
        group = groups.setdefault(key, _ListSite(site_text=text or None))
        group.rows += count
        if hz:
            group.control[hz] += count
        if nac is not None:
            group.nac[nac] += count
        if netsys is not None:
            group.netsys[netsys] += count
        if wacn is not None:
            group.wacn[wacn] += count
    return sorted(groups.values(), key=lambda g: ((g.site_text or "").casefold(), _majority(g.nac) or 0))


# ---------------------------------------------------------------------------------------
# keyup's side
# ---------------------------------------------------------------------------------------


@dataclass
class _Keyup:
    """Every keyup-side row the cross-check can match, loaded once."""

    index: dict[tuple[int | None, int, int], Site]
    sites: list[tuple[Site, System]]
    adjacent: list[AdjacentSite]
    rr: list[RrSite]
    controls: dict[int, list[SiteFrequency]]

    @classmethod
    def load(cls, session: Session) -> _Keyup:
        controls: dict[int, list[SiteFrequency]] = defaultdict(list)
        for row in session.scalars(
            select(SiteFrequency)
            .where(SiteFrequency.role.in_(CONTROL_ROLES))
            .order_by(SiteFrequency.site_id, SiteFrequency.frequency_hz, SiteFrequency.source)
        ):
            controls[row.site_id].append(row)
        return cls(
            index=_known_sites(session),
            sites=[
                (s, y)
                for s, y in session.execute(select(Site, System).join(System, Site.system_id == System.id))
            ],
            adjacent=list(session.scalars(select(AdjacentSite).order_by(AdjacentSite.id))),
            rr=list(session.scalars(select(RrSite).order_by(RrSite.id))),
            controls=controls,
        )


def _wacn_ok(system: System, wacn: int | None) -> bool:
    return wacn is None or system.wacn is None or system.wacn == wacn


def _match_sites(
    keyup: _Keyup, adjacent: list[AdjacentSite], nac: int | None, wacn: int | None
) -> list[tuple[Site, str]]:
    """The keyup sites the list's site is: by the site's own NAC, else through
    :func:`resolve_known_site` on the identity the neighbours announce for it."""
    found: dict[int, tuple[Site, str]] = {}
    if nac is not None:
        for site, system in keyup.sites:
            if site.nac == nac and _wacn_ok(system, wacn):
                found.setdefault(site.id, (site, "nac"))
    if not found:
        for row in adjacent:
            site = resolve_known_site(keyup.index, row.system_id_p25, row.rfss, row.site_number)
            if site is not None:
                found.setdefault(site.id, (site, "adjacent_identity"))
    return sorted(found.values(), key=lambda item: item[0].id)


# ---------------------------------------------------------------------------------------
# findings
# ---------------------------------------------------------------------------------------


@dataclass
class Finding:
    """One site of the list, its majority control channel and keyup's three sources."""

    kind: str
    site: str | None
    wacn: int | None
    system_id: int | None  # the list's NETSYS
    nac: int | None
    list_control_hz: int
    list_rows: int  # rows naming this site
    list_control_rows: int  # rows of those carrying a CNTRL
    list_majority_rows: int  # rows agreeing with the majority CNTRL
    list_control_counts: dict[int, int]
    disagrees_with: list[str]
    keyup_sites: list[dict[str, Any]]
    site_frequencies: list[dict[str, Any]]
    adjacent_sites: list[dict[str, Any]]
    rr_sites: list[dict[str, Any]]

    @property
    def majority_share(self) -> float:
        return self.list_majority_rows / self.list_control_rows if self.list_control_rows else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "site": self.site,
            "wacn": self.wacn,
            "wacn_hex": _hex(self.wacn, 5),
            "system_id": self.system_id,
            "system_id_hex": _hex(self.system_id),
            "nac": self.nac,
            "nac_hex": _hex(self.nac),
            "list": {
                "control_frequency_hz": self.list_control_hz,
                "control_mhz": _mhz(self.list_control_hz),
                "rows": self.list_rows,
                "control_rows": self.list_control_rows,
                "majority_rows": self.list_majority_rows,
                "majority_share": round(self.majority_share, 4),
                "control_counts": [
                    {"control_frequency_hz": hz, "rows": n}
                    for hz, n in sorted(self.list_control_counts.items(), key=lambda i: (-i[1], i[0]))
                ],
            },
            "disagrees_with": self.disagrees_with,
            "keyup_sites": self.keyup_sites,
            "site_frequencies": self.site_frequencies,
            "adjacent_sites": self.adjacent_sites,
            "rr_sites": self.rr_sites,
        }


def _kind(
    known_keyup: bool, known_rr: bool, values: dict[str, set[int]], majority: int
) -> tuple[str, list[str]]:
    disagrees = [source for source in SOURCES if values[source] and majority not in values[source]]
    if not known_keyup:
        return "unknown_to_keyup", disagrees
    if disagrees:
        return "disagree", disagrees
    if not known_rr:
        return "unknown_to_rr", disagrees
    return "agree", disagrees


def crosscheck_control_channels(
    session: Session,
    tuples: Mapping[TupleKey, int] | Iterable[Sequence[Any] | Mapping[str, Any]],
) -> list[Finding]:
    """Cross-check the list's control channels against keyup and RR; reads only.

    ``tuples`` is a :func:`gather` counter (or the equivalent sequences / report dicts).
    One finding per list site that carries a control channel; a site with no ``CNTRL`` on
    any row has nothing to corroborate and is left out (:func:`summarise` counts it).
    """
    keyup = _Keyup.load(session)
    findings: list[Finding] = []
    for group in _aggregate(_normalise_tuples(tuples)):
        majority = _majority(group.control)
        if majority is None:
            continue
        nac = _majority(group.nac)
        netsys = _majority(group.netsys)
        wacn = _majority(group.wacn)
        ids = {value for value in (netsys, nac) if value is not None}

        adjacent = [row for row in keyup.adjacent if row.system_id_p25 in ids]
        sites = _match_sites(keyup, adjacent, nac, wacn)
        site_ids = {site.id for site, _ in sites}
        frequencies = [row for site_id in sorted(site_ids) for row in keyup.controls.get(site_id, [])]
        rr = [row for row in keyup.rr if nac is not None and row.nac == nac]

        values = {
            "site_frequencies": {row.frequency_hz for row in frequencies},
            "adjacent_sites": {row.control_frequency_hz for row in adjacent if row.control_frequency_hz},
            "rr_sites": {row.control_frequency_hz for row in rr if row.control_frequency_hz},
        }
        kind, disagrees = _kind(bool(sites or adjacent), bool(rr), values, majority)
        findings.append(
            Finding(
                kind=kind,
                site=group.site_text,
                wacn=wacn,
                system_id=netsys,
                nac=nac,
                list_control_hz=majority,
                list_rows=group.rows,
                list_control_rows=sum(group.control.values()),
                list_majority_rows=group.control[majority],
                list_control_counts=dict(group.control),
                disagrees_with=disagrees,
                keyup_sites=[
                    {
                        "id": site.id,
                        "name": site.name,
                        "system_id": site.system_id,
                        "nac": site.nac,
                        "match": how,
                    }
                    for site, how in sites
                ],
                site_frequencies=[
                    {
                        "site_id": row.site_id,
                        "frequency_hz": row.frequency_hz,
                        "role": row.role,
                        "source": row.source,
                        "last_seen_at": _iso(row.last_seen_at),
                    }
                    for row in frequencies
                ],
                adjacent_sites=[
                    {
                        "announced_by_site_id": row.site_id,
                        "system_id_p25": row.system_id_p25,
                        "rfss": row.rfss,
                        "site_number": row.site_number,
                        "control_frequency_hz": row.control_frequency_hz,
                        "last_seen_at": _iso(row.last_seen_at),
                    }
                    for row in adjacent
                ],
                rr_sites=[
                    {
                        "id": row.id,
                        "system_id": row.system_id,
                        "rr_site_id": row.rr_site_id,
                        "name": row.name,
                        "county": row.county,
                        "nac": row.nac,
                        "control_frequency_hz": row.control_frequency_hz,
                    }
                    for row in rr
                ],
            )
        )
    return findings


def summarise(
    findings: Sequence[Finding],
    tuples: Mapping[TupleKey, int] | Iterable[Sequence[Any] | Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Counts for the report header: findings by kind and how far the list agrees with
    itself (rows on each site's majority control channel, sites where every row agrees)."""
    control_rows = sum(f.list_control_rows for f in findings)
    majority_rows = sum(f.list_majority_rows for f in findings)
    summary: dict[str, Any] = {
        "sites_with_control": len(findings),
        "by_kind": {kind: sum(1 for f in findings if f.kind == kind) for kind in FINDING_KINDS},
        "control_rows": control_rows,
        "majority_rows": majority_rows,
        "majority_share": round(majority_rows / control_rows, 4) if control_rows else None,
        "unanimous_sites": sum(1 for f in findings if len(f.list_control_counts) == 1),
    }
    if tuples is not None:
        summary["sites_without_control"] = sum(
            1 for group in _aggregate(_normalise_tuples(tuples)) if not group.control
        )
    return summary


CSV_COLUMNS = (
    "kind",
    "site",
    "wacn_hex",
    "system_id_hex",
    "nac_hex",
    "list_control_mhz",
    "list_rows",
    "list_control_rows",
    "list_majority_rows",
    "list_majority_share",
    "list_other_mhz",
    "disagrees_with",
    "keyup_sites",
    "site_frequencies_mhz",
    "adjacent_sites_mhz",
    "rr_sites",
    "rr_sites_mhz",
)


def _csv_row(item: Mapping[str, Any]) -> list[Any]:
    listed = item["list"]
    others = [c["control_frequency_hz"] for c in listed["control_counts"]][1:]
    return [
        item["kind"],
        item["site"],
        item["wacn_hex"],
        item["system_id_hex"],
        item["nac_hex"],
        listed["control_mhz"],
        listed["rows"],
        listed["control_rows"],
        listed["majority_rows"],
        listed["majority_share"],
        " ".join(_mhz(hz) or "" for hz in others),
        " ".join(item["disagrees_with"]),
        " ".join(f"{s['id']}:{s['name']}" for s in item["keyup_sites"]),
        " ".join(f"{_mhz(r['frequency_hz'])}({r['source']}/{r['role']})" for r in item["site_frequencies"]),
        " ".join(_mhz(r["control_frequency_hz"]) or "-" for r in item["adjacent_sites"]),
        " ".join(f"{r['id']}:{r['name'] or ''}" for r in item["rr_sites"]),
        " ".join(_mhz(r["control_frequency_hz"]) or "-" for r in item["rr_sites"]),
    ]


def findings_csv(findings: Iterable[Finding | Mapping[str, Any]]) -> str:
    """The findings as CSV (header :data:`CSV_COLUMNS`); takes findings or their dicts,
    so a stored report's ``control_channels.findings`` renders the same way."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for finding in findings:
        item = finding.as_dict() if isinstance(finding, Finding) else finding
        writer.writerow(["" if cell is None else cell for cell in _csv_row(item)])
    return buffer.getvalue()


# ---------------------------------------------------------------------------------------
# the dry-run report section
# ---------------------------------------------------------------------------------------


def report_section(session: Session, plan: ImportPlan) -> dict[str, Any]:
    """``REPORT_HOOKS["control_channels"]``: the cross-check over the rows the plan kept.

    Rows the planner rejected or skipped (a system mapped to ``skip``) are left out, the
    same rows the report's ``tuples`` list leaves out.
    """
    from app.ingest.radio_alias_import import REPORT_LIST_CAP  # noqa: PLC0415 - import cycle

    counts = gather(row.record for row in plan.rows if row.status not in ("rejected", "skipped"))
    findings = crosscheck_control_channels(session, counts)
    tuples = [
        {
            "site": site,
            "wacn": wacn,
            "system_id": netsys,
            "nac": nac,
            "control_frequency_hz": hz,
            "rows": count,
        }
        for (site, wacn, netsys, nac, hz), count in sorted(
            counts.items(), key=lambda item: (str(item[0][0]), -item[1])
        )
    ]
    return {
        "note": "external corroboration only; nothing from the list's CNTRL/NAC/NETSYS is stored",
        "summary": summarise(findings, counts),
        "findings": [finding.as_dict() for finding in findings][:REPORT_LIST_CAP],
        # the same findings as the CLI's ``--format csv``, for a download beside the
        # per-row report.csv
        "csv": findings_csv(findings[:REPORT_LIST_CAP]),
        "tuples": tuples[:REPORT_LIST_CAP],
    }
