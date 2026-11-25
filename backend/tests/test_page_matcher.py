"""The tone-plan matcher (:mod:`app.audioproc.pages`): pure, so every rule is pinned here.

The segment shapes are the ones the detector stores (``audio_meta.tones``): a two-tone page
is an A tone of about a second and a B tone of about three; a warble is 0.25 s halves
alternating; a P25 vocoder moves each tone by 5-10 Hz.  The departments are fictional.
"""

from __future__ import annotations

from app.audioproc.pages import (
    DEFAULT_TOLERANCE_HZ,
    PlanEntry,
    match_pages,
    parse_segments,
)

RIVERBEND = PlanEntry(1, "Riverbend FD", "two_tone", 620.0, 850.0)
STATION_7 = PlanEntry(2, "Station 7", "two_tone", 620.0, 750.0)
ALL_CALL = PlanEntry(3, "All-call warble", "warble", 470.0, 880.0, role="general")
LONG_TONE = PlanEntry(4, "Trailing long tone", "single", 995.0, None, role="general")
PLAN = [RIVERBEND, STATION_7, ALL_CALL, LONG_TONE]


def seg(start: float, end: float, hz: float) -> dict[str, float]:
    return {"start_s": start, "end_s": end, "hz": hz}


def pair(start: float, a_hz: float, b_hz: float, *, a_len: float = 1.0) -> list[dict[str, float]]:
    """A Quik-Call style page: the A tone, a 50 ms gap, a three-second B tone."""
    return [seg(start, start + a_len, a_hz), seg(start + a_len + 0.05, start + a_len + 3.05, b_hz)]


def warble(start: float, count: int = 8, low: float = 470.0, high: float = 880.0) -> list[dict[str, float]]:
    return [
        seg(start + i * 0.27, start + i * 0.27 + 0.25, low if i % 2 == 0 else high)
        for i in range(count)
    ]


def labels(matches) -> list[str | None]:  # noqa: ANN001
    return [m.entry.label if m.entry else None for m in matches]


def test_a_two_tone_page_matches_its_entry_with_the_measured_tones() -> None:
    matches = match_pages(pair(1.2, 624.0, 846.0), "two_tone", PLAN)
    assert labels(matches) == ["Riverbend FD"]
    (match,) = matches
    assert match.kind == "two_tone"
    assert match.start_s == 1.2
    assert (match.a_hz, match.b_hz) == (624.0, 846.0)


def test_stacked_pages_are_matched_pair_by_pair_and_the_trailing_tone_separately() -> None:
    tones = pair(0.5, 618.0, 853.0) + pair(4.8, 623.0, 744.0) + [seg(9.0, 11.0, 993.0)]
    matches = match_pages(tones, "two_tone", PLAN)
    assert labels(matches) == ["Riverbend FD", "Station 7", "Trailing long tone"]
    assert [m.kind for m in matches] == ["two_tone", "two_tone", "single"]
    assert [m.start_s for m in matches] == sorted(m.start_s for m in matches)


def test_the_tolerance_is_inclusive_at_its_edge_and_exclusive_past_it() -> None:
    edge = 620.0 + DEFAULT_TOLERANCE_HZ
    assert labels(match_pages(pair(0, edge, 850.0), "two_tone", PLAN)) == ["Riverbend FD"]
    # 15.5 Hz off: no entry, but still a pair — reported unnamed for the suggestions
    assert labels(match_pages(pair(0, edge + 0.5, 850.0), "two_tone", PLAN)) == [None]


def test_a_two_tone_entry_is_ordered() -> None:
    """850 then 620 is somebody else's page, not Riverbend's sent backwards."""
    matches = match_pages(pair(0, 850.0, 620.0), "two_tone", PLAN)
    assert labels(matches) == [None]
    assert (matches[0].a_hz, matches[0].b_hz) == (850.0, 620.0)


def test_a_wider_tolerance_on_one_entry_is_its_own() -> None:
    loose = PlanEntry(9, "Hill County FD", "two_tone", 700.0, 900.0, tolerance_hz=30.0)
    assert labels(match_pages(pair(0, 728.0, 905.0), "two_tone", [loose])) == ["Hill County FD"]


def test_the_closest_entry_wins_when_two_fit() -> None:
    near = PlanEntry(5, "Near", "two_tone", 630.0, 850.0)
    far = PlanEntry(6, "Far", "two_tone", 618.0, 850.0)
    assert labels(match_pages(pair(0, 628.0, 850.0), "two_tone", [far, near])) == ["Near"]


def test_a_warble_matches_either_order_and_names_its_low_and_high_tone() -> None:
    for low_first in (True, False):
        tones = warble(0.3) if low_first else warble(0.3, low=880.0, high=470.0)
        matches = match_pages(tones, "warble", PLAN)
        assert labels(matches) == ["All-call warble"]
        assert (matches[0].a_hz, matches[0].b_hz) == (470.0, 880.0)
        assert matches[0].kind == "warble"


def test_a_warble_followed_by_a_pair_is_the_general_alert_and_the_department() -> None:
    tones = warble(0.2) + pair(2.6, 621.0, 849.0)
    assert labels(match_pages(tones, "warble", PLAN)) == ["All-call warble", "Riverbend FD"]


def test_a_warble_with_a_frayed_half_is_one_page_not_two() -> None:
    tones = warble(0.0, count=10)
    del tones[3]  # one high half lost: two alternating runs either side of a 0.29 s hole
    matches = match_pages(tones, "warble", PLAN)
    assert labels(matches) == ["All-call warble"]
    assert (matches[0].start_s, matches[0].end_s) == (tones[0]["start_s"], tones[-1]["end_s"])


def test_a_warble_whose_low_halves_went_unseen_still_matches() -> None:
    """Only the high halves cleared the detector: one frequency struck four times."""
    tones = [seg(0.2 + i * 0.5, 0.45 + i * 0.5, 878.0) for i in range(4)]
    assert labels(match_pages(tones, "alert", PLAN)) == ["All-call warble"]


def test_a_page_sent_twice_is_two_pairs_not_a_slow_warble() -> None:
    tones = pair(0.0, 620.0, 850.0) + pair(4.1, 620.0, 850.0)
    assert labels(match_pages(tones, "two_tone", PLAN)) == ["Riverbend FD", "Riverbend FD"]


def test_a_single_steady_console_tone_is_not_a_page() -> None:
    assert match_pages([seg(0.1, 1.4, 810.0)], "single", PLAN) == []


def test_a_single_entry_needs_a_long_enough_tone() -> None:
    assert match_pages([seg(0.0, 0.3, 995.0)], "single", PLAN) == []
    assert labels(match_pages([seg(0.0, 1.5, 990.0)], "single", PLAN)) == ["Trailing long tone"]


def test_an_unknown_leading_tone_does_not_steal_the_a_tone_of_a_known_pair() -> None:
    tones = [seg(0.0, 1.0, 1100.0)] + pair(1.1, 620.0, 750.0)
    assert labels(match_pages(tones, "two_tone", PLAN)) == ["Station 7"]


def test_a_b_tone_split_at_a_dropout_is_mended_before_pairing() -> None:
    tones = [seg(0.0, 1.0, 620.0), seg(1.05, 2.2, 851.0), seg(2.25, 4.0, 849.0)]
    matches = match_pages(tones, "two_tone", PLAN)
    assert labels(matches) == ["Riverbend FD"]
    assert matches[0].end_s == 4.0


def test_pairing_follows_the_detector_limits() -> None:
    # 0.3 s A tone: too short to be half of a pair
    assert match_pages([seg(0.0, 0.3, 620.0), seg(0.35, 3.3, 850.0)], "two_tone", PLAN) == []
    # a 0.6 s silence between them: two tones, not a pair
    assert match_pages(
        [seg(0.0, 1.0, 620.0), seg(1.6, 4.6, 850.0)], "two_tone", [RIVERBEND]
    ) == []


def test_no_entries_still_reports_the_pair_for_the_suggestions() -> None:
    matches = match_pages(pair(0.0, 660.0, 600.0), "two_tone", [])
    assert labels(matches) == [None]
    assert matches[0].kind == "two_tone"


def test_nothing_to_match() -> None:
    assert match_pages([], "none", PLAN) == []
    assert match_pages(pair(0, 620.0, 850.0), "none", PLAN) == []
    assert match_pages(None, None, PLAN) == []


def test_parse_segments_skips_junk_and_sorts() -> None:
    parsed = parse_segments([seg(2, 3, 600), {"start_s": "x"}, "bad", seg(0, 1, 500), seg(1, 1, 400)])
    assert [s.start_s for s in parsed] == [0.0, 2.0]


def test_the_detector_and_the_matcher_agree_on_a_stacked_page() -> None:
    """End to end on synthetic audio: detect_tones' segments go straight into the matcher."""
    import numpy as np  # noqa: PLC0415

    from app.audioproc.tones import detect_tones, report_as_dict  # noqa: PLC0415

    rate = 8000

    def tone(hz: float, seconds: float) -> np.ndarray:
        return 0.5 * np.sin(2.0 * np.pi * hz * np.arange(int(rate * seconds)) / rate)

    def gap(seconds: float) -> np.ndarray:
        return np.zeros(int(rate * seconds))

    signal = np.concatenate(
        [gap(0.4), tone(626, 1.0), gap(0.05), tone(844, 3.0), gap(0.6),
         tone(615, 1.0), gap(0.05), tone(756, 3.0), gap(0.5)]
    )  # fmt: skip
    meta = report_as_dict(detect_tones(signal, rate))
    assert labels(match_pages(meta["tones"], meta["tone_pattern"], PLAN)) == ["Riverbend FD", "Station 7"]


def test_a_stack_is_read_in_the_phasing_that_explains_every_tone() -> None:
    """500/700 then 900/1100 — not the 700/900 that straddles the two pairs."""
    straddle = PlanEntry(11, "Straddle FD", "two_tone", 700.0, 900.0)
    second = PlanEntry(12, "Lakeside FD", "two_tone", 900.0, 1100.0)
    tones = pair(0.0, 500.0, 700.0) + pair(4.2, 900.0, 1100.0)
    matches = match_pages(tones, "two_tone", [straddle, second])
    assert labels(matches) == [None, "Lakeside FD"]
    assert [(m.a_hz, m.b_hz) for m in matches] == [(500.0, 700.0), (900.0, 1100.0)]


def test_a_single_entry_counts_as_explaining_its_tone_in_the_phasing() -> None:
    """A B tone followed by the trailing long tone: the pair keeps its B, the tail is a single."""
    tones = pair(0.0, 620.0, 850.0) + [seg(4.2, 6.2, 995.0)]
    assert labels(match_pages(tones, "two_tone", PLAN)) == ["Riverbend FD", "Trailing long tone"]
