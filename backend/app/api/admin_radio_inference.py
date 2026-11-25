"""Radio inference (P4): the alias prefix rules, and accepting or rejecting suggestions.

Every route is **admin-only** (``AdminPrincipal``).  The rules and the suggestions are
described in :mod:`app.services.radio_inference` and docs/TALKGROUPS.md.  A rule change
re-evaluates every radio before it answers, so the counts it returns are live; accepting a
suggestion is the only thing that writes ``radios.agency_code`` / ``kind`` /
``home_system_id`` from a rule.

These are browser routes: a signed-in admin's cookie request carries the CSRF header like
every other admin mutation (the application guard checks it); a bearer token is exempt as
everywhere else.  None of the paths is on ``NO_CSRF_PATHS`` / ``OPEN_MUTATION_PATHS``.

The response models live here rather than in :mod:`app.schemas`: one feature's shapes.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import runtime_settings
from app.auth import AdminPrincipal
from app.config import get_settings
from app.db import get_session
from app.models import Agency, AliasPrefixRule, Radio, System
from app.schemas import BULK_MAX_IDS
from app.services import radio_inference as inference

router = APIRouter(prefix="/admin/radios", tags=["admin"])
DbSession = Annotated[Session, Depends(get_session)]

SuggestionField = Literal["agency", "kind", "home_system"]
PrefixRuleKind = Literal["console", "portable", "mobile"]
#: the longest prefix a rule may have (a unit-numbering prefix is a few characters)
MAX_PREFIX = 32


# ---------------------------------------------------------------------------------------
# prefix rules
# ---------------------------------------------------------------------------------------


class PrefixRuleIn(BaseModel):
    """A new alias prefix rule: at least one of `agency_code` and `kind`."""

    prefix: str = Field(
        min_length=1, max_length=MAX_PREFIX, description="Alias prefix, e.g. `52-` (case ignored)"
    )
    system_id: int | None = Field(default=None, description="Only this system's radios; null: every system")
    agency_code: str | None = Field(default=None, description="The agency to suggest (an agency code)")
    kind: PrefixRuleKind | None = Field(default=None, description="The kind to suggest")
    notes: str | None = None

    @field_validator("prefix")
    @classmethod
    def _prefix(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("prefix is blank")
        return value

    @model_validator(mode="after")
    def _suggests(self) -> PrefixRuleIn:
        if not self.agency_code and not self.kind:
            raise ValueError("a rule suggests an agency, a kind or both")
        return self


class PrefixRulePatch(BaseModel):
    """Fields to change on a rule; omitted fields are kept, `null` clears."""

    prefix: str | None = Field(default=None, min_length=1, max_length=MAX_PREFIX)
    system_id: int | None = None
    agency_code: str | None = None
    kind: PrefixRuleKind | None = None
    notes: str | None = None

    @field_validator("prefix")
    @classmethod
    def _prefix(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = " ".join(value.split())
        if not value:
            raise ValueError("prefix is blank")
        return value


class PrefixRuleOut(BaseModel):
    """One rule with its live counts."""

    id: int
    system_id: int | None = None
    system_name: str | None = None
    prefix: str
    agency_code: str | None = None
    kind: PrefixRuleKind | None = None
    notes: str | None = None
    created_by: str | None = None
    created_at: datetime
    matching: int = Field(
        description="Radios whose alias starts with the prefix (in scope), whatever they hold"
    )
    suggested: int = Field(description="Radios whose current suggestion cites this rule")


class CountyPrefixStatus(BaseModel):
    enabled: bool = Field(description="Setting `radio_id_county_prefix_enabled`")
    digits: int = Field(description="Setting `radio_id_county_prefix_digits`")
    suggested: int = Field(description="Radios carrying a home-system suggestion from the convention")


class PrefixRuleList(BaseModel):
    items: list[PrefixRuleOut]
    county_prefix: CountyPrefixStatus
    suggested: dict[str, int] = Field(description="Radios carrying a suggestion, per field")


def _settings(db: Session) -> Any:
    return runtime_settings.effective_settings(db, base=get_settings())


def _validate_refs(db: Session, *, system_id: int | None, agency_code: str | None) -> None:
    if system_id is not None and db.get(System, system_id) is None:
        raise HTTPException(status_code=422, detail=f"no system {system_id}")
    if agency_code is not None and db.get(Agency, agency_code) is None:
        raise HTTPException(status_code=422, detail=f"no agency {agency_code!r}")


def _duplicate(db: Session, *, system_id: int | None, prefix: str, exclude: int | None = None) -> int | None:
    stmt = select(AliasPrefixRule.id).where(
        func.coalesce(AliasPrefixRule.system_id, 0) == (system_id or 0),
        func.lower(AliasPrefixRule.prefix) == prefix.lower(),
    )
    if exclude is not None:
        stmt = stmt.where(AliasPrefixRule.id != exclude)
    return db.scalar(stmt)


def _refresh(db: Session) -> None:
    """Re-evaluate every radio so the rule list's counts are true when it is returned."""
    inference.run(db, _settings(db))


def _list(db: Session) -> PrefixRuleList:
    rows = list(db.scalars(select(AliasPrefixRule).order_by(AliasPrefixRule.id)))
    counts = inference.rule_counts(
        db, [inference.Rule(r.id, r.system_id, r.prefix, r.agency_code, r.kind) for r in rows]
    )
    names = dict(db.execute(select(System.id, System.name)).all())
    config = inference.Config.from_settings(_settings(db))
    suggested = {
        name: int(db.scalar(select(func.count()).where(getattr(Radio, column).isnot(None))) or 0)
        for name, column in inference.SUGGESTED_COLUMN.items()
    }
    return PrefixRuleList(
        items=[
            PrefixRuleOut(
                id=r.id,
                system_id=r.system_id,
                system_name=names.get(r.system_id) if r.system_id is not None else None,
                prefix=r.prefix,
                agency_code=r.agency_code,
                kind=r.kind,  # type: ignore[arg-type]
                notes=r.notes,
                created_by=r.created_by,
                created_at=r.created_at,
                **counts.get(r.id, {"matching": 0, "suggested": 0}),
            )
            for r in rows
        ],
        county_prefix=CountyPrefixStatus(
            enabled=config.county_enabled,
            digits=config.county_digits,
            suggested=counts[inference.COUNTY_RULE]["suggested"],
        ),
        suggested=suggested,
    )


def _one(db: Session, rule_id: int) -> PrefixRuleOut:
    for item in _list(db).items:
        if item.id == rule_id:
            return item
    raise HTTPException(status_code=404, detail=f"no prefix rule {rule_id}")


@router.get(
    "/prefix-rules",
    response_model=PrefixRuleList,
    summary="Alias prefix rules with live counts (admin)",
    description=(
        "Every rule, oldest first, with `matching` (radios whose alias starts with the prefix in "
        "the rule's scope) and `suggested` (radios whose current suggestion cites the rule); the "
        "county-prefix convention's state; and how many radios carry a suggestion per field."
    ),
)
def list_prefix_rules(db: DbSession, principal: AdminPrincipal) -> PrefixRuleList:  # noqa: ARG001
    return _list(db)


@router.post(
    "/prefix-rules",
    response_model=PrefixRuleOut,
    status_code=201,
    summary="Add an alias prefix rule (admin)",
    description=(
        "`prefix` is compared with the start of each alias (trimmed, spaces collapsed, case "
        "ignored). One rule per prefix and scope (`409` otherwise). Every radio's suggestions "
        "are re-evaluated before the rule is returned; nothing but suggestions changes."
    ),
)
def create_prefix_rule(body: PrefixRuleIn, db: DbSession, principal: AdminPrincipal) -> PrefixRuleOut:
    _validate_refs(db, system_id=body.system_id, agency_code=body.agency_code)
    if (other := _duplicate(db, system_id=body.system_id, prefix=body.prefix)) is not None:
        raise HTTPException(status_code=409, detail=f"prefix rule {other} already has this prefix and scope")
    rule = AliasPrefixRule(
        system_id=body.system_id,
        prefix=body.prefix,
        agency_code=body.agency_code,
        kind=body.kind,
        notes=(body.notes or "").strip() or None,
        created_by=principal.label,
    )
    db.add(rule)
    db.flush()
    _refresh(db)
    db.commit()
    return _one(db, rule.id)


@router.patch(
    "/prefix-rules/{rule_id}",
    response_model=PrefixRuleOut,
    summary="Change an alias prefix rule (admin)",
    description="Only the fields sent change; the result must still suggest an agency or a kind.",
)
def patch_prefix_rule(
    rule_id: int,
    body: PrefixRulePatch,
    db: DbSession,
    principal: AdminPrincipal,  # noqa: ARG001
) -> PrefixRuleOut:
    rule = db.get(AliasPrefixRule, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail=f"no prefix rule {rule_id}")
    changes = body.model_dump(exclude_unset=True)
    if "prefix" in changes and changes["prefix"] is None:
        raise HTTPException(status_code=422, detail="prefix cannot be cleared")
    merged = {
        "system_id": rule.system_id,
        "prefix": rule.prefix,
        "agency_code": rule.agency_code,
        "kind": rule.kind,
        "notes": rule.notes,
        **changes,
    }
    if not merged["agency_code"] and not merged["kind"]:
        raise HTTPException(status_code=422, detail="a rule suggests an agency, a kind or both")
    _validate_refs(db, system_id=merged["system_id"], agency_code=merged["agency_code"])
    other = _duplicate(db, system_id=merged["system_id"], prefix=merged["prefix"], exclude=rule.id)
    if other is not None:
        raise HTTPException(status_code=409, detail=f"prefix rule {other} already has this prefix and scope")
    for key, value in changes.items():
        setattr(rule, key, ((value or "").strip() or None) if key == "notes" else value)
    db.flush()
    _refresh(db)
    db.commit()
    return _one(db, rule.id)


@router.delete(
    "/prefix-rules/{rule_id}",
    status_code=204,
    summary="Delete an alias prefix rule (admin)",
    description=(
        "The suggestions it made are re-evaluated (another rule may now decide them, or none). "
        "Values already accepted stay: they are the radio's own now."
    ),
)
def delete_prefix_rule(rule_id: int, db: DbSession, principal: AdminPrincipal) -> Response:  # noqa: ARG001
    rule = db.get(AliasPrefixRule, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail=f"no prefix rule {rule_id}")
    db.delete(rule)
    db.flush()
    _refresh(db)
    db.commit()
    return Response(status_code=204)


# ---------------------------------------------------------------------------------------
# accept / reject
# ---------------------------------------------------------------------------------------


class SuggestionDecisionIn(BaseModel):
    """Which suggestions: `ids` (radios) or `rule_id` (every radio whose suggestion cites it)."""

    ids: list[int] | None = Field(
        default=None, min_length=1, max_length=BULK_MAX_IDS, description=f"Radio ids, 1–{BULK_MAX_IDS}"
    )
    rule_id: int | Literal["county_prefix"] | None = Field(
        default=None, description="A prefix rule id, or `county_prefix` for the county convention"
    )
    fields: list[SuggestionField] | None = Field(
        default=None, description="Which suggestions (`agency`, `kind`, `home_system`); omitted: all three"
    )

    @model_validator(mode="after")
    def _one_selector(self) -> SuggestionDecisionIn:
        if (self.ids is None) == (self.rule_id is None):
            raise ValueError("give either ids or rule_id")
        return self


class SuggestionSkip(BaseModel):
    id: int
    field: SuggestionField
    reason: str


class SuggestionDecisionOut(BaseModel):
    action: Literal["accept", "reject"]
    radios: int = Field(description="Radios changed")
    by_field: dict[str, int] = Field(description="Suggestions accepted (or rejected) per field")
    skipped: list[SuggestionSkip] = Field(description="Suggestions left in place, and why (first 50)")
    skipped_count: int


@router.post(
    "/suggestions/accept",
    response_model=SuggestionDecisionOut,
    summary="Accept radio suggestions (admin)",
    description=(
        "Writes each selected suggestion into the radio's own column (`agency_code`, `kind`, "
        "`home_system_id`) and clears it. A home system is not accepted where that radio id is "
        "already filed with that home system on another row (`skipped`: merge the two)."
    ),
)
def accept_suggestions(
    body: SuggestionDecisionIn, db: DbSession, principal: AdminPrincipal
) -> SuggestionDecisionOut:
    result = inference.accept(db, ids=body.ids, rule_id=body.rule_id, fields=body.fields, by=principal.label)
    db.commit()
    return SuggestionDecisionOut(**result.as_dict())


@router.post(
    "/suggestions/reject",
    response_model=SuggestionDecisionOut,
    summary="Reject radio suggestions (admin)",
    description=(
        "Clears each selected suggestion and remembers it (`suggestion_meta.rejected`): the same "
        "value is never suggested for that field of that radio again."
    ),
)
def reject_suggestions(
    body: SuggestionDecisionIn, db: DbSession, principal: AdminPrincipal
) -> SuggestionDecisionOut:
    result = inference.reject(db, ids=body.ids, rule_id=body.rule_id, fields=body.fields, by=principal.label)
    db.commit()
    return SuggestionDecisionOut(**result.as_dict())


__all__ = ["router"]
