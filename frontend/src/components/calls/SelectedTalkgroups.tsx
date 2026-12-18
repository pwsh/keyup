import { X } from "lucide-react";
import { useMemo } from "react";
import { useSettlingCallFacets } from "../../api/hooks";
import type { FacetBucket } from "../../api/types";
import { type CallFilters, useApiParams } from "../../state/filters";
import { Tip } from "../ui/Tooltip";

/** How many active talkgroups the picker asks for: enough to cover any one window. */
export const ACTIVE_TALKGROUP_LIMIT = 500;

const TALKGROUP_DIMENSION = ["talkgroup"] as const;

/** The view is bounded in time, so "the talkgroups heard in it" is a question with an answer. */
export function hasTimeWindow(filters: CallFilters): boolean {
  if (filters.preset === "all") return false;
  return filters.preset !== "custom" || Boolean(filters.date_from || filters.date_to);
}

/**
 * The talkgroups heard in the view's window, from `/calls/facets` — asked without the
 * `category` and `talkgroup` filters, so a channel outside the default listen still shows
 * and ticking one does not shrink the list. `null` while there is no answer to use: no
 * window, still loading, or a facet query that timed out (`incomplete`).
 *
 * The rail's picker and the chip bar ask the same question, so TanStack answers both
 * from one request.
 */
export function useTalkgroupActivity(filters: CallFilters, enabled = true): FacetBucket[] | null {
  const windowed = hasTimeWindow(filters);
  const activityFilters = useMemo(() => ({ ...filters, category: [], talkgroup: [] }), [filters]);
  const { params } = useApiParams(activityFilters);
  // Only the talkgroup dimension: it is all the picker and the chips read, and with it
  // alone `incomplete` means the talkgroup counts themselves timed out.
  const { query: facets, settling } = useSettlingCallFacets(params, enabled && windowed, {
    limit: ACTIVE_TALKGROUP_LIMIT,
    dimensions: TALKGROUP_DIMENSION,
  });
  const buckets = facets.data?.talkgroup;
  const merged = useMemo(() => (buckets ? mergeByTgid(buckets) : null), [buckets]);
  // While the answer is still the previous window's, there is no answer: the caller falls
  // back to the directory and the chips go without counts, rather than showing stale ones.
  if (!enabled || !windowed || settling || !facets.data || facets.data.incomplete) return null;
  return merged;
}

/**
 * One bucket per tgid. The facets group by tgid *and* alias, so a tgid two systems share
 * comes back twice; `?talkgroup=` means the tgid alone, so its counts add up, under the
 * busier bucket's label.
 */
export function mergeByTgid(buckets: FacetBucket[]): FacetBucket[] {
  const byKey = new Map<string, FacetBucket>();
  for (const bucket of [...buckets].sort((a, b) => b.count - a.count)) {
    const seen = byKey.get(bucket.key);
    byKey.set(bucket.key, seen ? { ...seen, count: seen.count + bucket.count } : { ...bucket });
  }
  return [...byKey.values()];
}

/**
 * The talkgroups the view is narrowed to, each a chip with its call count and a ×.
 * Reviewing an incident is pruning: a channel that turned out not to matter goes in one tap.
 */
export function SelectedTalkgroups({
  tgids,
  counts,
  labels,
  onRemove,
}: {
  tgids: number[];
  /** Calls per talkgroup in the window; a talkgroup missing here shows no count. */
  counts: Map<number, number>;
  labels: Map<number, string>;
  onRemove: (tgid: number) => void;
}) {
  if (tgids.length === 0) return null;
  return (
    // A fieldset is a `group` by itself; the reset classes undo its default frame.
    <fieldset
      aria-label="Selected talkgroups"
      className="m-0 flex min-w-0 flex-wrap items-center gap-1.5 border-0 border-b border-line px-3 py-1.5"
    >
      {tgids.map((tgid) => {
        const label = labels.get(tgid) ?? `TG ${tgid}`;
        const count = counts.get(tgid);
        return (
          <span
            key={tgid}
            className="inline-flex items-center gap-1 rounded-full border border-accent bg-accent-soft py-0.5 pl-2.5 pr-0.5 text-xs font-medium text-accent-ink"
          >
            <span className="max-w-[14rem] truncate">{label}</span>
            {count !== undefined ? (
              <span className="tabular-nums text-[11px] opacity-80">{count}</span>
            ) : null}
            <Tip label={`Stop showing ${label}`}>
              <button
                type="button"
                aria-label={`Remove ${label}`}
                onClick={() => onRemove(tgid)}
                // 44 px below `md`, like the player's buttons; the chip keeps its own
                // height on a pointer-precise screen.
                className="-my-2 inline-flex size-11 shrink-0 items-center justify-center rounded-full hover:bg-surface md:-my-1 md:size-7"
              >
                <X size={13} aria-hidden="true" />
              </button>
            </Tip>
          </span>
        );
      })}
    </fieldset>
  );
}

/** The talkgroup of `call` that the filter names — a patch's member, or its own. */
export function filteredTalkgroupOf(
  call: { tgid: number | null; talkgroup_ids: number[] | null },
  filter: readonly number[] | undefined,
): number | null {
  if (!filter || filter.length === 0) return null;
  const own = call.tgid !== null && filter.includes(call.tgid) ? call.tgid : null;
  return own ?? (call.talkgroup_ids ?? []).find((tgid) => filter.includes(tgid)) ?? null;
}
