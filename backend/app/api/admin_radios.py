"""Radio alias list imports (P3): upload a list, review the dry run, commit it, revert it.

Every route is **admin-only** (``AdminPrincipal``).  ``POST /api/admin/radios/import``
plans the upload against the archive and stores the plan as one
``radio_import_batches`` row with status ``dry_run`` — it never changes a radio, a
candidate or a sighting.  ``POST …/{id}/commit`` applies a reviewed dry run and
``POST …/{id}/revert`` takes a committed one back (:mod:`app.ingest.radio_alias_commit`);
both answer ``409`` when the batch's state, a duplicate commit or a drifted plan forbids it.
See ``docs/RADIO_IMPORT.md``.

The import never creates a radio this archive has not heard: such rows are reported as
``not_heard`` and skipped.  Nothing here is reachable by a guest.

This is a browser route as much as a script's: a signed-in admin's cookie request carries
the CSRF header like every other admin mutation (the application guard checks it); a
bearer token is exempt as everywhere else.  The path is deliberately **not** on
``NO_CSRF_PATHS``/``OPEN_MUTATION_PATHS``.

The response models live here rather than in :mod:`app.schemas`: one feature's shapes.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Query, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.uploads import MAX_IMPORT_BYTES, TOO_LARGE_DETAIL
from app.auth import AdminPrincipal
from app.config import get_settings
from app.db import get_session
from app.ingest import radio_alias_commit as committer
from app.ingest import radio_alias_import as importer
from app.models import RadioImportBatch

router = APIRouter(prefix="/admin/radios", tags=["admin"])
DbSession = Annotated[Session, Depends(get_session)]

#: what the batch detail leaves out of ``report`` (the per-row table is the CSV)
HEAVY_REPORT_KEYS = ("row_detail", "row_columns", "records")
#: what ``progress`` shows of a commit / revert under way (``report.progress`` has the rest)
PROGRESS_KEYS = ("state", "started_at", "by", "radios_done", "radios_total", "chunks", "chunk", "resumed")


class ImportBatchOut(BaseModel):
    """One radio list import, without its report."""

    id: int
    created_at: datetime
    created_by: str | None = None
    origin: str | None = Field(default=None, description="Where the list came from, as the uploader wrote it")
    source_format: str = Field(description="`sighting_csv`, `generic_csv` or `sdrtrunk_xml`")
    filename: str | None = None
    sha256: str
    system_map: dict[str, str]
    options: dict[str, Any] = Field(default_factory=dict)
    status: str = Field(description="`dry_run`, `committed` or `reverted`")
    rows: int
    committed_at: datetime | None = None
    reverted_at: datetime | None = None
    progress: dict[str, Any] | None = Field(
        default=None,
        description="Set while a commit or revert is under way or stopped part way: `state` "
        "(`committing` — `status` is still `dry_run` — or `reverting`), `radios_done`, "
        "`radios_total`, `chunks`. Commit (or revert) again to continue it.",
    )


class ImportBatchDetail(ImportBatchOut):
    """A batch with its dry-run report (the per-row table is at `…/report.csv`)."""

    report: dict[str, Any] | None = None


class ImportBatchPage(BaseModel):
    items: list[ImportBatchOut]
    total: int


def _out(batch: RadioImportBatch) -> dict[str, Any]:
    return {
        "id": batch.id,
        "created_at": batch.created_at,
        "created_by": batch.created_by,
        "origin": batch.origin,
        "source_format": batch.source_format,
        "filename": batch.filename,
        "sha256": batch.sha256,
        "system_map": batch.system_map or {},
        "options": batch.options or {},
        "status": batch.status,
        "rows": batch.rows,
        "committed_at": batch.committed_at,
        "reverted_at": batch.reverted_at,
        "progress": _progress(batch),
    }


def _progress(batch: RadioImportBatch) -> dict[str, Any] | None:
    progress = (batch.report or {}).get("progress")
    if not progress:
        return None
    return {k: progress.get(k) for k in PROGRESS_KEYS if k in progress}


def _detail(batch: RadioImportBatch) -> ImportBatchDetail:
    report = dict(batch.report or {})
    for key in HEAVY_REPORT_KEYS:
        report.pop(key, None)
    return ImportBatchDetail(**_out(batch), report=report)


def parse_system_map(raw: str) -> dict[str, str]:
    """A JSON object, or ``NAME=TARGET`` pairs separated by newlines or commas."""
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("system_map is required: map each list system to a keyup system or 'skip'")
    if raw.startswith("{"):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"system_map is not valid JSON: {exc.msg}") from exc
        if not isinstance(value, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in value.items()
        ):
            raise ValueError("system_map must map names to names")
        return {k.strip(): v.strip() for k, v in value.items()}
    pairs: dict[str, str] = {}
    for part in raw.replace("\n", ",").split(","):
        if not part.strip():
            continue
        name, sep, target = part.partition("=")
        if not sep or not name.strip() or not target.strip():
            raise ValueError(f"system_map entry {part.strip()!r} is not NAME=TARGET")
        pairs[name.strip()] = target.strip()
    return pairs


def _batch(db: Session, batch_id: int) -> RadioImportBatch:
    batch = db.get(RadioImportBatch, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="no such import batch")
    return batch


@router.post(
    "/import",
    response_model=ImportBatchDetail,
    status_code=201,
    summary="Dry-run a radio alias list (admin)",
    description=(
        "Uploads a radio alias list and plans it against the archive **without changing "
        "anything**: the plan is stored as an import batch with status `dry_run` and its report "
        "is returned. Commit is a separate step.\n\n"
        "Formats (`format=auto` detects them): the sighting CSV "
        "`Date,System,Site,Name,RadioID,Alias,Talkgroup,WACN,NETSYS,NAC,CNTRL,FREQ` (WACN, NETSYS "
        "and NAC hexadecimal), a generic CSV `radio_id,alias[,system,wacn,home_system,agency_code,"
        "unit_id,kind,last_heard,site,tgid]`, or an sdrtrunk `default.xml`.\n\n"
        "`system_map` is required: a JSON object or `NAME=TARGET` pairs mapping each system the "
        "list names to a keyup system name, or to `skip`; `*` maps rows that name no system. An "
        "unmapped name rejects its rows; a record never matches outside its mapped system. A radio "
        "this archive has never heard is reported as `not_heard` and is never created. `origin` is "
        "a free-text note of where the list came from. The per-row table is at "
        "`GET /api/admin/radios/import/{id}/report.csv`."
    ),
)
def dry_run_import(
    db: DbSession,
    principal: AdminPrincipal,
    file: UploadFile,
    system_map: Annotated[str, Form(description="JSON object or NAME=TARGET pairs")],
    origin: Annotated[str | None, Form(description="Where the list came from")] = None,
    format: Annotated[  # noqa: A002 - the public parameter name
        str, Form(description="auto, sighting_csv, generic_csv or sdrtrunk_xml")
    ] = "auto",
) -> ImportBatchDetail:
    raw = file.file.read(MAX_IMPORT_BYTES + 1)
    if len(raw) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail=TOO_LARGE_DETAIL)
    if not raw.strip():
        raise HTTPException(status_code=422, detail="the file is empty")
    try:
        mapping = parse_system_map(system_map)
        fmt, records = importer.read_records(
            raw, fmt=format, filename=file.filename, tz=ZoneInfo(get_settings().tz)
        )
        result = importer.plan(db, records, source_format=fmt, system_map=mapping)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    batch = importer.create_dry_run_batch(
        db,
        result,
        sha256=hashlib.sha256(raw).hexdigest(),
        filename=file.filename,
        origin=(origin or "").strip() or None,
        created_by=principal.label,
        options={"format": format, "shared_alias_min": result.shared_alias_min},
    )
    db.commit()
    return _detail(batch)


@router.get(
    "/import",
    response_model=ImportBatchPage,
    summary="List radio alias list imports (admin)",
)
def list_imports(
    db: DbSession,
    principal: AdminPrincipal,  # noqa: ARG001 - the dependency *is* the authorization
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ImportBatchPage:
    total = db.scalar(select(func.count()).select_from(RadioImportBatch)) or 0
    batches = db.scalars(
        select(RadioImportBatch)
        .order_by(RadioImportBatch.created_at.desc(), RadioImportBatch.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return ImportBatchPage(items=[ImportBatchOut(**_out(b)) for b in batches], total=int(total))


@router.get(
    "/import/{batch_id}",
    response_model=ImportBatchDetail,
    summary="One radio alias list import and its report (admin)",
)
def get_import(
    batch_id: int,
    db: DbSession,
    principal: AdminPrincipal,  # noqa: ARG001 - the dependency *is* the authorization
) -> ImportBatchDetail:
    return _detail(_batch(db, batch_id))


@router.get(
    "/import/{batch_id}/report.csv",
    response_class=PlainTextResponse,
    summary="An import's per-row report as CSV (admin)",
    description=(
        "One line per list row and radio it names: `" + ",".join(importer.ROW_COLUMNS) + "`."
    ),
)
def import_report_csv(
    batch_id: int,
    db: DbSession,
    principal: AdminPrincipal,  # noqa: ARG001 - the dependency *is* the authorization
) -> PlainTextResponse:
    batch = _batch(db, batch_id)
    return PlainTextResponse(
        importer.report_csv(batch.report or {}),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="radio-import-{batch.id}.csv"'},
    )


def _refusal(db: Session, exc: Exception) -> JSONResponse:
    """``404``/``409`` with the app's ``{"detail": message}`` body, plus what the caller
    needs to act on: ``duplicate_of`` (the committed batch) or ``drift`` (the differences)."""
    db.rollback()
    if isinstance(exc, LookupError):
        return JSONResponse({"detail": "no such import batch"}, status_code=404)
    body: dict[str, Any] = {"detail": str(exc)}
    if isinstance(exc, committer.DuplicateImport):
        body["duplicate_of"] = exc.duplicate_of
    if isinstance(exc, committer.PlanDrift):
        body["drift"] = exc.detail
    return JSONResponse(jsonable_encoder(body), status_code=409)


@router.post(
    "/import/{batch_id}/commit",
    response_model=ImportBatchDetail,
    summary="Commit a reviewed radio alias list dry run (admin)",
    description=(
        "Applies a `dry_run` batch. The stored list is planned again against the archive as it is "
        "now; if that plan differs materially from the reviewed report (any report line's status, "
        "radio or alias outcome) nothing is written and the answer is `409` with the differences "
        "under `drift` — run a new dry run. Aliases go through the alias rule as source "
        "`import` (never over an operator's alias; never guest-visible), every value is kept as a "
        "candidate, and each radio gets an external sighting (`radio_sightings`, source `import`); "
        "a radio's last-heard columns and call count are never touched and no radio is created.\n\n"
        "The radios are applied a chunk at a time, one transaction each, so the live feed never "
        "waits on more than one chunk; `progress` shows how far it got. A commit that stops part "
        "way (a restart, or a `409` drift because a radio changed under it) is continued by "
        "committing again — the rest is re-checked against the reviewed report first — or taken "
        "back with revert.\n\n"
        "`409` too when the batch is not a dry run, or when the same file with the same system map "
        "and options is already committed (`duplicate_of`) — pass `force=true` to commit "
        "it again anyway (`force` never overrides drift)."
    ),
    responses={404: {"description": "No such batch"}, 409: {"description": "State, duplicate or drift"}},
)
def commit_import(
    batch_id: int,
    db: DbSession,
    principal: AdminPrincipal,
    force: Annotated[bool, Query(description="commit although the same list is already committed")] = False,
) -> ImportBatchDetail | JSONResponse:
    try:
        committer.commit(db, batch_id, by=principal.label, force=force)
    except (LookupError, committer.ImportStateError, committer.DuplicateImport, committer.PlanDrift) as exc:
        return _refusal(db, exc)
    db.commit()
    return _detail(_batch(db, batch_id))


@router.post(
    "/import/{batch_id}/revert",
    response_model=ImportBatchDetail,
    summary="Revert a committed radio alias list import (admin)",
    description=(
        "Takes a `committed` batch back: each alias it set is restored to its earlier value only "
        "where the radio still holds the batch's value (a later manual edit, on-air promotion or "
        "another import is kept); its share of alias candidates and external sightings is "
        "removed, while rows another committed batch also reported keep that batch's evidence. "
        "The batch is marked `reverted`. A commit that stopped part way can be reverted too. "
        "Runs a chunk of radios per transaction like commit; one that stops part way is "
        "continued by reverting again. `409` when the batch is not committed."
    ),
    responses={404: {"description": "No such batch"}, 409: {"description": "Not committed"}},
)
def revert_import(
    batch_id: int, db: DbSession, principal: AdminPrincipal
) -> ImportBatchDetail | JSONResponse:
    try:
        committer.revert(db, batch_id, by=principal.label)
    except (LookupError, committer.ImportStateError) as exc:
        return _refusal(db, exc)
    db.commit()
    return _detail(_batch(db, batch_id))
