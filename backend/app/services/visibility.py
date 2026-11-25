"""What a guest — a reader who is not signed in — is shown of the radios.

The setting is ``guest_radio_visibility`` (environment seed ``GUEST_RADIO_VISIBILITY``,
runtime override in Admin → Settings, group "Access"):

``public``
    Guests see everything, exactly as signed-in readers do: the radio directory, the radio
    pages, the stored aliases and unit ids on every call.
``on_air_only`` (the default)
    A call keeps what *the air* said about it and who the roster says was talking: the
    talker alias decoded from that transmission (``calls.talker_alias``), the talking
    radio's on-air id (``radio_number`` / ``radio_raw``, and the far end's on a private
    call), and the roster's names for it — the unit callsign the label is built from
    (``radios.unit_id``, which the roster keeps in step with the current unit assignment)
    and the current unit and person (callsign, unit name, personnel name).  What an
    operator, an import or a recorder's configuration attached to the *radio* is withheld
    — ``radios.alias``, a trunk-recorder ``srcList`` tag, the raw recorder metadata that
    carries those, the radio's directory record — and so is everything that *enumerates*
    radios: the radio directory and its pages (``401``), the radio facet, the radio
    rankings, the ``?radio=`` filter, the search-box suggestions for radio aliases.  The
    roster itself is offered by name only: unit and person suggestions, the ``?unit=``
    filter and ``GET /roster`` (callsigns and names; ranks, badges, notes, agencies and
    assigned radios stay with the signed-in roster pages).
``hidden``
    As ``on_air_only``, and the guest's view of a call carries no radio identity at all:
    no talker alias, no radio id, no labels, no roster names; the roster's names are not
    offered either (no unit/person suggestions, ``?unit=`` and ``GET /roster`` are ``401``).

Signed-in readers — any authenticated principal, a token included — always see
everything; nothing here applies to them.  Syndication feeds are documents read without
signing in, so they are rendered with the guest's view whoever made the feed.

Under every policy, ``public`` included, a guest is never sent an alias's provenance
(``alias_source``, ``alias_confidence``, ``alias_updated_at``), a radio's alias
candidates, or the inference's suggestions (``*_suggested``, ``suggestion_meta``, P4):
:func:`guest_radio_out` clears them wherever a radio record is serialised.

**The one alias rule** is :func:`guest_alias`: every alias that reaches a guest goes
through it with the source the alias came from.  Before alias provenance exists (P1) the
only source known is the call's own ``talker`` alias; the radios table's stored alias and
a recorder's tag are passed with ``alias_source=None`` (or ``"recorder"``), which is never
guest-visible under ``on_air_only``.  The ``guest_alias_sources`` setting (P1; ``talker``
or ``talker,manual``) is read by :func:`guest_alias_sources`; ``import``, ``playlist`` and
``recorder`` can never be added.  A call row carries the radio's stored alias with its
``alias_source`` (``radio_alias`` / ``radio_alias_source`` in ``CALL_COLUMNS``), so a
guest's call label shows an on-air-promoted alias, and a hand-set one when the setting
admits ``manual`` (:func:`redact_call_mapping`).

**The one roster rule** is :func:`guest_roster_name` (and :func:`guest_roster` for the
endpoints that list or filter by the roster): a unit callsign, a unit's name or a
person's name is guest-visible unless the policy is ``hidden``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends, HTTPException
from sqlalchemy.orm import Session

from app.auth import OptionalPrincipal, Principal
from app.db import get_session
from app.runtime_settings import effective_settings

if TYPE_CHECKING:
    from app.schemas import CallDetail, CallSourceOut, RadioOut

PUBLIC = "public"
ON_AIR_ONLY = "on_air_only"
HIDDEN = "hidden"
GUEST_RADIO_POLICIES = (PUBLIC, ON_AIR_ONLY, HIDDEN)

#: The alias source of a call's own ``talker_alias`` — decoded from that transmission.
TALKER = "talker"

#: Which alias sources a guest may see under ``on_air_only``.  Only the air itself today.
DEFAULT_GUEST_ALIAS_SOURCES = frozenset({TALKER})

#: The radio fields only a signed-in reader is sent, under every guest policy (``public``
#: included): an alias's provenance says how the archive came by it, which is the operator's
#: business, not the air's — and where the radio was last heard (``last_site_id`` /
#: ``last_tgid``, P5) is presence data about its user; the inference's suggestions (P4) are
#: unreviewed guesses.  :func:`guest_radio_out` clears them.
STAFF_RADIO_FIELDS = (
    "alias_source",
    "alias_confidence",
    "alias_updated_at",
    "last_site_id",
    "last_tgid",
    "agency_suggested",
    "kind_suggested",
    "home_system_suggested",
    "suggestion_meta",
)

RADIO_DIRECTORY_DETAIL = "Sign in to see the radio directory"
RADIO_FILTER_DETAIL = "Sign in to filter calls by radio"
UNIT_FILTER_DETAIL = "Sign in to filter calls by unit"
ROSTER_DETAIL = "Sign in to see the roster"


def guest_policy(settings: Any) -> str:
    """The deployment's ``guest_radio_visibility``; anything unknown reads as the default."""
    value = str(getattr(settings, "guest_radio_visibility", ON_AIR_ONLY) or ON_AIR_ONLY)
    return value if value in GUEST_RADIO_POLICIES else ON_AIR_ONLY


def guest_alias_sources(settings: Any) -> frozenset[str]:
    """The alias sources ``on_air_only`` lets a guest see: setting ``guest_alias_sources``.

    ``talker`` always; ``manual`` when the operator added it.  Anything else a setting might
    name (``import``, ``playlist``, ``recorder``) is never guest-visible and is dropped here
    as well as by the setting's validator.
    """
    raw = getattr(settings, "guest_alias_sources", None) or ""
    parts = raw.split(",") if isinstance(raw, str) else list(raw)
    named = {str(part).strip().lower() for part in parts}
    # The only source the setting can add is an operator's own entry.
    return DEFAULT_GUEST_ALIAS_SOURCES | (named & {"manual"})


def guest_alias(alias: str | None, alias_source: str | None, settings: Any) -> str | None:
    """``alias`` when a guest may see an alias that came from ``alias_source``, else ``None``.

    The single decision point for alias visibility (see the module docstring).  Call it
    only for a guest: a signed-in reader is shown every alias without asking.
    ``alias_source=None`` is "not known to have come from the air" and is withheld under
    ``on_air_only``.
    """
    if not alias:
        return alias
    policy = guest_policy(settings)
    if policy == PUBLIC:
        return alias
    if policy == HIDDEN:
        return None
    return alias if alias_source in guest_alias_sources(settings) else None


def guest_roster(settings: Any) -> bool:
    """Whether a guest is shown the roster's names: unit callsigns, unit and personnel names.

    The roster rule's other half, for the endpoints that list or filter by it (the
    suggestions, ``?unit=``, ``GET /roster``).  Ranks, badges, notes, agencies and the
    radios a unit or person holds are never part of it under ``on_air_only``.
    """
    return guest_policy(settings) != HIDDEN


def guest_roster_name(name: str | None, settings: Any) -> str | None:
    """``name`` (a unit callsign, a unit's name, a person's name) as a guest may see it.

    The single decision point for roster names, the sibling of :func:`guest_alias`.  Call
    it only for a guest.  ``radios.unit_id`` counts as a roster name: the roster writes the
    assigned unit's callsign there (:mod:`app.services.roster`), and an operator who types
    one in directly is naming the apparatus the same way.
    """
    return name if guest_roster(settings) else None


def guest_radio_ids(settings: Any) -> bool:
    """Whether a guest's call view carries the talking radio's on-air id."""
    return guest_policy(settings) != HIDDEN


def guest_radio_directory(settings: Any) -> bool:
    """Whether a guest may browse radios: the directory, radio pages, facets, rankings."""
    return guest_policy(settings) == PUBLIC


def viewer_policy(principal: Principal | None, settings: Any) -> str:
    """``""`` for a reader who sees everything, else the guest policy in force.

    ``""`` for a signed-in principal and for a guest under ``public``, so both keep today's
    fast paths and cache entries.  This is the value :class:`app.api.filters.CallFilters`
    carries as ``guest_radio``.
    """
    if principal is not None:
        return ""
    policy = guest_policy(settings)
    return "" if policy == PUBLIC else policy


def session_viewer_policy(principal: Principal | None, session: Session) -> str:
    """:func:`viewer_policy` with the settings read through ``session``."""
    return "" if principal is not None else viewer_policy(None, effective_settings(session))


def guest_radio_label(
    settings: Any,
    *,
    unit_id: str | None = None,
    alias: str | None = None,
    alias_source: str | None = None,
    number: int | None = None,
    raw: str | None = None,
) -> str | None:
    """A radio's label as a guest may see it: unit id, then alias, then the on-air id.

    The same order as ``coalesce(radios.unit_id, radios.alias, radios.radio_id,
    calls.radio_raw)``: the unit id is a roster callsign and passes through
    :func:`guest_roster_name`, the alias through :func:`guest_alias`.
    """
    shown = guest_roster_name(unit_id, settings) or guest_alias(alias, alias_source, settings)
    if shown:
        return shown
    if not guest_radio_ids(settings):
        return None
    if number is not None:
        return str(number)
    return raw or None


def guest_radio_out[R: RadioOut](radio: R) -> R:
    """``radio`` (a ``RadioOut`` or ``RadioDetail``) as a guest is sent it.

    Applies under every policy, ``public`` included — :data:`STAFF_RADIO_FIELDS` and a
    detail's ``alias_candidates`` never reach a guest.  The other policies withhold the
    radio altogether before this is reached.
    """
    update: dict[str, Any] = dict.fromkeys(STAFF_RADIO_FIELDS)
    if "alias_candidates" in type(radio).model_fields:
        update["alias_candidates"] = []
    return radio.model_copy(update=update)


def guest_call_radios(detail: CallDetail) -> CallDetail:
    """The call detail's ``radio`` / ``target_radio`` through :func:`guest_radio_out`."""
    update = {
        key: guest_radio_out(value)
        for key in ("radio", "target_radio")
        if (value := getattr(detail, key)) is not None
    }
    return detail.model_copy(update=update) if update else detail


def redact_call_mapping(data: dict[str, Any], settings: Any) -> dict[str, Any]:
    """One denormalized call row (``CALL_COLUMNS`` labels), as a guest may see it.

    Edits ``data`` in place and returns it.  Keys the row does not carry are left absent,
    so a narrower selection (the transcripts embed) is redacted the same way.
    """
    if guest_policy(settings) == PUBLIC:
        return data
    ids = guest_radio_ids(settings)
    number = data.get("radio_number")
    target_number = data.get("target_radio_number")
    replacements: dict[str, Any] = {
        # ``radios.unit_id`` is the roster's callsign; ``radios.alias`` is stored, not heard,
        # and is shown only when its source is guest-visible (``guest_alias_sources``): the
        # label is the callsign, else that alias, else the on-air id.
        "radio_label": guest_radio_label(
            settings,
            unit_id=data.get("unit_id"),
            alias=data.get("radio_alias"),
            alias_source=data.get("radio_alias_source"),
            number=number,
            raw=data.get("radio_raw"),
        ),
        "target_radio_label": guest_radio_label(
            settings,
            unit_id=data.get("target_unit_id"),
            alias=data.get("target_radio_alias"),
            alias_source=data.get("target_radio_alias_source"),
            number=target_number,
        ),
        # Not output fields, but redacted like the rest, so nothing downstream of the
        # mapping can read a withheld alias or any provenance.
        "radio_alias": guest_alias(data.get("radio_alias"), data.get("radio_alias_source"), settings),
        "radio_alias_source": None,
        "target_radio_alias": guest_alias(
            data.get("target_radio_alias"), data.get("target_radio_alias_source"), settings
        ),
        "target_radio_alias_source": None,
        "unit_id": guest_roster_name(data.get("unit_id"), settings),
        "target_unit_id": guest_roster_name(data.get("target_unit_id"), settings),
        "talker_alias": guest_alias(data.get("talker_alias"), TALKER, settings),
    }
    if not ids:
        replacements |= {
            "radio_id": None,
            "radio_raw": None,
            "radio_number": None,
            "target_radio_id": None,
            "target_radio_number": None,
            "radio_resolved": False,
        }
    for key, value in replacements.items():
        if key in data:
            data[key] = value
    return data


def redact_sources(
    sources: list[CallSourceOut], settings: Any, *, unit_ids: Mapping[int, str | None] | None = None
) -> list[CallSourceOut]:
    """The radios that keyed up inside a call, as a guest may see them.

    ``unit_ids`` is ``{call_sources.id: radios.unit_id}`` — the roster callsign each
    source's label is built from, which :class:`CallSourceOut` does not carry itself.
    """
    if guest_policy(settings) == PUBLIC:
        return sources
    if not guest_radio_ids(settings):
        return []
    units = unit_ids or {}
    return [
        source.model_copy(
            update={
                "radio_label": guest_radio_label(
                    settings, unit_id=units.get(source.id), number=source.src
                ),
                # The recorder's own name for the unit (a trunk-recorder unitTags entry):
                # configured, not decoded.
                "tag": guest_alias(source.tag, "recorder", settings),
            }
        )
        for source in sources
    ]


def redact_call_detail(detail: CallDetail, settings: Any) -> CallDetail:
    """The parts of the call detail document a call row does not carry, as a guest may see them.

    The row's own fields are redacted where the row is read — :func:`redact_call_mapping`
    through ``row_to_call(..., guest=settings)`` — because only the row has the on-air
    numbers the guest's labels fall back to; so are the sources —
    :func:`redact_sources` through ``call_sources(..., guest=settings)`` — because only
    the query has each source's unit id.
    """
    if guest_policy(settings) == PUBLIC:
        return detail
    data = detail.model_dump()
    # The directory records themselves (alias, unit id, notes, first/last seen) are the
    # radio directory, one row at a time.
    data["radio"] = None
    data["target_radio"] = None
    # Who the roster says holds the radio: callsign and name only, by the roster rule.
    if not guest_roster(settings):
        data["radio_unit"] = None
        data["radio_person"] = None
    # The recorder's metadata, verbatim: a trunk-recorder sidecar's ``srcList`` tags and a
    # push's ``sources`` carry configured unit names, and an sdrtrunk frame map the radio id.
    data["raw"] = {**data["raw"], "id3": {}, "raw_meta": {}}
    return type(detail).model_validate(data)


def require_radio_directory(
    principal: OptionalPrincipal, session: Annotated[Session, Depends(get_session)]
) -> None:
    """FastAPI dependency for the radio directory's reads: ``401`` for a guest unless ``public``."""
    if principal is None and not guest_radio_directory(effective_settings(session)):
        raise HTTPException(status_code=401, detail=RADIO_DIRECTORY_DETAIL)


RADIO_DIRECTORY = [Depends(require_radio_directory)]


def require_roster(
    principal: OptionalPrincipal, session: Annotated[Session, Depends(get_session)]
) -> None:
    """FastAPI dependency for the roster's names-only reads: ``401`` for a guest under ``hidden``."""
    if principal is None and not guest_roster(effective_settings(session)):
        raise HTTPException(status_code=401, detail=ROSTER_DETAIL)


ROSTER_NAMES = [Depends(require_roster)]


__all__ = [
    "GUEST_RADIO_POLICIES",
    "HIDDEN",
    "ON_AIR_ONLY",
    "PUBLIC",
    "RADIO_DIRECTORY",
    "RADIO_DIRECTORY_DETAIL",
    "RADIO_FILTER_DETAIL",
    "ROSTER_DETAIL",
    "ROSTER_NAMES",
    "STAFF_RADIO_FIELDS",
    "TALKER",
    "UNIT_FILTER_DETAIL",
    "guest_alias",
    "guest_alias_sources",
    "guest_call_radios",
    "guest_policy",
    "guest_radio_directory",
    "guest_radio_ids",
    "guest_radio_label",
    "guest_radio_out",
    "guest_roster",
    "guest_roster_name",
    "redact_call_detail",
    "redact_call_mapping",
    "redact_sources",
    "require_radio_directory",
    "require_roster",
    "session_viewer_policy",
    "viewer_policy",
]
