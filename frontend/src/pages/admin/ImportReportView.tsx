/**
 * Admin → Radios: one radio list import's dry-run report, section by section (P3).
 *
 * Read-only: every section of the server's report as a small table — rows read and
 * rejected, how the list matched this archive, what would happen to each alias, the
 * suspicious-looking parts of the list, the control-channel cross-check (P7), the agency
 * inference preview and county-prefix mismatches (P4) — plus the CSV downloads. A section
 * an older report lacks, or one the server says did not run, says so instead of a table.
 */
import { Download } from "lucide-react";
import type { ReactNode } from "react";
import { apiUrl } from "../../api/client";
import type { ImportBatchDetail, ImportReportBody } from "../../api/types";
import { Tip } from "../../components/ui/Tooltip";
import { HELP } from "../../help/help";
import { formatDateTime, formatNumber } from "../../lib/format";

/** The report's codes in words; anything unlisted is shown with its underscores as spaces. */
const LABELS: Record<string, string> = {
  read: "Rows read",
  planned: "Rows planned",
  rejected: "Rows rejected",
  matched: "Matched",
  not_heard: "Not heard by this archive (skipped)",
  ambiguous: "Ambiguous (several radios)",
  radios: "Radios named",
  applied: "Applied",
  truncation_extension: "Extended a truncated alias",
  kept_manual: "Kept the operator's alias",
  kept_longer: "Kept a longer alias",
  candidate_only: "Candidate only",
  no_change: "No change",
  kept: "Kept the current alias",
  radio_aliases: "Radio aliases",
  alias_candidates: "Alias candidates",
  external_sightings: "External sightings",
  radios_created: "Radios created",
  unmapped_system: "System not in the map",
  null_date: "No date",
  bad_id: "Bad radio id",
  corrupt_text: "Unreadable text",
  empty_alias: "Empty alias",
  "*": "(no system named)",
};

export const label = (code: string): string => LABELS[code] ?? code.replace(/_/g, " ");

type Counts = Record<string, number> | undefined;

function Section({ title, children, note }: { title: string; children: ReactNode; note?: ReactNode }) {
  return (
    <section className="min-w-0 space-y-1">
      <h4 className="text-xs font-semibold text-ink">{title}</h4>
      {note ? <p className="text-xs text-ink-2">{note}</p> : null}
      {children}
    </section>
  );
}

const cell = "px-2 py-1";

/** A two-column table of counts; "None" when there is nothing to count. */
function CountTable({ caption, counts }: { caption: string; counts: Counts }) {
  const entries = Object.entries(counts ?? {});
  if (entries.length === 0) return <p className="text-xs text-muted">None</p>;
  return (
    <table className="w-full text-xs">
      <caption className="sr-only">{caption}</caption>
      <tbody>
        {entries.map(([code, n]) => (
          <tr key={code} className="border-b border-line last:border-0">
            <th scope="row" className={`${cell} text-left font-normal text-ink-2`}>
              {label(code)}
            </th>
            <td className={`${cell} text-right tabular-nums`}>{formatNumber(n)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/** A table of rows with named columns; "None" when empty. */
function RowTable<T>({
  caption,
  columns,
  rows,
}: {
  caption: string;
  columns: { title: string; value: (row: T) => ReactNode; numeric?: boolean }[];
  rows: T[] | undefined;
}) {
  if (!rows || rows.length === 0) return <p className="text-xs text-muted">None</p>;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-xs">
        <caption className="sr-only">{caption}</caption>
        <thead>
          <tr className="border-b border-line text-left text-ink-2">
            {columns.map((column) => (
              <th
                key={column.title}
                scope="col"
                className={`${cell} font-medium ${column.numeric ? "text-right" : ""}`}
              >
                {column.title}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, index) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: report rows have no id of their own
            <tr key={index} className="border-b border-line last:border-0">
              {columns.map((column) => (
                <td
                  key={column.title}
                  className={`${cell} ${column.numeric ? "text-right tabular-nums" : ""}`}
                >
                  {column.value(row)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function sectionNote(section: { available?: boolean; note?: string | null } | undefined): string | null {
  if (!section) return "Not in this report.";
  return section.note ?? null;
}

/** Offer a string the report carries (the cross-check CSV) as a file. */
function downloadText(text: string, filename: string) {
  const url = URL.createObjectURL(new Blob([text], { type: "text/csv;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

export function ImportReportView({ batch }: { batch: ImportBatchDetail }) {
  const report: ImportReportBody = batch.report ?? {};
  const rows = report.rows ?? {};
  const control = report.control_channels;
  const inference = report.inference_preview;
  const county = report.county_prefix_mismatch;
  const commit = report.commit;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-ink-2">
        <span>
          Origin: <span className="text-ink">{batch.origin ?? report.origin ?? "—"}</span>
        </span>
        <span>
          File: <span className="text-ink">{batch.filename ?? "—"}</span> ({label(batch.source_format)})
        </span>
        <span>
          Map:{" "}
          <span className="font-mono text-ink">
            {Object.entries(batch.system_map)
              .map(([name, target]) => `${name} → ${target}`)
              .join(", ") || "—"}
          </span>
        </span>
        <Tip label={HELP["admin.radios.import.csv"]}>
          <a
            href={apiUrl(`/admin/radios/import/${batch.id}/report.csv`)}
            download
            className="inline-flex items-center gap-1.5 font-medium text-accent hover:underline"
          >
            <Download size={14} aria-hidden="true" />
            Per-row CSV
          </a>
        </Tip>
      </div>
      {commit ? (
        <p className="text-xs text-ink-2">
          Committed by {commit.by ?? "—"} at {formatDateTime(commit.at)}
          {typeof commit.radios_changed === "number"
            ? `: ${formatNumber(commit.radios_changed)} radio aliases changed`
            : ""}
          {commit.forced ? " (forced over a duplicate)" : ""}.
          {report.inference ? " Agency/kind suggestions were re-evaluated for the radios it named." : ""}
        </p>
      ) : null}

      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
        <Section title="Rows">
          <CountTable
            caption="Rows read, planned and rejected"
            counts={{ read: rows.read ?? 0, planned: rows.planned ?? 0, rejected: rows.rejected ?? 0 }}
          />
        </Section>
        <Section title="Rejected by reason">
          <CountTable caption="Rejected rows by reason" counts={rows.rejected_by_reason} />
        </Section>
        <Section title="Skipped by system">
          <CountTable caption="Rows skipped by the system map" counts={rows.skipped_by_system} />
        </Section>
        {Object.keys(rows.unmapped_by_system ?? {}).length > 0 ? (
          <Section title="Systems not in the map">
            <CountTable caption="Rows of systems the map leaves out" counts={rows.unmapped_by_system} />
          </Section>
        ) : null}
        <Section
          title="Match against this archive"
          note="Radios this archive never heard are skipped: an import never creates a radio."
        >
          <CountTable caption="How the list matched this archive" counts={report.match} />
        </Section>
        <Section title="Alias outcomes">
          <CountTable caption="Alias decisions by outcome" counts={report.alias?.by_outcome} />
        </Section>
        <Section title="Would change">
          <CountTable caption="Totals a commit would change" counts={report.would_change} />
        </Section>
        <Section
          title={`Shared aliases (more than ${report.shared_aliases?.min_ids ?? "N"} ids)`}
          note={
            report.shared_aliases?.count ? `${formatNumber(report.shared_aliases.count)} aliases` : undefined
          }
        >
          <RowTable
            caption="Aliases the list gives to many radios"
            rows={report.shared_aliases?.items}
            columns={[
              { title: "Alias", value: (row) => row.alias },
              { title: "Radio ids", value: (row) => formatNumber(row.radio_ids), numeric: true },
            ]}
          />
        </Section>
        <Section title="Numeric-only aliases">
          {report.numeric_only?.count ? (
            <p className="text-xs">
              {formatNumber(report.numeric_only.count)} radios:{" "}
              <span className="font-mono text-ink-2">{(report.numeric_only.radio_ids ?? []).join(", ")}</span>
            </p>
          ) : (
            <p className="text-xs text-muted">None</p>
          )}
        </Section>
        <Section title="Unknown sites">
          <RowTable
            caption="Sites the list names that this archive does not know"
            rows={report.unknown_sites}
            columns={[
              { title: "Site", value: (row) => row.site || "—" },
              { title: "Rows", value: (row) => formatNumber(row.rows), numeric: true },
            ]}
          />
        </Section>
        <Section title="Unknown talkgroups">
          <RowTable
            caption="Talkgroups the list names that this archive does not know"
            rows={report.unknown_talkgroups}
            columns={[
              { title: "TGID", value: (row) => row.tgid },
              { title: "Rows", value: (row) => formatNumber(row.rows), numeric: true },
            ]}
          />
        </Section>
      </div>

      <Section title="Control-channel cross-check" note={sectionNote(control)}>
        {control?.available ? (
          <>
            <CountTable caption="Control-channel findings by kind" counts={control.summary?.by_kind} />
            <RowTable
              caption="Control-channel findings"
              rows={control.findings}
              columns={[
                { title: "Finding", value: (row) => label(row.kind) },
                { title: "Site", value: (row) => row.site ?? "—" },
                {
                  title: "WACN / sys / NAC",
                  value: (row) => (
                    <span className="font-mono">
                      {[row.wacn_hex, row.system_id_hex, row.nac_hex].map((v) => v ?? "?").join(" / ")}
                    </span>
                  ),
                },
                { title: "List CC (MHz)", value: (row) => row.list?.control_mhz ?? "—", numeric: true },
                { title: "Rows", value: (row) => formatNumber(row.list?.rows ?? 0), numeric: true },
                {
                  title: "Majority",
                  value: (row) =>
                    typeof row.list?.majority_share === "number"
                      ? `${Math.round(row.list.majority_share * 100)}%`
                      : "—",
                  numeric: true,
                },
                { title: "Disagrees with", value: (row) => (row.disagrees_with ?? []).join(", ") || "—" },
              ]}
            />
            {control.csv ? (
              <Tip label={HELP["admin.radios.import.controlCsv"]}>
                <button
                  type="button"
                  className="inline-flex items-center gap-1.5 text-xs font-medium text-accent hover:underline"
                  onClick={() => downloadText(control.csv ?? "", `radio-import-${batch.id}-control.csv`)}
                >
                  <Download size={14} aria-hidden="true" />
                  Cross-check CSV
                </button>
              </Tip>
            ) : null}
          </>
        ) : null}
      </Section>

      <div className="grid gap-4 sm:grid-cols-2">
        <Section title="Inference preview" note={sectionNote(inference)}>
          {inference?.available ? (
            <>
              <CountTable caption="Radios that would carry a suggestion" counts={inference.would_suggest} />
              <RowTable
                caption="Suggestions by rule"
                rows={inference.items}
                columns={[
                  { title: "Field", value: (row) => label(row.field) },
                  { title: "Rule", value: (row) => row.rule },
                  { title: "Value", value: (row) => String(row.value ?? "—") },
                  { title: "Radios", value: (row) => formatNumber(row.radios), numeric: true },
                ]}
              />
            </>
          ) : null}
        </Section>
        <Section title="County-prefix mismatches" note={sectionNote(county)}>
          {county?.available ? (
            <RowTable
              caption="Aliases whose county prefix differs from the radio id's"
              rows={county.items}
              columns={[
                { title: "Line", value: (row) => row.line_no, numeric: true },
                { title: "Radio id", value: (row) => row.radio_id, numeric: true },
                { title: "Alias", value: (row) => row.alias },
                { title: "Alias / id prefix", value: (row) => `${row.alias_prefix} / ${row.id_prefix}` },
                { title: "Status", value: (row) => label(row.status) },
              ]}
            />
          ) : null}
        </Section>
      </div>
    </div>
  );
}
