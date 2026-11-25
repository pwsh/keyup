import { Link } from "react-router";
import { useRadioSightings } from "../../api/hooks";
import type { RadioSighting } from "../../api/types";
import { HELP } from "../../help/help";
import { cn } from "../../lib/cn";
import { formatNumber, formatRelative } from "../../lib/format";
import { Card, CardHeader } from "../ui/Card";
import { SkeletonText } from "../ui/Skeleton";
import { EmptyState, ErrorState } from "../ui/States";
import { Tip } from "../ui/Tooltip";

/** The short word each sighting source reads as. */
export const SIGHTING_SOURCE_LABEL: Record<RadioSighting["source"], string> = {
  call: "call",
  event: "control channel",
  import: "external list",
};

const SOURCE_HELP: Record<RadioSighting["source"], keyof typeof HELP> = {
  call: "radios.sightings.source.call",
  event: "radios.sightings.source.event",
  import: "radios.sightings.source.import",
};

function SightingSourceBadge({ source }: { source: RadioSighting["source"] }) {
  return (
    <Tip label={HELP[SOURCE_HELP[source]]}>
      <span
        tabIndex={0}
        className={cn(
          "shrink-0 rounded-full border px-1.5 py-px text-[10px] font-medium leading-4",
          source === "import" ? "border-dashed border-line text-muted" : "border-line bg-surface-2 text-ink",
        )}
      >
        {SIGHTING_SOURCE_LABEL[source]}
      </span>
    </Tip>
  );
}

/** Where an imported list said the radio was: its own name for the site, else keyup's. */
function siteName(row: RadioSighting): string {
  if (row.site_name) return row.system_name ? `${row.system_name} / ${row.site_name}` : row.site_name;
  return row.site_text ?? "Unknown site";
}

/**
 * Where the radio has been heard: one row per site and source, newest first — the site, the
 * talkgroup it was last on, how often and how recently. A row from an imported list is the
 * list's report, not something the archive heard, and says so. Signed-in readers only: the
 * API answers a guest 401, so the page does not render this card for one.
 */
export function WhereHeardCard({ radioId }: { radioId: number }) {
  const sightings = useRadioSightings(radioId);
  const rows = sightings.data ?? [];
  return (
    <Card>
      <CardHeader title="Where heard" hint={HELP["radios.detail.sightings"]} />
      {sightings.isLoading ? (
        <SkeletonText lines={4} className="p-4" />
      ) : sightings.error ? (
        <ErrorState error={sightings.error} onRetry={() => void sightings.refetch()} />
      ) : rows.length === 0 ? (
        <EmptyState
          title="Not placed at any site yet"
          hint="Sightings are folded from calls and control-channel events every 15 minutes."
        />
      ) : (
        <ul aria-label="Sites this radio was heard at" className="divide-y divide-line">
          {rows.map((row) => (
            <li
              key={row.id}
              className={cn(
                "flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-2 text-xs",
                !row.heard && "bg-surface-2/40",
              )}
            >
              <span className="min-w-0 flex-1">
                <span className="block truncate font-medium text-ink">
                  {row.site_id !== null && row.heard ? (
                    <Link to={`/sites?site=${row.site_id}`} className="hover:underline">
                      {siteName(row)}
                    </Link>
                  ) : (
                    siteName(row)
                  )}
                </span>
                {row.heard ? null : (
                  <span className="block text-[11px] text-muted">
                    Reported by an external list (not heard here)
                    {row.origin
                      ? ` — ${row.origin}`
                      : row.batch_id !== null
                        ? ` — import #${row.batch_id}`
                        : ""}
                  </span>
                )}
              </span>
              <SightingSourceBadge source={row.source} />
              <span className="w-32 shrink-0 truncate text-ink-2">
                {row.tgid === null ? (
                  "—"
                ) : row.talkgroup_id !== null ? (
                  <Link to={`/talkgroups/${row.talkgroup_id}`} className="hover:underline">
                    {row.talkgroup_alias ?? `TG ${row.tgid}`}
                  </Link>
                ) : (
                  `TG ${row.tgid}`
                )}
              </span>
              <Tip label="How many times, and when it was last heard (or reported) there">
                <span tabIndex={0} className="w-32 shrink-0 text-right tabular-nums text-muted">
                  {formatNumber(row.count)}× · {row.last_at ? formatRelative(row.last_at) : "undated"}
                </span>
              </Tip>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}
