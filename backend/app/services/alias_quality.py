"""How an alias value is compared, and whether it looks like a name at all (P1, P2, P8).

The comparison forms (:func:`clean`, :func:`normalise`) and the truncation test
(:func:`is_truncated`) were written for the alias rule in :mod:`app.services.alias`, which
re-exports them; the quality predicates below are what the on-air promotion job
(:mod:`app.services.alias_promotion`) uses to keep values that are not names out of
``radios.alias``, and what the suspect-alias report (P8) will count.

A value that fails :func:`ineligible_reason` is still *recorded* as a candidate — the radio's
page can show it — but it is never promoted:

``empty``
    nothing left once trailing NULs and whitespace are removed;
``numeric_only``
    digits (and separators) only — usually a unit number or the radio id, not a name;
``corrupt_chars``
    ``?``, ``~`` or ``*``: the decoder's mark for a character it could not read, or the
    last-character bit-error pattern seen in sighting lists.

The suspect-alias report (P8, :mod:`app.services.suspect_aliases`) adds the per-value tests
below that are not reasons to refuse a promotion but are worth an operator's look:
:func:`equals_radio_id`, :func:`find_test_keyword` and :func:`county_prefix_mismatch`.  The rules
that compare one radio's alias with others' (``head7``, ``shared_alias``) and the on-air
conflict (``conflicting_talker``) are evaluated there, over the whole table.
"""

from __future__ import annotations

import re

#: The length a truncating list format cuts aliases at.
HEAD7 = 7

#: Characters that mark an unreadable or bit-errored character in a decoded alias.
CORRUPT_CHARS = frozenset("?~*")

_SPACES = re.compile(r"\s+")
#: Digits with the separators a unit number is written with; no letter anywhere.
_NUMERIC = re.compile(r"[0-9][0-9 ._\-/#]*")


def clean(value: str | None) -> str | None:
    """The value as stored: trailing NULs and outer whitespace removed; ``None`` if empty."""
    if value is None:
        return None
    text_ = value.replace("\x00", " ").strip()
    return text_ or None


def normalise(value: str | None) -> str:
    """The comparison form: cleaned, inner whitespace collapsed, case-folded."""
    return _SPACES.sub(" ", clean(value) or "").casefold()


def is_truncated(value: str | None, confidence: str | None) -> bool:
    """Whether ``value`` may be the first seven characters of a longer alias."""
    if not value:
        return False
    if confidence == "head7":
        return True
    return confidence != "full" and len(normalise(value)) == HEAD7


def is_head7(value: str | None, confidence: str | None = None) -> bool:
    """The plan's name for :func:`is_truncated`."""
    return is_truncated(value, confidence)


def is_numeric_only(value: str | None) -> bool:
    """Digits and separators only (``466``, ``57-213``): a number, not a name."""
    text_ = clean(value)
    return text_ is not None and _NUMERIC.fullmatch(text_) is not None


def has_corrupt_chars(value: str | None) -> bool:
    """Whether the value carries a character the decoder marks as unreadable."""
    return any(char in CORRUPT_CHARS for char in clean(value) or "")


def ineligible_reason(value: str | None) -> str | None:
    """Why ``value`` must never be promoted to a radio's alias, or ``None`` if it may be."""
    if clean(value) is None:
        return "empty"
    if is_numeric_only(value):
        return "numeric_only"
    if has_corrupt_chars(value):
        return "corrupt_chars"
    return None


def is_eligible(value: str | None) -> bool:
    """Whether ``value`` looks like a name that may become a radio's alias."""
    return ineligible_reason(value) is None


# ---- suspect-alias predicates (P8) -----------------------------------------------------

_DIGITS = re.compile(r"[0-9]+")


def equals_radio_id(value: str | None, radio_id: int | None) -> bool:
    """Whether the alias is just the radio's own id (``9831120``, ``983-1120``, ``09831120``).

    A recorder or a list that had no name for a radio often writes its number instead; it
    names nothing the radio id does not already say.
    """
    if radio_id is None or not is_numeric_only(value):
        return False
    digits = "".join(_DIGITS.findall(clean(value) or "")).lstrip("0")
    return digits == str(radio_id)


def parse_keywords(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """A keyword setting (``"TEST, DEMO"`` or a list) as a clean, case-folded list."""
    if value is None:
        return []
    parts = value.split(",") if isinstance(value, str) else list(value)
    seen: list[str] = []
    for part in parts:
        word = normalise(str(part))
        if word and word not in seen:
            seen.append(word)
    return seen


def find_test_keyword(value: str | None, keywords: list[str]) -> str | None:
    """The first keyword (already :func:`parse_keywords`-ed) the alias contains, or ``None``.

    A substring test, case-insensitive: ``TEST``, ``TEST 2`` and ``RTEST`` all match
    ``test``.  Keywords are short words an operator chose; a bench or demo radio's alias
    rarely spells them as part of a real name.
    """
    text_ = normalise(value)
    if not text_:
        return None
    for word in keywords:
        if word in text_:
            return word
    return None


def county_prefix_mismatch(value: str | None, radio_id: int | None, digits: int = 2) -> str | None:
    """The alias's county prefix when it disagrees with the radio id's, else ``None``.

    Under the county-prefix convention (P4, setting ``radio_id_county_prefix_enabled``) a
    seven-digit radio id starts with its home county's number, and an alias that starts
    with a county number (``52-E1``, ``52 MEDIC``) names one too.  The two disagreeing is a
    radio programmed with another county's alias, or an alias attached to the wrong id.
    Only an alias that starts with *exactly* ``digits`` digits followed by something else
    counts as prefixed: ``911 DISP`` and a bare number are not county prefixes.
    """
    if radio_id is None or digits < 1:
        return None
    rid = str(radio_id)
    if len(rid) != HEAD7:
        return None
    text_ = clean(value)
    if text_ is None:
        return None
    lead = _DIGITS.match(text_)
    if lead is None or len(lead.group()) != digits or lead.end() == len(text_):
        return None
    prefix = lead.group()
    return prefix if prefix != rid[:digits] else None


__all__ = [
    "CORRUPT_CHARS",
    "HEAD7",
    "clean",
    "county_prefix_mismatch",
    "equals_radio_id",
    "has_corrupt_chars",
    "ineligible_reason",
    "is_eligible",
    "is_head7",
    "is_numeric_only",
    "is_truncated",
    "normalise",
    "find_test_keyword",
    "parse_keywords",
]
