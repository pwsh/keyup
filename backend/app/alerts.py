"""Alert rules and their delivery channels (ARCHITECTURE §3.4, §7).

``evaluate(session, call_id, event=…)`` runs the rules for one call event:

* ``call.new`` runs the ``talkgroup``, ``radio`` and ``emergency`` rules — they only need
  the metadata, so the alert fires within a second of the recording landing;
* ``call.transcribed`` runs the ``keyword`` and ``regex`` rules, which need the text;
* ``call.paged`` runs the ``page`` rules — raised by the audio pass the moment a live
  call's tones match the tone plan (:mod:`app.services.pages`), so a page alert does not
  wait for the transcript.  A page heard on two channels is one *event*, and a rule fires
  once per event: the twin that arrives second is stepped over (docs/TONE_PAGES.md).

A rule that matches and is out of its cooldown is delivered to each of its ``channels``
and logged in ``notifications`` — one row per channel, carrying ``ok``/``error``, so a
webhook that has been 500ing for a week is visible in the admin UI instead of silent.

**Nothing here depends on somebody listening at the right moment.**  :func:`app.db.notify`
queues the event in ``alert_events`` with the work that raised it (:func:`queue_event`), and
the worker empties that queue through :func:`run_due` — woken by the bus, and every few
seconds without it.  What the rules decide is stored as ``notifications`` rows before anything
is sent, and a delivery that fails is tried again on :data:`RETRY_DELAYS`.  A rule alerts at
most once for a transmission: the stored row is the claim, and a send the process did not live
to see the end of is not repeated, because it may have arrived.

Alerts are about what is happening now: a backlog or bulk upload, another recorder's copy of a
call (``duplicate_of``) and anything older than :data:`ALERT_MAX_AGE` fire nothing.

Nothing in here raises into the worker: a broken rule, an unreachable webhook and an
invalid regex are all recorded and stepped over.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import smtplib
import threading
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any
from urllib.parse import urlsplit

import httpx
import regex
from sqlalchemy import and_, delete, or_, select, text, tuple_, update
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.models import (
    AlertEvent,
    AlertRule,
    Call,
    CallPage,
    Notification,
    Radio,
    Talkgroup,
    TonePlanEntry,
)
from app.runtime_settings import effective_settings

log = logging.getLogger("app.alerts")

__all__ = [
    "ALERT_MAX_AGE",
    "INTERRUPTED",
    "MAX_PATTERN_LENGTH",
    "REDACTED",
    "REGEX_TIMEOUT_S",
    "RETRY_DELAYS",
    "SELF_RAISED_EVENTS",
    "SKIPPED_SEVERITY",
    "CallSummary",
    "call_pages",
    "deliver",
    "emergency_scope",
    "evaluate",
    "page_hits",
    "queue_event",
    "redact_channel_config",
    "run_due",
    "scrub_secrets",
    "summarize",
    "unredact",
    "validate_channel_config",
    "validate_pattern",
    "validate_rule",
]

#: which rule kinds each live-bus event can fire
#:
#: ``site.message`` is not a call event: it is raised at observation ingest by
#: :mod:`app.rr.message_kinds` when a site transmits a ``mfid:opcode`` it never has before,
#: or when a beacon's undecoded bytes change.  It is listed here because this table is what
#: says which rule kinds exist and what fires them — but its findings are about a *site*,
#: so :func:`evaluate`, which loads a call, steps over it and the module delivers its own.
KINDS_BY_EVENT: dict[str, tuple[str, ...]] = {
    "call.new": ("talkgroup", "radio", "emergency"),
    "call.transcribed": ("keyword", "regex"),
    "call.paged": ("page",),
    "site.message": ("new_kind", "exemplar_changed"),
    # the worker's five-minute disk check (:mod:`app.disk_watch`): free space crossed the
    # warning or the critical threshold
    "system.disk_low": ("disk_low",),
    # the worker's once-a-minute health check (:mod:`app.health`): a condition raised or
    # cleared
    "system.health": ("health",),
}

#: Events whose alerts are raised by the code that found them rather than by
#: :func:`evaluate` — there is no call to summarize.  ``channel_audit`` has always worked
#: this way; ``site.message`` is the second, ``system.disk_low`` the third and
#: ``system.health`` the fourth.
SELF_RAISED_EVENTS = frozenset({"site.message", "system.disk_low", "system.health"})

CHANNELS = ("webhook", "discord", "ntfy", "email")

#: A call older than this alerts nobody: a backlog drained from a recorder's spool, a forced
#: re-transcribe of last week's call, a transcript that came out of a deep queue.  The same
#: half hour a page is announced within (:data:`app.services.pages.PAGE_EVENT_MAX_AGE`).  For
#: ``call.paged`` it counts from the announcement, which has judged the call's own age.
ALERT_MAX_AGE = timedelta(minutes=30)

#: When a failed delivery is tried again: five tries in about a quarter of an hour, which
#: rides out a restart of the receiver and stops well before the alert is history.
RETRY_DELAYS = tuple(timedelta(seconds=s) for s in (15, 60, 180, 600))

#: How often, and how far apart, an event whose evaluation raised is tried again.
EVENT_ATTEMPTS = 5
EVENT_RETRY = timedelta(seconds=30)

#: ``notifications.error`` while a delivery is on the wire, replaced by its outcome.  A row
#: still saying it belongs to a process that was killed mid-send.
INTERRUPTED = "the worker stopped during this delivery; it may have arrived, so it was not sent again"


def _header_safe(value: str) -> str:
    """An HTTP header value: as is when ASCII, else an RFC 2047 UTF-8 encoded-word."""
    if value.isascii():
        return value
    return "=?UTF-8?B?" + base64.b64encode(value.encode()).decode("ascii") + "?="


@dataclass
class CallSummary:
    """The payload every channel renders — one call, flattened and link-ready."""

    call_id: int
    started_at: datetime
    duration_s: float
    system: str | None
    talkgroup_id: int | None
    talkgroup_tgid: int | None
    talkgroup_alias: str | None
    talkgroup_ids: list[int]
    radio_id: int | None
    radio_label: str | None
    transcript: str | None
    quality: str | None
    url: str
    audio_url: str
    #: The on-air radio number (``radios.radio_id``); ``radio_id`` above is the row id.
    radio_number: int | None = None
    #: The P25 emergency flag the recorder reported, and the talkgroup's category
    #: (``law``, ``fire``, ``ems`` …) — what an ``emergency`` rule narrows on.
    emergency: bool = False
    talkgroup_category: str | None = None
    #: The call's pages (``call_pages`` with the entry's label and role), in order — what a
    #: ``page`` rule narrows on.  Empty for a call with no tones.
    pages: list[dict[str, Any]] = field(default_factory=list)
    #: Set on the copy a ``page`` rule delivers: the labels *that rule* matched, which the
    #: title leads with.
    page_labels: list[str] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "started_at": self.started_at.isoformat(),
            "duration_s": self.duration_s,
            "system": self.system,
            "talkgroup": {
                "id": self.talkgroup_id,
                "tgid": self.talkgroup_tgid,
                "alias": self.talkgroup_alias,
            },
            "talkgroup_ids": self.talkgroup_ids,
            "radio": {"id": self.radio_id, "number": self.radio_number, "label": self.radio_label},
            "emergency": self.emergency,
            "category": self.talkgroup_category,
            "transcript": self.transcript,
            "quality": self.quality,
            "url": self.url,
            "audio_url": self.audio_url,
            "pages": [
                {key: value for key, value in page.items() if key != "page_at"} for page in self.pages
            ],
        }

    @property
    def title(self) -> str:
        where = self.talkgroup_alias or (str(self.talkgroup_tgid) if self.talkgroup_tgid else "unknown")
        if self.page_labels:
            return f"Paged: {', '.join(self.page_labels)} — {where}"
        return f"Keyup: EMERGENCY on {where}" if self.emergency else f"Keyup: {where}"

    @property
    def message(self) -> str:
        when = self.started_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        body = self.transcript or "(no transcript)"
        if self.page_labels:
            tones = ", ".join(
                f"{page['label'] or '?'} {page['a_hz']:.0f}"
                + (f"/{page['b_hz']:.0f}" if page.get("b_hz") else "")
                + " Hz"
                for page in self.pages
            )
            body = f"Tones: {tones}" + (f"\n{self.transcript}" if self.transcript else "")
        unit = f" [{self.radio_label}]" if self.radio_label else ""
        return f"{when}{unit} ({self.duration_s:.1f}s)\n{body}"


def summarize(session: Session, call_id: int, settings: Settings | None = None) -> CallSummary | None:
    """Load one call into the shape the channels want, or ``None`` when it is gone."""
    settings = settings or get_settings()
    row = session.execute(
        select(Call, Talkgroup, Radio)
        .outerjoin(Talkgroup, Call.talkgroup_id == Talkgroup.id)
        .outerjoin(Radio, Call.radio_id == Radio.id)
        .where(Call.id == call_id)
    ).first()
    if row is None:
        return None
    call, talkgroup, radio = row
    base = settings.public_base_url.rstrip("/")
    pages = call_pages(session, call.id) if call.tone_detected else []
    return CallSummary(
        call_id=call.id,
        started_at=call.started_at,
        duration_s=float(call.duration_s),
        system=call.system.name if call.system is not None else None,
        talkgroup_id=call.talkgroup_id,
        talkgroup_tgid=talkgroup.tgid if talkgroup is not None else None,
        talkgroup_alias=(talkgroup.alias if talkgroup is not None else None)
        or call.talkgroup_alias_at_record,
        talkgroup_ids=list(call.talkgroup_ids or []),
        radio_id=call.radio_id,
        radio_label=(radio.unit_id or radio.alias or str(radio.radio_id)) if radio is not None else None,
        radio_number=radio.radio_id if radio is not None else None,
        emergency=bool(call.emergency),
        talkgroup_category=talkgroup.category if talkgroup is not None else None,
        transcript=call.transcript_text,
        quality=call.transcript_quality,
        url=f"{base}/calls/{call.id}",
        audio_url=f"{base}/api/calls/{call.id}/audio",
        pages=pages,
    )


def call_pages(session: Session, call_id: int) -> list[dict[str, Any]]:
    """The call's ``call_pages`` rows with the entry's label and role, in order."""
    rows = session.execute(
        select(CallPage, TonePlanEntry.label, TonePlanEntry.role)
        .outerjoin(TonePlanEntry, TonePlanEntry.id == CallPage.entry_id)
        .where(CallPage.call_id == call_id)
        .order_by(CallPage.seq)
    ).all()
    return [
        {
            "entry_id": page.entry_id,
            "label": label,
            "role": role,
            "kind": page.kind,
            "a_hz": page.a_hz,
            "b_hz": page.b_hz,
            "start_s": page.start_s,
            "event_id": page.event_id,
            "is_test": page.is_test,
            "page_at": page.page_at,
        }
        for page, label, role in rows
    ]


# --------------------------------------------------------------------------------------
# secrets, and what a rule is allowed to say
# --------------------------------------------------------------------------------------

#: Channel-config keys that are credentials in everything but name: a Discord webhook URL
#: *is* the credential, an ntfy URL names a topic anybody may then publish to, and custom
#: headers are where an ``Authorization`` ends up.  They never leave this process.
SECRET_CONFIG_KEYS = frozenset(
    {"url", "webhook_url", "headers", "token", "api_key", "key", "password", "auth", "target"}
)

#: What a redacted value reads as on the wire.  It is also accepted *back*: the Alerts
#: form round-trips the whole rule, and a field that came back unchanged must not
#: overwrite the stored secret with its own mask.
REDACTED = "__redacted__"

#: Schemes a rule may deliver to.  Private addresses stay allowed on purpose — webhooks on
#: this LAN are the normal case — which is why rule editing is an admin action (H2).
ALLOWED_SCHEMES = frozenset({"http", "https"})

#: Longest ``pattern`` a rule may carry.  A regex is run against every transcript, so the
#: cost of a bad one is paid forever; a short one is easier to reason about, too.
MAX_PATTERN_LENGTH = 500

#: Wall clock one regex match may take before the rule is skipped for this call (M2).
REGEX_TIMEOUT_S = 0.1

#: ``notifications.severity`` for a rule that was skipped rather than delivered.
SKIPPED_SEVERITY = "skipped"

_URL_RE = re.compile(r"\b(?:https?|ftp)://\S+", re.IGNORECASE)


def scrub_secrets(text: str | None) -> str | None:
    """Replace every URL in a message with ``<url>``.

    Delivery failures are stored on ``notifications.error`` and read back by anybody who
    can see the archive, and an httpx error quotes the URL it failed to reach — which for
    a Discord webhook is the credential itself.
    """
    if not text:
        return text
    return _URL_RE.sub("<url>", text)


def redact_channel_config(config: Any) -> dict[str, Any]:
    """A channel config safe to hand to a reader: the shape, never the secrets."""
    if not isinstance(config, dict):
        return {}
    out: dict[str, Any] = {}
    for channel, value in config.items():
        if isinstance(value, dict):
            out[channel] = {
                key: (REDACTED if key in SECRET_CONFIG_KEYS and item else item)
                for key, item in value.items()
            }
        elif channel in SECRET_CONFIG_KEYS and value:
            out[channel] = REDACTED
        else:
            out[channel] = value
    return out


def unredact(new: Any, previous: Any) -> Any:
    """Merge an inbound config over the stored one, keeping masked values as they were."""
    if not isinstance(new, dict):
        return previous if new == REDACTED else new
    old = previous if isinstance(previous, dict) else {}
    merged = dict(old)
    for key, value in new.items():
        if value == REDACTED:
            continue  # the caller sent our own mask back: keep what is stored
        merged[key] = unredact(value, old.get(key))
    return merged


def validate_pattern(kind: str, pattern: str | None) -> None:
    """Reject a pattern that is too long, or a regex that does not compile (M2).

    Compiling here rather than at match time means a rule that cannot work is refused at
    the moment somebody writes it, instead of failing silently on every transcript.
    """
    if pattern is None:
        return
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise ValueError(f"pattern is longer than {MAX_PATTERN_LENGTH} characters")
    if kind == "regex" and pattern.strip():
        try:
            regex.compile(pattern, regex.IGNORECASE)
        except regex.error as exc:
            raise ValueError(f"not a valid regular expression: {exc}") from exc


def _check_url(value: Any, where: str) -> None:
    if not isinstance(value, str) or not value.strip():
        return
    scheme = (urlsplit(value.strip()).scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise ValueError(
            f"{where}: {scheme or 'no'} scheme is not deliverable — use http:// or https://"
        )


def validate_channel_config(config: Any) -> None:
    """Every URL a rule may be asked to fetch must be plain http or https (H2)."""
    if not isinstance(config, dict):
        return
    for channel, value in config.items():
        if isinstance(value, dict):
            for key in ("url", "webhook_url"):
                _check_url(value.get(key), f"{channel}.{key}")
        elif channel == "target":
            _check_url(value, "target")


def validate_rule(kind: str, pattern: str | None, channel_config: Any) -> None:
    """Everything a rule must satisfy before it is stored.  Raises ``ValueError``."""
    validate_pattern(kind, pattern)
    validate_channel_config(channel_config)


# --------------------------------------------------------------------------------------
# matching
# --------------------------------------------------------------------------------------


def _ids(value: Any) -> set[int]:
    """Coerce a rule's id list — JSON array, comma string or single number — to ints."""
    out: set[int] = set()
    if value is None:
        return out
    items = value if isinstance(value, list | tuple | set) else str(value).replace(",", " ").split()
    for item in items:
        try:
            out.add(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _rule_ids(rule: AlertRule, *keys: str) -> set[int]:
    filters = rule.filters if isinstance(rule.filters, dict) else {}
    ids: set[int] = _ids(rule.pattern)
    for key in keys:
        ids |= _ids(filters.get(key))
    return ids


def _system_matches(rule: AlertRule, call: Call, summary: CallSummary) -> bool:
    """True unless the rule names systems and this call is on none of them.

    ``filters.system`` follows ``GET /calls?system=``: a system id or a system name (case
    folded), one value, a list or a comma string.  Absent means every system.
    """
    filters = rule.filters if isinstance(rule.filters, dict) else {}
    raw = filters.get("system")
    if raw is None or raw == "" or raw == []:
        return True
    values = raw if isinstance(raw, list | tuple | set) else str(raw).split(",")
    ids: set[int] = set()
    names: set[str] = set()
    for value in values:
        text_value = str(value).strip()
        if not text_value:
            continue
        if not isinstance(value, bool) and text_value.lstrip("-").isdigit():
            ids.add(int(text_value))
        else:
            names.add(text_value.upper())
    if not ids and not names:
        return True
    if call.system_id is not None and call.system_id in ids:
        return True
    return bool(summary.system and summary.system.upper() in names)


def emergency_scope(rule: AlertRule) -> dict[str, set[Any]]:
    """What an ``emergency`` rule is narrowed to — every set empty means every emergency.

    ``pattern`` is a comma/space list where a number is an on-air tgid, a word is a
    talkgroup category (``law``, ``fire``, ``ems`` …, case folded) and a leading ``-``
    excludes either — ``law, fire, -1507`` is "law and fire talkgroups, but never 1507"
    (the radio whose emergency button got stuck, 2026-08-31).  ``filters`` may say the same
    as ``talkgroup_ids`` / ``exclude_talkgroup_ids`` / ``categories`` /
    ``exclude_categories``, and ``system`` as for every other kind.
    """
    filters = rule.filters if isinstance(rule.filters, dict) else {}
    scope: dict[str, set[Any]] = {
        "tgids": _ids(filters.get("talkgroup_ids")),
        "exclude_tgids": _ids(filters.get("exclude_talkgroup_ids")),
        "categories": set(),
        "exclude_categories": set(),
    }
    for key in ("categories", "exclude_categories"):
        value = filters.get(key)
        items = value if isinstance(value, list | tuple | set) else str(value or "").replace(",", " ").split()
        scope[key] |= {str(item).strip().casefold() for item in items if str(item).strip()}
    for token in (rule.pattern or "").replace(",", " ").split():
        negate = token.startswith("-") and len(token) > 1
        word = token[1:] if negate else token
        if word.isdigit():
            scope["exclude_tgids" if negate else "tgids"].add(int(word))
        else:
            scope["exclude_categories" if negate else "categories"].add(word.casefold())
    return scope


def _emergency_matches(rule: AlertRule, call: Call, summary: CallSummary) -> bool:
    if not call.emergency or not _system_matches(rule, call, summary):
        return False
    scope = emergency_scope(rule)
    tgids = set(summary.talkgroup_ids)
    if summary.talkgroup_tgid is not None:
        tgids.add(summary.talkgroup_tgid)
    category = (summary.talkgroup_category or "").casefold()
    if tgids & scope["exclude_tgids"] or (category and category in scope["exclude_categories"]):
        return False
    if not scope["tgids"] and not scope["categories"]:
        return True
    return bool(tgids & scope["tgids"]) or bool(category and category in scope["categories"])


def _page_wanted(rule: AlertRule, page: dict[str, Any]) -> bool:
    """Is this one page (a ``call_pages`` row with its entry's role) in the rule's scope?"""
    filters = rule.filters if isinstance(rule.filters, dict) else {}
    entry_id = page.get("entry_id")
    if entry_id is None:
        return False
    wanted = _ids(filters.get("entry_ids"))
    if wanted:
        return entry_id in wanted
    return page.get("role") == "department" or bool(filters.get("include_general", False))


def page_hits(rule: AlertRule, call: Call, summary: CallSummary) -> list[dict[str, Any]]:
    """The pages a ``page`` rule fires on in this call — empty when it does not fire.

    ``filters``: ``entry_ids`` (empty = any *department* page), ``include_general`` (also
    fire on a ``general`` entry — an all-call or alert tone — default off), ``skip_tests``
    (default on: a page marked a test fires nothing), ``talkgroup_ids`` (on-air tgids) and
    ``system`` as for every other kind.  An entry named in ``entry_ids`` fires whatever its
    role.  A pair nobody has named (no entry) never fires.
    """
    filters = rule.filters if isinstance(rule.filters, dict) else {}
    if not summary.pages or not _system_matches(rule, call, summary):
        return []
    tgids = _ids(filters.get("talkgroup_ids"))
    if tgids:
        heard = set(summary.talkgroup_ids)
        if summary.talkgroup_tgid is not None:
            heard.add(summary.talkgroup_tgid)
        if not tgids & heard:
            return []
    hits = [page for page in summary.pages if _page_wanted(rule, page)]
    if hits and bool(filters.get("skip_tests", True)) and any(p.get("is_test") for p in summary.pages):
        return []
    return hits


def matches(rule: AlertRule, call: Call, summary: CallSummary) -> bool:
    """Does this rule fire on this call?  Pure, so the tests can be exhaustive."""
    if rule.kind == "page":
        return bool(page_hits(rule, call, summary))

    if rule.kind == "talkgroup":
        # Ids are on-air tgids — what the radio network calls them, and what
        # ``calls.talkgroup_ids`` holds — and nothing else.  They used to match the
        # ``talkgroups.id`` primary key as well, and the two number spaces overlap (dozens
        # of collisions on a real archive when the same bug was fixed in ``?talkgroup=``), so
        # a rule for one channel also fired on another.  Migration 0ebc81310604 rewrote the
        # stored pks.  A tgid two systems share is told apart by the rule's ``system``.
        wanted = _rule_ids(rule, "talkgroup_ids", "talkgroups", "tgids")
        if not wanted or not _system_matches(rule, call, summary):
            return False
        candidates = set(summary.talkgroup_ids)
        if summary.talkgroup_tgid is not None:
            candidates.add(summary.talkgroup_tgid)
        return bool(wanted & candidates)

    if rule.kind == "radio":
        # Ids are on-air radio numbers — what the radio sends and what a person types —
        # and nothing else.  ``calls.radio_id`` is a ``radios.id`` row id, a different
        # number space that overlaps it, so matching it as well made a rule for one radio
        # fire on whichever radio happened to be that row (the talkgroup fix above
        # applied to radios; migration 3216a949614d rewrote the stored row ids).  A number
        # two systems both use is told apart by the rule's ``system``.
        wanted = _rule_ids(rule, "radio_ids", "radios")
        if not wanted or summary.radio_number is None or not _system_matches(rule, call, summary):
            return False
        return summary.radio_number in wanted

    if rule.kind == "emergency":
        return _emergency_matches(rule, call, summary)

    text_ = summary.transcript or ""
    if not text_ or not rule.pattern:
        return False

    if rule.kind == "keyword":
        return rule.pattern.strip().casefold() in text_.casefold()

    if rule.kind == "regex":
        # `regex`, not `re`: it is the only engine in the stdlib's neighborhood that can
        # be interrupted.  A rule is written by an admin but runs against every transcript
        # for ever, and a catastrophically backtracking pattern would otherwise pin a
        # worker thread on one call.
        try:
            return regex.search(rule.pattern, text_, regex.IGNORECASE, timeout=REGEX_TIMEOUT_S) is not None
        except TimeoutError:
            log.warning("alert rule %s: regex timed out after %.2fs", rule.id, REGEX_TIMEOUT_S)
            raise
        except regex.error as exc:
            log.warning("alert rule %s has an invalid regex: %s", rule.id, exc)
            return False

    return False  # pragma: no cover - the enum has no other member


def _copies_of(call: Call) -> Any:
    """The ids of every copy of this transmission: the primary and its duplicates."""
    primary = call.duplicate_of or call.id
    return select(Call.id).where(or_(Call.id == primary, Call.duplicate_of == primary))


def _entries_already_alerted(
    session: Session, rule: AlertRule, call: Call, summary: CallSummary, channel: str | None = None
) -> set[int]:
    """The entries this rule was already **delivered** for on another call of this page event.

    Per entry rather than per event: when one copy of a page was heard with Riverbend and
    the other channel's copy caught Station 7 as well, Station 7 is news.  A delivery that
    failed does not count — the other copy is a second chance to get the page out — but one
    cut short does, because it may have arrived.  ``channel`` narrows it to that channel,
    which is the question when one channel of an alert is being retried.
    """
    events = {p["event_id"] for p in summary.pages if p.get("event_id") is not None}
    if not events:
        return set()
    twins = select(CallPage.call_id).where(
        or_(CallPage.event_id.in_(events), CallPage.call_id.in_(_copies_of(call))),
        CallPage.call_id != call.id,
    )
    delivered = select(Notification.call_id).where(
        Notification.rule_id == rule.id,
        Notification.call_id.in_(twins),
        or_(
            Notification.ok.is_(True),
            and_(Notification.next_at.is_(None), Notification.error == INTERRUPTED),
        ),
        Notification.severity != SKIPPED_SEVERITY,
    )
    if channel is not None:
        delivered = delivered.where(Notification.channel == channel)
    rows = session.execute(
        select(CallPage.entry_id, TonePlanEntry.role)
        .join(TonePlanEntry, TonePlanEntry.id == CallPage.entry_id)
        .where(CallPage.call_id.in_(delivered))
    ).all()
    return {
        int(entry_id)
        for entry_id, role in rows
        if _page_wanted(rule, {"entry_id": entry_id, "role": role})
    }


def _fresh_labels(
    session: Session, rule: AlertRule, call: Call, summary: CallSummary, channel: str | None = None
) -> list[str]:
    """What a ``page`` rule's alert names: the departments no other copy has alerted for."""
    already = _entries_already_alerted(session, rule, call, summary, channel)
    hits = [p for p in page_hits(rule, call, summary) if p["entry_id"] not in already]
    return list(dict.fromkeys(p["label"] for p in hits))


def _has_alerted(session: Session, rule: AlertRule, call: Call) -> bool:
    """Has this rule an alert, sent or still being tried, for this transmission already?

    For a ``page`` rule only this very call counts: what another copy's alert covered is
    settled entry by entry (:func:`_entries_already_alerted`).
    """
    calls = Notification.call_id == call.id
    if rule.kind != "page":
        calls = Notification.call_id.in_(_copies_of(call))
    found = select(Notification.id).where(
        Notification.rule_id == rule.id, calls, Notification.severity != SKIPPED_SEVERITY
    )
    return session.scalar(found.limit(1)) is not None


def _in_cooldown(rule: AlertRule, now: datetime) -> bool:
    if not rule.last_fired_at or rule.cooldown_seconds <= 0:
        return False
    return now - rule.last_fired_at < timedelta(seconds=rule.cooldown_seconds)


# --------------------------------------------------------------------------------------
# delivery
# --------------------------------------------------------------------------------------


def _config(rule: AlertRule, channel: str) -> dict[str, Any]:
    config = rule.channel_config if isinstance(rule.channel_config, dict) else {}
    value = config.get(channel)
    return value if isinstance(value, dict) else {}


def deliver(
    rule: AlertRule,
    channel: str,
    summary: CallSummary,
    settings: Settings,
    client: httpx.Client,
) -> None:
    """Send one alert on one channel.  Raises on failure; the caller logs it."""
    config = _config(rule, channel)

    if channel == "webhook":
        url = config.get("url") or config.get("webhook_url")
        if not url:
            raise ValueError("webhook channel has no url")
        payload = {"rule": {"id": rule.id, "name": rule.name, "kind": rule.kind}, **summary.as_dict()}
        headers = {"Content-Type": "application/json"}
        headers.update(config.get("headers") or {})
        client.post(str(url), content=json.dumps(payload), headers=headers).raise_for_status()
        return

    if channel == "discord":
        url = config.get("webhook_url") or config.get("url") or settings.discord_webhook_url
        if not url:
            raise ValueError("discord channel has no webhook_url")
        embed = {
            "title": summary.title,
            "description": summary.message[:4000],
            "url": summary.url,
            "timestamp": summary.started_at.isoformat(),
            "fields": [
                {"name": "Rule", "value": rule.name, "inline": True},
                {"name": "Audio", "value": summary.audio_url, "inline": False},
            ],
        }
        client.post(str(url), json={"embeds": [embed]}).raise_for_status()
        return

    if channel == "ntfy":
        base = (config.get("url") or settings.ntfy_url or "").rstrip("/")
        topic = config.get("topic") or ""
        if not base or not topic:
            raise ValueError("ntfy channel needs a server url and a topic")
        headers = {
            "Title": summary.title,
            "Click": summary.url,
            "Tags": config.get("tags") or "radio",
            "Priority": str(config.get("priority") or 3),
            "Actions": f"view, Play audio, {summary.audio_url}",
        }
        # HTTP headers are ASCII; an em dash in a page title ("Paged: X — TG") or an accent
        # in a talkgroup alias raised UnicodeEncodeError and the alert never left
        # (2026-11-23).  ntfy decodes RFC 2047 encoded-words in its headers.
        headers = {name: _header_safe(str(value)) for name, value in headers.items()}
        client.post(f"{base}/{topic}", content=summary.message.encode(), headers=headers).raise_for_status()
        return

    if channel == "email":
        if not settings.smtp_host:
            raise ValueError("email channel needs SMTP_HOST")
        recipients = config.get("to") or config.get("recipients")
        if isinstance(recipients, str):
            recipients = [r.strip() for r in recipients.split(",") if r.strip()]
        if not recipients:
            raise ValueError("email channel has no recipients")
        message = EmailMessage()
        message["Subject"] = f"[{rule.name}] {summary.title}"
        message["From"] = config.get("from") or settings.smtp_from
        message["To"] = ", ".join(recipients)
        message.set_content(f"{summary.message}\n\n{summary.url}\n{summary.audio_url}\n")
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=settings.alert_timeout_s) as smtp:
            if settings.smtp_user:
                smtp.starttls()
                smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(message)
        return

    raise ValueError(f"unknown alert channel {channel!r}")


# --------------------------------------------------------------------------------------
# the entry point
# --------------------------------------------------------------------------------------


def queue_event(session: Session, event: str, payload: dict[str, Any]) -> None:
    """Queue a bus event for the alert rules, in the transaction that raises it.

    Only when an enabled rule could fire on it: an archive with no rules pays one look at a
    table of a few rows.  A duplicate's and a backlog upload's ``call.new`` say so in the
    payload and are not queued; :func:`evaluate` checks the call itself again.
    """
    from app.ingest.flow import priority_class  # noqa: PLC0415 - imports the models

    kinds = KINDS_BY_EVENT.get(event)
    if not kinds or event in SELF_RAISED_EVENTS or payload.get("id") is None:
        return
    if payload.get("duplicate") or priority_class(payload.get("ingest_priority")) in ("backlog", "bulk"):
        return
    session.execute(
        text(
            "INSERT INTO alert_events (event, call_id) SELECT :event, :call_id WHERE EXISTS"
            " (SELECT 1 FROM alert_rules WHERE enabled AND kind::text = ANY(:kinds))"
        ),
        {"event": event, "call_id": int(payload["id"]), "kinds": list(kinds)},
    )


def run_due(
    session: Session,
    settings: Settings | None = None,
    *,
    stop: threading.Event | None = None,
    client: httpx.Client | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Evaluate every queued event and make every delivery that is due.

    New events first, then first tries before retries, and a page before anything else; a
    rule's channel that has failed in this pass goes behind all of it.  So a dead channel
    holds up a fresh page for the one attempt it may be in the middle of.  Each step is a
    transaction of its own, so a process that dies loses at most the one it was in.  Returns
    ``{"events": …, "sent": …, "failed": …}``.
    """
    counts = {"events": 0, "sent": 0, "failed": 0}
    failing: set[tuple[int, str]] = set()
    _drop_stale_events(session, now or datetime.now(UTC))
    owned = client is None
    http = client
    try:
        while stop is None or not stop.is_set():
            at = now or datetime.now(UTC)
            session.expire_all()  # another process may have moved anything since the last turn
            if _evaluate_next(session, settings, at):
                counts["events"] += 1
                continue
            due = _next_delivery(session, at, failing)
            if due is None:
                session.rollback()
                break
            runtime = effective_settings(session, base=settings)
            http = http or httpx.Client(timeout=runtime.alert_timeout_s)
            target, tries = (due.rule_id, due.channel), due.attempts
            if _send(session, due.id, runtime, http, at):
                counts["sent"] += 1
            else:
                counts["failed"] += 1
                if due.attempts > tries:  # a try that failed, not a delivery that was dropped
                    failing.add(target)
    finally:
        if owned and http is not None:
            http.close()
    return counts


def _drop_stale_events(session: Session, now: datetime) -> None:
    """Delete the events no rule may fire on any more, unread: a long outage leaves thousands."""
    gone = session.execute(delete(AlertEvent).where(AlertEvent.created_at < now - ALERT_MAX_AGE)).rowcount
    session.commit()
    if gone:
        log.warning("alerts: dropped %d event(s) too old to alert on", gone)


def _next_delivery(session: Session, now: datetime, failing: set[tuple[int, str]]) -> Notification | None:
    """The due delivery to make next, locked (the order: :func:`run_due`)."""
    page = select(AlertRule.id).where(AlertRule.id == Notification.rule_id, AlertRule.kind == "page").exists()
    order: list[Any] = [
        (Notification.attempts > 0).asc(),
        page.desc(),
        Notification.attempts,
        Notification.next_at,
        Notification.id,
    ]
    if failing:
        order.insert(0, tuple_(Notification.rule_id, Notification.channel).in_(sorted(failing)).asc())
    due = select(Notification).where(Notification.next_at <= now).order_by(*order).limit(1)
    return session.scalar(due.with_for_update(skip_locked=True))


def _evaluate_next(session: Session, settings: Settings | None, now: datetime) -> bool:
    """Run the rules for the next queued event: a page, else the oldest.  ``False`` for none."""
    event = session.scalar(
        select(AlertEvent)
        .where(AlertEvent.next_at <= now)
        .order_by((AlertEvent.event == "call.paged").desc(), AlertEvent.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if event is None:
        session.rollback()
        return False
    event_id, attempts = event.id, event.attempts + 1
    try:
        _evaluate(
            session, event.call_id, event.event, effective_settings(session, base=settings), now,
            raised_at=event.created_at,
        )  # fmt: skip
        # In the transaction that stores the deliveries: done once, or not done.
        session.execute(delete(AlertEvent).where(AlertEvent.id == event_id))
        session.commit()
    except Exception:  # noqa: BLE001 - alerts never break the loop
        session.rollback()
        log.exception("alerts: evaluation of %s for call %s failed", event.event, event.call_id)
        if attempts >= EVENT_ATTEMPTS:
            session.execute(delete(AlertEvent).where(AlertEvent.id == event_id))
        else:
            session.execute(
                update(AlertEvent)
                .where(AlertEvent.id == event_id)
                .values(attempts=attempts, next_at=now + EVENT_RETRY)
            )
        session.commit()
    return True


def evaluate(
    session: Session,
    call_id: int,
    *,
    event: str = "call.new",
    settings: Settings | None = None,
    client: httpx.Client | None = None,
    now: datetime | None = None,
) -> list[Notification]:
    """Run every rule this event can fire against one call and deliver what they say.

    Returns the log rows written.  A delivery that failed is left for :func:`run_due`.
    """
    # The channel fallbacks (the Discord webhook, the ntfy server, the SMTP relay) are
    # deployment settings a rule may leave unset, so they are read through the settings
    # table rather than from the environment the worker started with.
    settings = effective_settings(session, base=settings)
    now = now or datetime.now(UTC)
    owned = client is None
    http = client or httpx.Client(timeout=settings.alert_timeout_s)
    try:
        written = _evaluate(session, call_id, event, settings, now)
        session.commit()
        for notification in written:
            if notification.next_at is not None:
                _send(session, notification.id, settings, http, now)
    except Exception:
        session.rollback()
        log.exception("alerts: evaluation of call %s failed", call_id)
        return []
    finally:
        if owned:
            http.close()
    return written


def _evaluate(
    session: Session,
    call_id: int,
    event: str,
    settings: Settings,
    now: datetime,
    *,
    raised_at: datetime | None = None,
) -> list[Notification]:
    """Decide which rules fire and store one due ``notifications`` row per channel.

    Sends nothing and does not commit: the decision, the cooldown it starts and the rows that
    carry it out belong to one transaction, so a rule is never decided on twice.
    """
    from app.ingest.flow import priority_class  # noqa: PLC0415 - imports the models

    kinds = KINDS_BY_EVENT.get(event)
    if not kinds or event in SELF_RAISED_EVENTS:
        return []

    rules = (
        session.execute(
            select(AlertRule)
            .where(AlertRule.enabled.is_(True), AlertRule.kind.in_(kinds))
            .order_by(AlertRule.id)
        )
        .scalars()
        .all()
    )
    if not rules:
        return []

    call = session.get(Call, call_id)
    if call is None:
        log.debug("alerts: call %s is gone, nothing to evaluate", call_id)
        return []
    if priority_class(call.ingest_priority) in ("backlog", "bulk"):
        return []
    paged = event == "call.paged"
    # The primary raises its own ``call.new`` and ``call.transcribed``.  A page is different:
    # the primary's audio pass takes what this copy announced as said, so it is said here.
    if call.duplicate_of is not None and not paged:
        return []
    since = raised_at if paged else call.started_at
    if since is not None and now - since > ALERT_MAX_AGE:
        log.info("alerts: %s for call %s is too old to alert on", event, call_id)
        return []
    # Last, because it costs several queries: after a long outage the checks above throw most
    # of the queue away, with a fresh page waiting behind it.
    summary = summarize(session, call_id, settings)
    if summary is None:  # pragma: no cover - deleted since the line above
        return []

    written: list[Notification] = []
    for rule in rules:
        try:
            if not matches(rule, call, summary):
                continue
        except TimeoutError:
            # The rule's regex ran out of its budget on this transcript.  Skipping it
            # silently would make an alert that never fires indistinguishable from one
            # nobody triggered, so the skip is a row in the delivery log like any other.
            written.append(
                Notification(
                    rule_id=rule.id,
                    call_id=call.id,
                    channel=next(iter(rule.channels or ()), "none"),
                    severity=SKIPPED_SEVERITY,
                    subject=summary.title,
                    body=None,
                    ok=False,
                    error=f"rule skipped: its regex did not finish within {REGEX_TIMEOUT_S:.2f}s",
                )
            )
            continue
        except Exception:  # noqa: BLE001 - a broken rule must not stop the others
            log.exception("alerts: rule %s failed to match", rule.id)
            continue
        if _has_alerted(session, rule, call):
            log.debug("alerts: rule %s already alerted for call %s", rule.id, call.id)
            continue
        outgoing = summary
        if rule.kind == "page":
            # Only what this copy adds to the event: a twin's alert names the
            # departments its sibling had not.
            labels = _fresh_labels(session, rule, call, summary)
            if not labels:
                # The same page heard on the other channel already went out for this
                # rule; stepped over without a row, exactly as a rule in cooldown is.
                log.debug("alerts: rule %s already fired for call %s's page event", rule.id, call.id)
                continue
            outgoing = replace(summary, page_labels=labels)
        if _in_cooldown(rule, now):
            log.debug("alerts: rule %s is in cooldown", rule.id)
            continue

        rule.last_fired_at = now
        for channel in rule.channels or ():
            written.append(
                Notification(
                    rule_id=rule.id,
                    call_id=call.id,
                    channel=channel,
                    severity="info",
                    subject=outgoing.title,
                    body=outgoing.message[:4000],
                    ok=False,
                    error="not sent yet",
                    attempts=0,
                    next_at=now,
                )
            )
    session.add_all(written)
    session.flush()
    return written


def _outgoing(
    session: Session, rule: AlertRule | None, notification: Notification, settings: Settings, now: datetime
) -> CallSummary | str:
    """The message for a due delivery, or why it should no longer be sent."""
    if rule is None or not rule.enabled or notification.channel not in (rule.channels or ()):
        return "not sent: the rule was deleted, disabled or no longer uses this channel"
    if now - notification.created_at > ALERT_MAX_AGE:
        return f"gave up: not delivered within {int(ALERT_MAX_AGE.total_seconds() // 60)} minutes"
    call = session.get(Call, notification.call_id) if notification.call_id is not None else None
    summary = summarize(session, call.id, settings) if call is not None else None
    if call is None or summary is None:
        return "not sent: the call was deleted"
    if rule.kind == "page":
        # Asked again at every try: while this copy's delivery was failing, the twin's may
        # have gone through, or the transcript may have said it was a test.
        labels = _fresh_labels(session, rule, call, summary, notification.channel)
        if not labels:
            return "not sent: another copy of this page was delivered, or it was marked a test"
        summary = replace(summary, page_labels=labels)
    if call.duplicate_of is not None:
        # This copy is hidden now; the link goes to the one people can open.
        base = settings.public_base_url.rstrip("/")
        primary = call.duplicate_of
        summary = replace(
            summary,
            call_id=primary,
            url=f"{base}/calls/{primary}",
            audio_url=f"{base}/api/calls/{primary}/audio",
        )
    return summary


def _send(
    session: Session, notification_id: int, settings: Settings, http: httpx.Client, now: datetime
) -> bool:
    """Make one delivery attempt; commits.  ``True`` when it was accepted.

    The attempt is committed *before* the message leaves, with :data:`INTERRUPTED` as its
    outcome, so a process killed between the two cannot send it a second time.
    """
    notification = session.scalar(
        select(Notification)
        .where(Notification.id == notification_id, Notification.next_at.is_not(None))
        .with_for_update(skip_locked=True)
    )
    if notification is None:
        session.rollback()
        return False
    rule = session.get(AlertRule, notification.rule_id) if notification.rule_id is not None else None
    outgoing = _outgoing(session, rule, notification, settings, now)
    notification.next_at = None
    if isinstance(outgoing, str):
        if outgoing.startswith("not sent"):
            notification.severity = SKIPPED_SEVERITY
        notification.error = outgoing
        session.commit()
        return False
    notification.attempts += 1
    notification.subject = outgoing.title
    notification.body = outgoing.message[:4000]
    notification.error = INTERRUPTED
    session.commit()
    try:
        deliver(rule, notification.channel, outgoing, settings, http)
    except Exception as exc:  # noqa: BLE001 - delivery failures are data
        # The message quotes the URL it could not reach, and for a Discord or
        # ntfy endpoint that URL *is* the credential; the log is readable by
        # anybody who can read the archive.
        notification.error = scrub_secrets(f"{type(exc).__name__}: {exc}")[:2000]
        # A ValueError is a channel with no address; trying again will not give it one.
        if notification.attempts <= len(RETRY_DELAYS) and not isinstance(exc, ValueError):
            notification.next_at = now + RETRY_DELAYS[notification.attempts - 1]
        log.warning("alerts: rule %s channel %s failed: %s", rule.id, notification.channel, exc)
    else:
        notification.ok = True
        notification.error = None
    session.commit()
    return notification.ok
