"""Who was paged: a call's stored tones matched against the tone plan (docs/TONE_PAGES.md).

:mod:`app.audioproc.tones` says *that* a call carries a page and at which frequencies; this
module says *whose* page it was.  It is pure — the stored ``audio_meta.tones`` segments and
the plan's entries in, an ordered list of :class:`PageMatch` out — so the same function
runs inside the audio pass (:func:`app.services.pages.record_pages`) and over the archive
(``keyup pages rematch``) without re-reading any audio.

**What is matched, in this order**, each step taking the segments it uses so nothing is
counted twice:

1. *warble runs* — three or more short segments (each under :data:`MAX_WARBLE_HALF_S`)
   alternating between two frequencies with gaps under :data:`~app.audioproc.tones.MAX_PATTERN_GAP_S`,
   or one frequency struck three or more times within :data:`~app.audioproc.tones.MAX_REPEAT_GAP_S`
   (a warble whose quiet halves the detector could not see).  Adjacent runs at the same
   frequencies are one run.  A ``warble`` entry matches either order of its two tones.
2. *two-tone pairs* — two consecutive segments, each at least
   :data:`~app.audioproc.tones.MIN_PAIR_TONE_S`, at least
   :data:`~app.audioproc.tones.MIN_PAIR_SPREAD_HZ` apart and no more than
   :data:`~app.audioproc.tones.MAX_TONE_GAP_S` between them — the detector's own pairing
   rule.  A ``two_tone`` entry is **ordered**: 620 then 850 is not 850 then 620.  Stacked
   pages (several pairs back to back) are split in the phasing that leaves the fewest
   tones unexplained (:func:`_phase`).  A pair no entry matches is
   still reported, with ``entry`` ``None``: it is what the suggestions are built from.  A
   detector dropout that split one long tone into two fragments is mended first.
3. *single tones* — what is left, at least :data:`~app.audioproc.tones.MIN_SINGLE_TONE_S`
   long, against ``single`` entries.  An unmatched single tone is not reported: a lone
   steady tone is what a console alert beep is, and that is not a page.

Every comparison is ``|measured - planned| <= tolerance_hz`` (inclusive).  When several
entries fit one pair the closest wins, ties to the lower id, so a page is one match.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.audioproc.tones import (
    MAX_PATTERN_GAP_S,
    MAX_REPEAT_GAP_S,
    MAX_TONE_GAP_S,
    MIN_PAIR_SPREAD_HZ,
    MIN_PAIR_TONE_S,
    MIN_PATTERN_SEGMENTS,
    MIN_SINGLE_TONE_S,
    SAME_TONE_HZ,
)

__all__ = [
    "DEFAULT_TOLERANCE_HZ",
    "MAX_WARBLE_HALF_S",
    "PageMatch",
    "PlanEntry",
    "Segment",
    "match_pages",
    "parse_segments",
]

#: The tolerance a new entry gets.  A P25 vocoder moves a tone by 5-10 Hz; fifteen covers
#: that with room, and is still far inside the 50 Hz the detector needs to call two tones
#: different.
DEFAULT_TOLERANCE_HZ = 15.0
#: The longest segment that can be half of a warble.  Warble halves measure 0.25-0.28 s and
#: the shortest A tone of a two-tone page is about 0.75 s, so 0.6 s keeps the two apart —
#: without it a page sent twice (A B A B) would read as a very slow warble.
MAX_WARBLE_HALF_S = 0.6
#: Segments overlap by one analysis hop (16 ms) when they are consecutive in frame numbering
#: (:func:`app.audioproc.tones._absorb`); a gap this negative is still "adjacent".
_OVERLAP_S = 0.02


@dataclass(frozen=True)
class Segment:
    """One stored tone segment: ``audio_meta.tones[i]``."""

    start_s: float
    end_s: float
    hz: float

    @property
    def duration_s(self) -> float:
        return self.end_s - self.start_s


@dataclass(frozen=True)
class PlanEntry:
    """The matcher's view of a ``tone_plan_entries`` row."""

    id: int
    label: str
    kind: str
    a_hz: float
    b_hz: float | None = None
    tolerance_hz: float = DEFAULT_TOLERANCE_HZ
    role: str = "department"


@dataclass(frozen=True)
class PageMatch:
    """One page found in a call.  ``entry`` is ``None`` for a pair (or warble) nobody named."""

    entry: PlanEntry | None
    kind: str
    start_s: float
    end_s: float
    #: the measured frequencies: A then B for a pair, low then high for a warble
    a_hz: float
    b_hz: float | None


def parse_segments(tones: Any) -> list[Segment]:
    """``audio_meta.tones`` as :class:`Segment` objects in time order; junk is skipped."""
    out: list[Segment] = []
    if not isinstance(tones, list | tuple):
        return out
    for item in tones:
        if not isinstance(item, Mapping):
            continue
        try:
            segment = Segment(float(item["start_s"]), float(item["end_s"]), float(item["hz"]))
        except (KeyError, TypeError, ValueError):
            continue
        if segment.end_s > segment.start_s and segment.hz > 0:
            out.append(segment)
    out.sort(key=lambda s: (s.start_s, s.end_s))
    return out


def _near(measured: float, planned: float | None, tolerance: float) -> bool:
    return planned is not None and abs(measured - planned) <= tolerance + 1e-9


def _gap(first: Segment, second: Segment) -> float:
    return second.start_s - first.end_s


# --------------------------------------------------------------------------------------
# step 1: warbles
# --------------------------------------------------------------------------------------


@dataclass
class _Run:
    members: list[Segment]
    #: one centre for a repeated tone, two (low, high) for an alternating one
    centres: tuple[float, ...]


def _alternating(segments: list[Segment], start: int) -> list[int]:
    """Indices of the alternating chain that starts at ``start`` (just ``start`` if none)."""
    chain = [start]
    if segments[start].duration_s > MAX_WARBLE_HALF_S:
        return chain
    for index in range(start + 1, len(segments)):
        segment, previous = segments[index], segments[chain[-1]]
        if not -_OVERLAP_S <= _gap(previous, segment) <= MAX_PATTERN_GAP_S + 1e-9:
            break
        if segment.duration_s > MAX_WARBLE_HALF_S:
            break
        if abs(segment.hz - previous.hz) < MIN_PAIR_SPREAD_HZ:
            break
        if len(chain) >= 2 and abs(segment.hz - segments[chain[-2]].hz) > SAME_TONE_HZ:  # noqa: PLR2004
            break
        chain.append(index)
    return chain


def _repeated(segments: list[Segment], start: int) -> list[int]:
    """Indices of the same-frequency chain that starts at ``start`` (just ``start`` if none)."""
    chain = [start]
    first = segments[start]
    if first.duration_s > MAX_WARBLE_HALF_S:
        return chain
    for index in range(start + 1, len(segments)):
        segment, previous = segments[index], segments[chain[-1]]
        if not -_OVERLAP_S <= _gap(previous, segment) <= MAX_REPEAT_GAP_S + 1e-9:
            break
        if segment.duration_s > MAX_WARBLE_HALF_S or abs(segment.hz - first.hz) > SAME_TONE_HZ:
            break
        chain.append(index)
    return chain


def _centres(members: list[Segment]) -> tuple[float, ...]:
    """The run's distinct frequencies (clustered at the detector's same-tone width), sorted."""
    groups: list[list[float]] = []
    for segment in members:
        for group in groups:
            if abs(segment.hz - statistics.median(group)) <= SAME_TONE_HZ:
                group.append(segment.hz)
                break
        else:
            groups.append([segment.hz])
    return tuple(sorted(statistics.median(group) for group in groups))


def _find_runs(segments: list[Segment]) -> tuple[list[_Run], set[int]]:
    """The warble runs, and the indices of the segments they took."""
    runs: list[_Run] = []
    taken: set[int] = set()
    for finder in (_alternating, _repeated):
        index = 0
        while index < len(segments):
            if index in taken:
                index += 1
                continue
            ids = finder(segments, index)
            if len(ids) >= MIN_PATTERN_SEGMENTS and not taken.intersection(ids):
                taken.update(ids)
                chain = [segments[i] for i in ids]
                runs.append(_Run(members=chain, centres=_centres(chain)))
                index = ids[-1] + 1
            else:
                index += 1
    runs.sort(key=lambda run: run.members[0].start_s)
    # A warble with one frayed half reads as two runs back to back; they are one page.
    merged: list[_Run] = []
    for run in runs:
        if merged:
            last = merged[-1]
            close = _gap(last.members[-1], run.members[0]) <= MAX_REPEAT_GAP_S + 1e-9
            same = all(
                any(abs(centre - other) <= SAME_TONE_HZ for other in last.centres)
                for centre in run.centres
            ) or all(
                any(abs(centre - other) <= SAME_TONE_HZ for other in run.centres)
                for centre in last.centres
            )
            if close and same:
                members = sorted(last.members + run.members, key=lambda s: s.start_s)
                merged[-1] = _Run(members=members, centres=_centres(members))
                continue
        merged.append(run)
    return merged, taken


def _warble_fit(run: _Run, entry: PlanEntry) -> float | None:
    """How far the run is from the entry (sum of errors), or ``None`` when it does not fit."""
    tol = entry.tolerance_hz
    planned = sorted(hz for hz in (entry.a_hz, entry.b_hz) if hz is not None)
    if len(run.centres) == 2 and len(planned) == 2:  # noqa: PLR2004 - a pair
        low, high = run.centres
        if _near(low, planned[0], tol) and _near(high, planned[1], tol):
            return abs(low - planned[0]) + abs(high - planned[1])
        return None
    if len(run.centres) == 1:
        errors = [abs(run.centres[0] - hz) for hz in planned if _near(run.centres[0], hz, tol)]
        return min(errors) if errors else None
    return None


# --------------------------------------------------------------------------------------
# steps 2 and 3: pairs, then singles
# --------------------------------------------------------------------------------------


def _mend(segments: list[Segment]) -> list[Segment]:
    """Join fragments of one tone the detector split at a dropout."""
    out: list[Segment] = []
    for segment in segments:
        if out:
            last = out[-1]
            if (
                _gap(last, segment) <= MAX_PATTERN_GAP_S + 1e-9
                and abs(segment.hz - last.hz) < MIN_PAIR_SPREAD_HZ
            ):
                total = last.duration_s + segment.duration_s
                hz = (last.hz * last.duration_s + segment.hz * segment.duration_s) / total
                out[-1] = Segment(last.start_s, max(last.end_s, segment.end_s), hz)
                continue
        out.append(segment)
    return out


def _pairable(first: Segment, second: Segment) -> bool:
    return (
        _gap(first, second) <= MAX_TONE_GAP_S + 1e-9
        and abs(second.hz - first.hz) >= MIN_PAIR_SPREAD_HZ
        and first.duration_s + 1e-9 >= MIN_PAIR_TONE_S
        and second.duration_s + 1e-9 >= MIN_PAIR_TONE_S
    )


def _best(candidates: Iterable[tuple[float, PlanEntry]]) -> PlanEntry | None:
    ranked = sorted(candidates, key=lambda item: (item[0], item[1].id))
    return ranked[0][1] if ranked else None


def _pair_entry(first: Segment, second: Segment, entries: Sequence[PlanEntry]) -> PlanEntry | None:
    return _best(
        (abs(first.hz - e.a_hz) + abs(second.hz - (e.b_hz or 0.0)), e)
        for e in entries
        if e.kind == "two_tone"
        and _near(first.hz, e.a_hz, e.tolerance_hz)
        and _near(second.hz, e.b_hz, e.tolerance_hz)
    )


def _single_entry(segment: Segment, entries: Sequence[PlanEntry]) -> PlanEntry | None:
    return _best(
        (abs(segment.hz - e.a_hz), e)
        for e in entries
        if e.kind == "single" and _near(segment.hz, e.a_hz, e.tolerance_hz)
    )


def _single_fit(segment: Segment, entries: Sequence[PlanEntry]) -> PlanEntry | None:
    if segment.duration_s + 1e-9 < MIN_SINGLE_TONE_S:
        return None
    return _single_entry(segment, entries)


def _phase(rest: list[Segment], entries: Sequence[PlanEntry]) -> list[PageMatch]:
    """Pair the leftover segments in the phasing that explains the most of them.

    A stack can be read two ways wherever a tone could be the B of one pair or the A of
    the next: ``500 700 900 1100`` is ``500/700 + 900/1100`` or ``700/900`` between two
    orphans.  Every phasing is scored, over the whole stack, by (orphan tones, then named
    pages, then total hertz off the plan) and the best one is kept.  An orphan a ``single``
    entry names is not an orphan.  Unnamed pairs are kept: they are what the suggestions
    are built from.  Dynamic programming from the end, so it is linear in the stack.
    """
    count = len(rest)
    # best[i] = (score, choices) for rest[i:]; a choice is (index, partner index or None, entry)
    best: list[tuple[tuple[int, int, float], list[tuple[int, int | None, PlanEntry | None]]]] = [
        ((0, 0, 0.0), []) for _ in range(count + 1)
    ]
    for index in range(count - 1, -1, -1):
        segment = rest[index]
        single = _single_fit(segment, entries)
        tail_score, tail = best[index + 1]
        if single is not None:
            score = (tail_score[0], tail_score[1] - 1, tail_score[2] + abs(segment.hz - single.a_hz))
        else:
            score = (tail_score[0] + 1, tail_score[1], tail_score[2])
        chosen = (score, [(index, None, single), *tail])
        if index + 1 < count and _pairable(segment, rest[index + 1]):
            second = rest[index + 1]
            entry = _pair_entry(segment, second, entries)
            pair_score, pair_tail = best[index + 2]
            error = abs(segment.hz - entry.a_hz) + abs(second.hz - (entry.b_hz or 0.0)) if entry else 0.0
            score = (pair_score[0], pair_score[1] - (1 if entry else 0), pair_score[2] + error)
            if score < chosen[0]:
                chosen = (score, [(index, index + 1, entry), *pair_tail])
        best[index] = chosen

    out: list[PageMatch] = []
    for index, partner, entry in best[0][1]:
        first = rest[index]
        if partner is not None:
            second = rest[partner]
            out.append(PageMatch(entry, "two_tone", first.start_s, second.end_s, first.hz, second.hz))
        elif entry is not None:
            out.append(PageMatch(entry, "single", first.start_s, first.end_s, first.hz, None))
    return out


def match_pages(
    tones: Any, pattern: str | None, entries: Sequence[PlanEntry]
) -> list[PageMatch]:
    """Every page in one call, in time order (see the module docstring for the rules).

    ``tones`` is ``audio_meta.tones`` as stored; ``pattern`` is ``audio_meta.tone_pattern``,
    and ``none`` short-circuits.  ``entries`` are the enabled entries that apply to this
    call — the caller has already narrowed them to its system and talkgroup.
    """
    if pattern == "none":
        return []
    segments = parse_segments(tones)
    if not segments:
        return []
    found: list[PageMatch] = []

    runs, used = _find_runs(segments)
    warbles = [e for e in entries if e.kind == "warble"]
    for run in runs:
        entry = _best(
            (fit, e) for e in warbles if (fit := _warble_fit(run, e)) is not None
        )
        low, high = run.centres[0], run.centres[-1]
        found.append(
            PageMatch(
                entry=entry,
                kind="warble",
                start_s=run.members[0].start_s,
                end_s=max(s.end_s for s in run.members),
                a_hz=low,
                b_hz=high if len(run.centres) > 1 else None,
            )
        )

    rest = _mend([s for i, s in enumerate(segments) if i not in used])
    found.extend(_phase(rest, entries))
    found.sort(key=lambda match: match.start_s)
    return found
