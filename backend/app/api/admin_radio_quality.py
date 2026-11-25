"""The suspect-alias report (P8): which radios' aliases deserve a look, and why.

Admin-only (``AdminPrincipal``) and read-only: the report is computed on demand by
:func:`app.services.suspect_aliases.evaluate` and nothing is written.  The rules are
described there and in docs/TALKGROUPS.md.  The Radios page's ``?flag=<rule>`` filter
(``GET /api/radios``, signed-in readers) is the same evaluation narrowed to one rule.

The response models live here rather than in :mod:`app.schemas`: one feature's shapes.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import runtime_settings
from app.auth import AdminPrincipal
from app.config import get_settings
from app.db import get_session
from app.services import suspect_aliases as suspects

router = APIRouter(prefix="/admin/radios", tags=["admin"])
DbSession = Annotated[Session, Depends(get_session)]

SuspectRule = suspects.SuspectRule


class SuspectRuleCount(BaseModel):
    """One rule's line in the report header."""

    rule: SuspectRule
    label: str
    available: bool = Field(description="False when the rule is switched off (its `note` says why)")
    count: int = Field(description="Radios this rule flags (in the `system` filter, if any)")
    note: str | None = None


class SuspectAliasRow(BaseModel):
    """One flagged radio and every rule it trips."""

    id: int
    system_id: int
    system_name: str | None = None
    radio_id: int
    wacn: int
    home_system_id: int
    alias: str | None = None
    alias_source: str | None = None
    alias_confidence: str | None = None
    call_count: int
    last_seen_at: datetime | None = None
    rules: list[SuspectRule]
    details: dict[str, str] = Field(description="Per rule, what tripped it")


class SuspectAliasReport(BaseModel):
    """Per-rule counts and one page of the flagged radios."""

    rules: list[SuspectRuleCount]
    items: list[SuspectAliasRow]
    total: int = Field(description="Flagged radios matching `rule` (all rules when omitted)")
    page: int
    page_size: int


RuleQuery = Annotated[
    list[SuspectRule] | None,
    Query(description="Only radios this rule flags; repeat for OR. Omitted: every rule."),
]
SystemQuery = Annotated[int | None, Query(description="Only this system's radios (system id)")]


def _evaluate(db: Session, system: int | None) -> suspects.SuspectResult:
    settings = runtime_settings.effective_settings(db, base=get_settings())
    return suspects.evaluate(db, settings, system_id=system)


@router.get(
    "/suspect-aliases",
    response_model=SuspectAliasReport,
    summary="Radios whose alias looks wrong (admin)",
    description=(
        "Computed on demand over every radio, read-only. Rules: `"
        + "`, `".join(suspects.RULES)
        + "` (docs/TALKGROUPS.md). `rules` counts each rule for the `system` filter; "
        "`items` are the radios flagged by `rule` (any rule when omitted), sorted by id. "
        "`county_prefix_mismatch` runs only with the county-prefix convention on."
    ),
)
def suspect_aliases(
    db: DbSession,
    principal: AdminPrincipal,  # noqa: ARG001 - the dependency *is* the authorization
    rule: RuleQuery = None,
    system: SystemQuery = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=500)] = 100,
) -> SuspectAliasReport:
    result = _evaluate(db, system)
    pks = result.matching(rule)
    start = (page - 1) * page_size
    rows = suspects.load_rows(db, result, pks[start : start + page_size])
    return SuspectAliasReport(
        rules=[SuspectRuleCount(**line) for line in suspects.summary(result)],
        items=[SuspectAliasRow(**row.as_dict()) for row in rows],
        total=len(pks),
        page=page,
        page_size=page_size,
    )


@router.get(
    "/suspect-aliases.csv",
    response_class=PlainTextResponse,
    summary="The suspect-alias report as CSV (admin)",
    description=(
        "Every flagged radio (no paging), one line each: `" + ",".join(suspects.CSV_COLUMNS) + "`. "
        "`rules` is `;`-separated. Same `rule` and `system` filters as the JSON report."
    ),
)
def suspect_aliases_csv(
    db: DbSession,
    principal: AdminPrincipal,  # noqa: ARG001 - the dependency *is* the authorization
    rule: RuleQuery = None,
    system: SystemQuery = None,
) -> PlainTextResponse:
    result = _evaluate(db, system)
    rows = suspects.load_rows(db, result, result.matching(rule))
    return PlainTextResponse(
        suspects.to_csv(rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="suspect-aliases.csv"'},
    )
