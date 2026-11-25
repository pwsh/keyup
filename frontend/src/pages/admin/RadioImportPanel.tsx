/**
 * Admin → Radios: import a radio alias list (P3).
 *
 * The flow mirrors the API: pick a file and say where it came from; a first, quick dry run
 * finds the systems the file names; map each to a keyup system or `skip` (never "create":
 * an import makes no system and no radio); run the real dry run and review its report;
 * commit it — or revert a committed one later. A commit can be refused twice over: the
 * same list is already committed (offered again with `force` behind a second
 * confirmation), or the archive moved since the dry run (the drift is shown and a fresh
 * dry run is required; `force` never overrides it).
 *
 * Imported aliases are the lowest-ranked source and are never shown to guests; the panel
 * says so where the commit is decided. Admin-only, like the rest of the tab.
 */
import { AlertTriangle, FileUp, RotateCcw, Upload } from "lucide-react";
import { useMemo, useState } from "react";
import { ApiError } from "../../api/client";
import {
  SETTLED_IMPORT,
  useCommitImport,
  useDryRunImport,
  useImportBatch,
  useImportBatches,
  useRevertImport,
  useSystems,
} from "../../api/hooks";
import {
  IMPORT_FORMATS,
  type ImportBatch,
  type ImportBatchDetail,
  type ImportFormat,
  type ImportRefusal,
} from "../../api/types";
import { Button } from "../../components/ui/Button";
import { Card, CardHeader } from "../../components/ui/Card";
import { Dialog } from "../../components/ui/Dialog";
import { inputClass } from "../../components/ui/Field";
import { Select } from "../../components/ui/Select";
import { SkeletonText } from "../../components/ui/Skeleton";
import { EmptyState, ErrorState } from "../../components/ui/States";
import { Tip } from "../../components/ui/Tooltip";
import { HELP, HelpText } from "../../help/help";
import { formatDateTime, formatNumber } from "../../lib/format";
import { mutationErrorToast, toast } from "../../state/toasts";
import { ImportReportView, label } from "./ImportReportView";

const FORMAT_LABELS: Record<ImportFormat, string> = {
  auto: "Auto-detect",
  sighting_csv: "Sighting CSV",
  generic_csv: "Generic CSV",
  sdrtrunk_xml: "sdrtrunk XML",
};

const STATUS_LABELS: Record<string, string> = {
  dry_run: "Dry run",
  committed: "Committed",
  reverted: "Reverted",
};

/** A batch status in words; one this UI does not know (a working state) as the server wrote it. */
export const statusLabel = (status: string): string => STATUS_LABELS[status] ?? status.replace(/_/g, " ");

/** The list systems a dry run found: the names the map left out plus the ones it skipped. */
export function listSystems(batch: ImportBatchDetail | undefined): string[] {
  const rows = batch?.report?.rows;
  const names = new Set([
    ...Object.keys(rows?.unmapped_by_system ?? {}),
    ...Object.keys(rows?.skipped_by_system ?? {}),
    ...Object.keys(batch?.system_map ?? {}).filter((name) => name !== "*"),
  ]);
  return [...names].sort((a, b) => (a === "*" ? 1 : b === "*" ? -1 : a.localeCompare(b)));
}

/** The `409` body a commit refusal carried, when it is one. */
function refusal(error: unknown): ImportRefusal | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  const body = error.body as ImportRefusal | undefined;
  return body && typeof body === "object" ? body : { detail: error.detail };
}

type Confirm = { kind: "commit" | "force" | "revert"; batch: ImportBatchDetail; duplicateOf?: number };

export function RadioImportPanel({ isAdmin = true }: { isAdmin?: boolean }) {
  const batches = useImportBatches(isAdmin);
  const systems = useSystems(isAdmin);
  const dryRun = useDryRunImport();
  const commit = useCommitImport();
  const revert = useRevertImport();

  const [file, setFile] = useState<File | null>(null);
  const [format, setFormat] = useState<ImportFormat>("auto");
  const [origin, setOrigin] = useState("");
  const [found, setFound] = useState<string[] | null>(null);
  const [systemMap, setSystemMap] = useState<Record<string, string>>({});
  const [shownId, setShownId] = useState<number | null>(null);
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  const [drift, setDrift] = useState<{ batchId: number; refusal: ImportRefusal } | null>(null);
  const shown = useImportBatch(shownId);

  const targetOptions = useMemo(
    () => [
      { value: "skip", label: "Skip (leave these rows out)" },
      ...(systems.data ?? []).map((system) => ({ value: system.name, label: system.name })),
    ],
    [systems.data],
  );
  const originText = origin.trim();
  const busy = dryRun.isPending || commit.isPending || revert.isPending;

  const pickFile = (next: File | null) => {
    setFile(next);
    setFound(null);
    setSystemMap({});
  };

  /** The quick dry run: everything unmapped (and rows naming no system skipped), to learn the names. */
  const readSystems = () => {
    if (!file) return;
    dryRun
      .mutateAsync({ file, format, systemMap: { "*": "skip" }, origin: originText })
      .then((batch) => {
        const names = listSystems(batch);
        setFound(names);
        setSystemMap(Object.fromEntries(names.map((name) => [name, "skip"])));
        setShownId(null);
      })
      .catch((error: unknown) => mutationErrorToast(error, "Could not read the list"));
  };

  const runDryRun = () => {
    if (!file || !found || !originText) return;
    dryRun
      .mutateAsync({ file, format, systemMap, origin: originText })
      .then((batch) => {
        setShownId(batch.id);
        setDrift(null);
      })
      .catch((error: unknown) => mutationErrorToast(error, "The dry run failed"));
  };

  const doCommit = (batch: ImportBatchDetail, force: boolean) => {
    setConfirm(null);
    commit
      .mutateAsync({ id: batch.id, force })
      .then((done) => toast(`Committed import ${done.id}`))
      .catch((error: unknown) => {
        const body = refusal(error);
        if (body?.duplicate_of !== undefined) {
          setConfirm({ kind: "force", batch, duplicateOf: body.duplicate_of });
        } else if (body?.drift) {
          setDrift({ batchId: batch.id, refusal: body });
        } else {
          mutationErrorToast(error, "Could not commit the import");
        }
      });
  };

  const doRevert = (batch: ImportBatchDetail) => {
    setConfirm(null);
    revert
      .mutateAsync({ id: batch.id })
      .then((done) => toast(`Reverted import ${done.id}`))
      .catch((error: unknown) => mutationErrorToast(error, "Could not revert the import"));
  };

  if (!isAdmin) {
    return (
      <Card>
        <CardHeader title="Import a radio list" hint={HELP["admin.radios.import"]} />
        <EmptyState title="Admins only" hint={HELP["admin.radios.import.adminOnly"]} />
      </Card>
    );
  }

  const current = shown.data;
  const settled = current ? SETTLED_IMPORT.has(current.status) : true;
  const drifted = current && drift?.batchId === current.id ? drift.refusal : null;
  const wouldChange = confirm?.batch.report?.would_change ?? {};

  return (
    <Card>
      <CardHeader title="Import a radio list" hint={HELP["admin.radios.import"]} />
      <div className="space-y-4 px-4 pb-4">
        <p className="rounded-md border border-line bg-surface-2 px-3 py-2 text-xs text-ink-2">
          <HelpText id="admin.radios.import.priority" />
        </p>

        <form
          className="space-y-3"
          onSubmit={(event) => {
            event.preventDefault();
            runDryRun();
          }}
        >
          <div className="flex flex-wrap items-end gap-2">
            <Tip label={HELP["admin.radios.import.file"]}>
              <input
                type="file"
                accept=".csv,.txt,.xml,text/csv,text/xml,application/xml"
                aria-label="Radio list file"
                className="text-xs"
                onChange={(event) => pickFile(event.target.files?.[0] ?? null)}
              />
            </Tip>
            <Select
              value={format}
              onValueChange={(value) => {
                setFormat(value as ImportFormat);
                setFound(null);
              }}
              options={IMPORT_FORMATS.map((value) => ({ value, label: FORMAT_LABELS[value] }))}
              tip={HELP["admin.radios.import.format"]}
              ariaLabel="List format"
              size="sm"
            />
            <Tip label={HELP["admin.radios.import.origin"]}>
              <input
                value={origin}
                onChange={(event) => setOrigin(event.target.value)}
                placeholder="external monitor, neighbouring county"
                aria-label="Origin"
                required
                maxLength={200}
                className={`${inputClass} h-8 w-64 text-xs`}
              />
            </Tip>
            <Button
              tip={HELP["admin.radios.import.readSystems"]}
              size="sm"
              disabled={!file || busy}
              onClick={readSystems}
            >
              <FileUp size={14} aria-hidden="true" /> Read systems
            </Button>
          </div>

          {found ? (
            <div className="space-y-2">
              {found.length === 0 ? (
                <p className="text-xs text-muted">The file names no system and has no rows to map.</p>
              ) : (
                <table className="text-sm">
                  <caption className="sr-only">
                    System map: each list system to a keyup system or skip
                  </caption>
                  <thead>
                    <tr className="border-b border-line text-left text-xs text-ink-2">
                      <th scope="col" className="py-1 pr-4 font-medium">
                        List system
                      </th>
                      <th scope="col" className="py-1 font-medium">
                        Keyup system
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {found.map((name) => (
                      <tr key={name} className="border-b border-line last:border-0">
                        <th scope="row" className="py-1 pr-4 text-left font-mono text-xs font-normal">
                          {label(name)}
                        </th>
                        <td className="py-1">
                          <Select
                            value={systemMap[name] ?? "skip"}
                            onValueChange={(value) => setSystemMap((map) => ({ ...map, [name]: value }))}
                            options={targetOptions}
                            tip={HELP["admin.radios.import.target"]}
                            ariaLabel={`Target for ${label(name)}`}
                            size="sm"
                          />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
              <Button
                type="submit"
                variant="primary"
                tip={HELP["admin.radios.import.dryRun"]}
                size="sm"
                disabled={!file || !originText || busy}
              >
                <Upload size={14} aria-hidden="true" /> Run dry run
              </Button>
              {!originText ? (
                <span className="ml-2 text-xs text-muted">Say where the list came from first.</span>
              ) : null}
            </div>
          ) : null}
        </form>

        {shownId !== null ? (
          <section aria-label={`Import ${shownId} report`} className="space-y-3 border-t border-line pt-3">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-sm font-semibold">
                Import {shownId}
                {current ? ` · ${statusLabel(current.status)}` : ""}
              </h3>
              {current?.status === "dry_run" ? (
                <Button
                  tip={HELP["admin.radios.import.commit"]}
                  size="sm"
                  variant="primary"
                  disabled={busy || drifted !== null}
                  onClick={() => setConfirm({ kind: "commit", batch: current })}
                >
                  Commit…
                </Button>
              ) : null}
              {current?.status === "committed" ? (
                <Button
                  tip={HELP["admin.radios.import.revert"]}
                  size="sm"
                  variant="danger"
                  disabled={busy}
                  onClick={() => setConfirm({ kind: "revert", batch: current })}
                >
                  <RotateCcw size={14} aria-hidden="true" /> Revert…
                </Button>
              ) : null}
              {!settled ? (
                <span className="text-xs text-ink-2">Working… this updates on its own.</span>
              ) : null}
            </div>
            {drifted ? (
              <div role="alert" className="space-y-1 rounded-md border border-line px-3 py-2 text-xs">
                <p className="flex items-center gap-1.5 font-medium text-warning-ink">
                  <AlertTriangle size={14} aria-hidden="true" />
                  The archive changed since this dry run; nothing was committed. Run a fresh dry run and
                  review it.
                </p>
                <p className="text-ink-2">{drifted.detail}</p>
                {drifted.drift?.note ? <p className="text-ink-2">{drifted.drift.note}</p> : null}
                <DriftLines title="Reviewed" lines={drifted.drift?.reviewed} />
                <DriftLines title="Now" lines={drifted.drift?.now} />
                <Button
                  tip={HELP["admin.radios.import.dryRun"]}
                  size="sm"
                  disabled={!file || !found || !originText || busy}
                  onClick={runDryRun}
                >
                  Run a fresh dry run
                </Button>
              </div>
            ) : null}
            {shown.isLoading ? (
              <SkeletonText lines={6} />
            ) : shown.isError ? (
              <ErrorState error={shown.error} onRetry={() => shown.refetch()} />
            ) : current ? (
              <ImportReportView batch={current} />
            ) : null}
          </section>
        ) : null}

        <BatchList
          batches={batches.data?.items}
          loading={batches.isLoading}
          error={batches.isError ? batches.error : null}
          onRetry={() => batches.refetch()}
          onView={(id) => setShownId(id)}
          shownId={shownId}
        />
      </div>

      <Dialog
        open={confirm !== null}
        onOpenChange={(open) => !open && setConfirm(null)}
        title={
          confirm?.kind === "revert"
            ? `Revert import ${confirm.batch.id}?`
            : confirm?.kind === "force"
              ? `Commit import ${confirm.batch.id} again?`
              : `Commit import ${confirm?.batch.id ?? ""}?`
        }
        description={
          confirm?.kind === "revert"
            ? "Each alias it set goes back to its earlier value where the radio still holds the imported one; its candidates and external sightings are removed."
            : confirm?.kind === "force"
              ? `The same file with the same system map is already committed as import ${confirm.duplicateOf}. Committing it again changes nothing new but records it a second time.`
              : "Imported aliases rank lowest and are never shown to guests. No radio or system is created."
        }
        footer={
          <>
            <Button tip="Close without changing anything" size="sm" onClick={() => setConfirm(null)}>
              Cancel
            </Button>
            {confirm?.kind === "revert" ? (
              <Button
                tip={HELP["admin.radios.import.revert"]}
                size="sm"
                variant="danger"
                onClick={() => doRevert(confirm.batch)}
              >
                Revert
              </Button>
            ) : confirm?.kind === "force" ? (
              <Button
                tip={HELP["admin.radios.import.force"]}
                size="sm"
                variant="danger"
                onClick={() => doCommit(confirm.batch, true)}
              >
                Commit anyway
              </Button>
            ) : confirm ? (
              <Button
                tip={HELP["admin.radios.import.commit"]}
                size="sm"
                variant="primary"
                onClick={() => doCommit(confirm.batch, false)}
              >
                Commit
              </Button>
            ) : null}
          </>
        }
      >
        {confirm ? (
          <div className="space-y-2 text-sm">
            <p>
              Origin: <strong>{confirm.batch.origin ?? "—"}</strong>
            </p>
            {confirm.kind === "commit" ? (
              <table className="w-full text-xs">
                <caption className="sr-only">What the commit would change</caption>
                <tbody>
                  {Object.entries(wouldChange).map(([code, n]) => (
                    <tr key={code} className="border-b border-line last:border-0">
                      <th scope="row" className="py-1 text-left font-normal text-ink-2">
                        {label(code)}
                      </th>
                      <td className="py-1 text-right tabular-nums">{formatNumber(n)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : null}
          </div>
        ) : null}
      </Dialog>
    </Card>
  );
}

function DriftLines({ title, lines }: { title: string; lines: Record<string, unknown>[] | undefined }) {
  if (!lines || lines.length === 0) return null;
  return (
    <div>
      <p className="font-medium text-ink-2">{title}</p>
      <ul className="font-mono text-ink-2">
        {lines.map((line, index) => (
          // biome-ignore lint/suspicious/noArrayIndexKey: drift examples have no id
          <li key={index}>
            {Object.entries(line)
              .map(([key, value]) => `${key}=${String(value)}`)
              .join(" ")}
          </li>
        ))}
      </ul>
    </div>
  );
}

function BatchList({
  batches,
  loading,
  error,
  onRetry,
  onView,
  shownId,
}: {
  batches: ImportBatch[] | undefined;
  loading: boolean;
  error: unknown;
  onRetry: () => void;
  onView: (id: number) => void;
  shownId: number | null;
}) {
  return (
    <section aria-label="Imports" className="space-y-2 border-t border-line pt-3">
      <Tip label={HELP["admin.radios.import.batches"]}>
        <h3 className="inline-block text-sm font-semibold" tabIndex={0}>
          Imports
        </h3>
      </Tip>
      {loading ? (
        <SkeletonText lines={3} />
      ) : error ? (
        <ErrorState error={error} onRetry={onRetry} />
      ) : !batches || batches.length === 0 ? (
        <p className="text-xs text-muted">No list has been uploaded yet.</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-xs">
            <caption className="sr-only">Radio list imports, newest first</caption>
            <thead>
              <tr className="border-b border-line text-left text-ink-2">
                {["#", "Status", "Origin", "File", "Rows", "Created", "Committed", "Reverted", "By", ""].map(
                  (title) => (
                    <th key={title} scope="col" className="px-2 py-1 font-medium">
                      {title || <span className="sr-only">Actions</span>}
                    </th>
                  ),
                )}
              </tr>
            </thead>
            <tbody>
              {batches.map((batch) => (
                <tr
                  key={batch.id}
                  className={`border-b border-line last:border-0 ${batch.id === shownId ? "bg-accent-soft" : ""}`}
                >
                  <th scope="row" className="px-2 py-1 text-left font-normal tabular-nums">
                    {batch.id}
                  </th>
                  <td className="px-2 py-1">{statusLabel(batch.status)}</td>
                  <td className="px-2 py-1">{batch.origin ?? "—"}</td>
                  <td className="px-2 py-1">
                    {batch.filename ?? "—"} <span className="text-muted">({label(batch.source_format)})</span>
                  </td>
                  <td className="px-2 py-1 text-right tabular-nums">{formatNumber(batch.rows)}</td>
                  <td className="px-2 py-1">{formatDateTime(batch.created_at)}</td>
                  <td className="px-2 py-1">
                    {batch.committed_at ? formatDateTime(batch.committed_at) : "—"}
                  </td>
                  <td className="px-2 py-1">{batch.reverted_at ? formatDateTime(batch.reverted_at) : "—"}</td>
                  <td className="px-2 py-1">{batch.created_by ?? "—"}</td>
                  <td className="px-2 py-1 text-right">
                    <Button
                      tip={HELP["admin.radios.import.view"]}
                      size="sm"
                      variant="ghost"
                      aria-label={`Show import ${batch.id}`}
                      onClick={() => onView(batch.id)}
                    >
                      Report
                    </Button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
