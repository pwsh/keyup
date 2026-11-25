/**
 * The radio list import (P3) in the demo archive: dry run, commit, revert, the batch list.
 *
 * Enough of the server's behaviour to drive the Admin → Radios import panel: the upload
 * names its systems (a CSV's `System` column, read from the file), a dry run reports the
 * ones the map leaves out under `rows.unmapped_by_system`, and a commit answers the two
 * `409`s the panel has to handle — an identical list already committed (`duplicate_of`,
 * unless `force`) and a plan that moved since the dry run (`drift`; the mock drifts any
 * file whose name contains "drift"). Counts are synthetic. Nothing here touches a radio.
 */
import { ApiError, type QueryParams } from "../client";
import type { ImportBatchDetail, ImportBatchPage, ImportReportBody } from "../types";

let batches: ImportBatchDetail[] = [];
let nextBatchId = 1;

export function resetMockRadioImport(): void {
  batches = [];
  nextBatchId = 1;
}

/** The distinct values of a CSV's `System` column; `*` when the file names none. */
function listSystems(text: string): string[] {
  const [header = "", ...lines] = text.split(/\r?\n/).filter((line) => line.trim() !== "");
  const at = header
    .split(",")
    .map((name) => name.trim().toLowerCase())
    .indexOf("system");
  if (at < 0) return ["*"];
  const names = new Set(lines.map((line) => line.split(",")[at]?.trim() || "*"));
  return [...names].sort();
}

function report(systems: string[], map: Record<string, string>, origin: string | null): ImportReportBody {
  const unmapped: Record<string, number> = {};
  const skipped: Record<string, number> = {};
  let planned = 0;
  for (const name of systems) {
    const target = map[name];
    if (target === undefined) unmapped[name] = 3;
    else if (target.toLowerCase() === "skip") skipped[name] = 2;
    else planned += 6;
  }
  const rejected = Object.values(unmapped).reduce((sum, n) => sum + n, 0) + (planned ? 1 : 0);
  return {
    origin,
    system_map: map,
    rows: {
      read: planned + rejected + Object.values(skipped).reduce((sum, n) => sum + n, 0),
      planned,
      rejected,
      rejected_by_reason: {
        ...(planned ? { null_date: 1 } : {}),
        ...(Object.keys(unmapped).length ? { unmapped_system: rejected - (planned ? 1 : 0) } : {}),
      },
      skipped_by_system: skipped,
      unmapped_by_system: unmapped,
      warnings: {},
    },
    match: planned
      ? { matched: 4, not_heard: 1, ambiguous: 1, radios: 5 }
      : { matched: 0, not_heard: 0, ambiguous: 0, radios: 0 },
    alias: {
      by_outcome: planned
        ? { applied: 2, kept_manual: 1, candidate_only: 2, no_change: 0 }
        : { applied: 0, kept_manual: 0, candidate_only: 0, no_change: 0 },
      by_reason: {},
    },
    shared_aliases: planned
      ? { min_ids: 3, count: 1, items: [{ alias: "ENGINE", radio_ids: 4 }] }
      : { min_ids: 3, count: 0, items: [] },
    numeric_only: planned ? { count: 1, radio_ids: [9000001] } : { count: 0, radio_ids: [] },
    unknown_sites: planned ? [{ site: "Hilltop", rows: 2 }] : [],
    unknown_talkgroups: planned ? [{ tgid: 65001, rows: 1 }] : [],
    would_change: planned
      ? { radio_aliases: 2, alias_candidates: 5, external_sightings: 5, radios_created: 0 }
      : { radio_aliases: 0, alias_candidates: 0, external_sightings: 0, radios_created: 0 },
    control_channels: {
      available: true,
      note: "external corroboration only; nothing from the list's CNTRL/NAC/NETSYS is stored",
      summary: { sites_with_control: planned ? 1 : 0, by_kind: planned ? { agree: 1 } : {} },
      findings: planned
        ? [
            {
              kind: "agree",
              site: "Hilltop",
              wacn_hex: "BEE00",
              system_id_hex: "123",
              nac_hex: "456",
              list: { control_mhz: 851.0125, rows: 4, control_rows: 4, majority_share: 1 },
              disagrees_with: [],
            },
          ]
        : [],
      csv: "kind,site\nagree,Hilltop\n",
    },
    inference_preview: {
      available: true,
      note: "suggestions only: nothing is accepted until an admin does so on the Radios page",
      would_suggest: { agency: planned ? 1 : 0, kind: 0, home_system: 0 },
      new_suggestions: { agency: planned ? 1 : 0, kind: 0, home_system: 0 },
      items: planned ? [{ field: "agency", rule: "prefix ZZ-", value: "AGY_A", radios: 1 }] : [],
    },
    county_prefix_mismatch: { available: false, note: "needs the county-prefix convention" },
  };
}

const summary = ({ report: _report, ...batch }: ImportBatchDetail) => batch;

function find(path: string, id: number): ImportBatchDetail {
  const batch = batches.find((candidate) => candidate.id === id);
  if (!batch) throw new ApiError("404 Not Found", 404, path, "no such import batch");
  return batch;
}

function conflict(path: string, body: Record<string, unknown>): never {
  throw new ApiError("409 Conflict", 409, path, String(body.detail), body);
}

/**
 * The import routes, or `undefined` for any other path. `body` is the upload's `FormData`
 * for the dry run; `by` is the signed-in user's name.
 */
export async function mockRadioImport(
  method: string,
  path: string,
  params: QueryParams,
  body: unknown,
  by: string,
): Promise<ImportBatchDetail | ImportBatchPage | undefined> {
  if (path === "/admin/radios/import" && method === "GET") {
    return { items: batches.map(summary) as ImportBatchDetail[], total: batches.length };
  }
  if (path === "/admin/radios/import" && method === "POST") {
    const form = body as FormData;
    const file = form.get("file");
    if (!(file instanceof Blob)) throw new ApiError("422", 422, path, "the file is empty");
    const text = await file.text();
    if (!text.trim()) throw new ApiError("422", 422, path, "the file is empty");
    let map: Record<string, string>;
    try {
      map = JSON.parse(String(form.get("system_map") ?? "")) as Record<string, string>;
    } catch {
      throw new ApiError("422", 422, path, "system_map is not valid JSON");
    }
    if (Object.keys(map).length === 0) {
      throw new ApiError("422", 422, path, "system_map is required");
    }
    const origin = String(form.get("origin") ?? "").trim() || null;
    const format = String(form.get("format") ?? "auto");
    const body_ = report(listSystems(text), map, origin);
    const batch: ImportBatchDetail = {
      id: nextBatchId++,
      created_at: new Date().toISOString(),
      created_by: by,
      origin,
      source_format: format === "auto" ? "sighting_csv" : format,
      filename: file instanceof File ? file.name : null,
      sha256: `${text.length}:${text.slice(0, 16)}`,
      system_map: map,
      options: { format },
      status: "dry_run",
      rows: body_.rows?.read ?? 0,
      committed_at: null,
      reverted_at: null,
      progress: null,
      report: body_,
    };
    batches = [batch, ...batches];
    return batch;
  }
  const detail = /^\/admin\/radios\/import\/(\d+)$/.exec(path);
  if (detail && method === "GET") return find(path, Number(detail[1]));
  const action = /^\/admin\/radios\/import\/(\d+)\/(commit|revert)$/.exec(path);
  if (action && method === "POST") {
    const batch = find(path, Number(action[1]));
    if (action[2] === "revert") {
      if (batch.status !== "committed") conflict(path, { detail: `batch ${batch.id} is not committed` });
      Object.assign(batch, { status: "reverted", reverted_at: new Date().toISOString() });
      return batch;
    }
    if (batch.status !== "dry_run") conflict(path, { detail: `batch ${batch.id} is not a dry run` });
    if (batch.filename?.includes("drift")) {
      conflict(path, {
        detail: `batch ${batch.id}: the plan has changed since the dry run (1 report line(s) differ); run a new dry run and review it`,
        drift: {
          rows_changed: 1,
          reviewed: [{ line_no: 2, status: "matched", radio_pk: 1, outcome: "applied" }],
          now: [{ line_no: 2, status: "matched", radio_pk: 1, outcome: "kept" }],
        },
      });
    }
    const twin = batches.find(
      (other) =>
        other.status === "committed" &&
        other.sha256 === batch.sha256 &&
        JSON.stringify(other.system_map) === JSON.stringify(batch.system_map),
    );
    if (twin && !params.force) {
      conflict(path, {
        detail: `batch ${batch.id}: the same list is already committed as batch ${twin.id}`,
        duplicate_of: twin.id,
      });
    }
    const at = new Date().toISOString();
    Object.assign(batch, {
      status: "committed",
      committed_at: at,
      report: { ...batch.report, commit: { by, at, radios_changed: 2, forced: Boolean(params.force) } },
    });
    return batch;
  }
  return undefined;
}
