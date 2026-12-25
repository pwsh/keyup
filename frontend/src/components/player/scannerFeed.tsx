/**
 * What feeds scanner mode (auto-play of new calls).
 *
 * On the Live page the page's own feed does it. Everywhere else `ScannerFeed`, mounted at
 * the app root beside the player, follows whatever that page was last showing, so opening a
 * call's page to read it does not silently stop the calls.
 */
import { useEffect, useMemo, useRef } from "react";
import { useCurrentUser } from "../../api/hooks";
import { useLiveFeed } from "../../api/live";
import type { CallFilterParams, LiveEvent } from "../../api/types";
import { isBackfilled } from "../../api/types";
import { usePlayerStore } from "../../state/player";

/**
 * Hand a feed's events to the player, oldest first.
 *
 * Only `call.new` is an arrival. A later event about a call (its transcript, its page)
 * refreshes the copy the player holds, and counts as an arrival only when the call is newer
 * than every one before it: a filter on the words said matches nothing until they are known.
 * A backlog upload is history, however new its row is.
 */
export function useScannerHandOff(events: LiveEvent[]): void {
  const head = useRef<LiveEvent | null>(null);
  const seen = useRef(new Set<number>());
  const newest = useRef("");
  useEffect(() => {
    if (events.length === 0) return;
    // Newest first and prepend-only, as in `useLiveCalls`: what is ahead of the last event
    // handled is new.
    const at = head.current === null ? -1 : events.indexOf(head.current);
    const unseen = at === -1 ? events : events.slice(0, at);
    head.current = events[0] ?? null;
    const player = usePlayerStore.getState();
    for (const event of [...unseen].reverse()) {
      if (event.type === "ingest.status") continue;
      if (event.type === "call.superseded") {
        player.superseded(event.id);
        continue;
      }
      const { call } = event;
      if (isBackfilled(call)) continue;
      if (event.type !== "call.new" && !seen.current.has(call.id) && call.started_at <= newest.current)
        continue;
      seen.current.add(call.id);
      if (call.started_at > newest.current) newest.current = call.started_at;
      player.liveArrived(call);
    }
  }, [events]);
}

/** The filters without a start: "from now on" is what a feed means, and a stored start ages. */
export function scannerParamsOf({ date_from: _from, ...params }: CallFilterParams): CallFilterParams {
  return params;
}

export function ScannerFeed() {
  const wanted = usePlayerStore((state) => state.live && state.autoPlayNew && !state.scannerAttended);
  // Mounted only while it is wanted, so an idle one is not a feed the header pill counts.
  return wanted ? <OpenScannerFeed /> : null;
}

function OpenScannerFeed() {
  const params = usePlayerStore((state) => state.scannerParams);
  const { defaultListenCategories } = useCurrentUser();
  const categoryKey = defaultListenCategories.join(",");
  // Auto-play switched on before the Live page was ever opened: what that page opens on.
  const fallback = useMemo(
    () => (categoryKey === "" ? {} : { category: categoryKey.split(",") }) as CallFilterParams,
    [categoryKey],
  );
  const feed = useLiveFeed(params ?? fallback, true);
  useScannerHandOff(feed.events);
  return null;
}
