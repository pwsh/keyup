/**
 * Admin → Radios: the suspect-alias report (P8).
 *
 * One line per rule — truncated, unreadable, digits only, the radio's own id, shared by a
 * crowd, a county prefix that disagrees, a test keyword, conflicting on-air names — with
 * how many radios it flags. Each count opens the Radios page filtered to those radios
 * (`/radios?flag=<rule>`), where they are edited the usual way; the CSV is the whole list
 * for a spreadsheet. The server computes it on demand and changes nothing.
 *
 * Self-contained (its own queries, no props it needs) so the Radios admin tab can host it
 * beside the import tools.
 */

import { Download } from "lucide-react";
import { useMemo, useState } from "react";
import { Link } from "react-router";
import { apiUrl } from "../../api/client";
import { useSuspectAliases, useSystems } from "../../api/hooks";
import type { SuspectRuleCount } from "../../api/types";
import { Card, CardHeader } from "../../components/ui/Card";
import { Select } from "../../components/ui/Select";
import { SkeletonText } from "../../components/ui/Skeleton";
import { EmptyState, ErrorState } from "../../components/ui/States";
import { Tip } from "../../components/ui/Tooltip";
import { HELP } from "../../help/help";
import { formatNumber } from "../../lib/format";

/** Where a rule's count links: the Radios page narrowed to that rule (and system). */
export function flagLink(rule: SuspectRuleCount["rule"], system: string): string {
  const params = new URLSearchParams({ flag: rule });
  if (system) params.set("system", system);
  return `/radios?${params.toString()}`;
}

export function SuspectAliasesPanel({ isAdmin = true }: { isAdmin?: boolean }) {
  const [system, setSystem] = useState("");
  const systems = useSystems(isAdmin);
  // Counts only: the rows are the Radios page's job.
  const report = useSuspectAliases({ system: system ? Number(system) : undefined, page_size: 1 }, isAdmin);
  const systemOptions = useMemo(
    () => [
      { value: "", label: "All systems" },
      ...(systems.data ?? []).map((item) => ({ value: String(item.id), label: item.name })),
    ],
    [systems.data],
  );
  const csvHref = apiUrl("/admin/radios/suspect-aliases.csv", system ? { system } : undefined);

  return (
    <Card>
      <CardHeader
        title="Suspect aliases"
        hint={HELP["admin.radios.suspect"]}
        actions={
          isAdmin ? (
            <div className="flex flex-wrap items-center gap-2">
              <Select
                value={system}
                onValueChange={setSystem}
                options={systemOptions}
                tip={HELP["admin.radios.suspect.system"]}
                ariaLabel="System"
                size="sm"
              />
              <Tip label={HELP["admin.radios.suspect.csv"]}>
                <a
                  href={csvHref}
                  download
                  className="inline-flex items-center gap-1.5 text-xs font-medium text-accent hover:underline"
                >
                  <Download size={14} aria-hidden="true" />
                  CSV
                </a>
              </Tip>
            </div>
          ) : null
        }
      />
      {!isAdmin ? (
        <EmptyState title="Admins only" hint={HELP["admin.radios.suspect.adminOnly"]} />
      ) : report.isLoading ? (
        <div className="p-4">
          <SkeletonText lines={6} />
        </div>
      ) : report.isError ? (
        <ErrorState error={report.error} onRetry={() => report.refetch()} />
      ) : (
        <table className="w-full text-sm">
          <caption className="sr-only">Radios flagged by each suspect-alias rule</caption>
          <thead>
            <tr className="border-b border-line text-left text-xs text-ink-2">
              <th scope="col" className="px-4 py-2 font-medium">
                Rule
              </th>
              <th scope="col" className="px-4 py-2 text-right font-medium">
                Radios
              </th>
            </tr>
          </thead>
          <tbody>
            {(report.data?.rules ?? []).map((line) => (
              <tr key={line.rule} className="border-b border-line last:border-0">
                <th scope="row" className="px-4 py-2 text-left font-normal">
                  <span className="text-ink">{line.label}</span>{" "}
                  <code className="text-xs text-muted">{line.rule}</code>
                  {!line.available && line.note ? (
                    <span className="block text-xs text-muted">{line.note}</span>
                  ) : null}
                </th>
                <td className="px-4 py-2 text-right tabular-nums">
                  {!line.available ? (
                    <span className="text-muted">off</span>
                  ) : line.count > 0 ? (
                    <Link
                      to={flagLink(line.rule, system)}
                      className="font-medium text-accent hover:underline"
                      aria-label={`${formatNumber(line.count)} radios: ${line.label}`}
                    >
                      {formatNumber(line.count)}
                    </Link>
                  ) : (
                    <span className="text-muted">0</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Card>
  );
}
