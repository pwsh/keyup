import { ChevronDown, Pause, Play, Radio, Trash2 } from "lucide-react";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { Link } from "react-router";
import { useCallFacets, useCalls, useCurrentUser, useTalkgroups } from "../api/hooks";
import { useLiveFeed } from "../api/live";
import type { Call, Talkgroup } from "../api/types";
import { CallCards } from "../components/calls/CallsTable";
import {
  CategoryChips,
  talkgroupsAfterCategory,
  usePresentCategories,
} from "../components/calls/CategoryChips";
import { compareNewestFirst, isOlderCopy } from "../components/calls/liveCalls";
import { mergeByTgid } from "../components/calls/SelectedTalkgroups";
import { useFreshIds } from "../components/calls/useFreshIds";
import { PageHeader } from "../components/layout/PageHeader";
import { Button } from "../components/ui/Button";
import { Card, CardHeader } from "../components/ui/Card";
import { Chip } from "../components/ui/Chip";
import { EmptyState } from "../components/ui/States";
import { Switch } from "../components/ui/Switch";
import { Tip } from "../components/ui/Tooltip";
import { HELP, HelpText } from "../help/help";
import { cn } from "../lib/cn";
import { callTalkgroupLabel, formatClock, formatRelative, talkgroupLabel } from "../lib/format";
import { useMediaQuery } from "../lib/useMediaQuery";
import { DEFAULT_PRESET, useApiParams, useCallFilters } from "../state/filters";
import { usePlayerStore } from "../state/player";

const ACTIVE_WINDOW_MS = 10 * 60_000;

/** The window the busiest channels are ranked over: what is busy now, not all time. */
const BUSY_WINDOW_MS = 60 * 60_000;

/** How much of the archive to pull back on arrival and after a suspension, as one page. */
const BACKFILL_SIZE = 50;

/** The most calls read on arrival to seed "Who's active": its ten minutes, as one page. */
const ACTIVE_SEED_SIZE = 200;

/** Counts only, and only of the channels: what ranking them reads. */
const BUSY_FACET = { dimensions: ["talkgroup"], limit: 500 } as const;

/** How many channels the busiest row offers. */
const BUSIEST_SHOWN = 12;

/**
 * The busiest-channel chips: the twelve busiest in the last hour (`lastHour`, calls per
 * tgid), the all-time count breaking ties and ordering the quiet ones. Only channels the
 * category filter lets through: a chip for one it hides would narrow the list to nothing.
 * A tgid two systems share is one chip, the busier's: `?talkgroup=` means the number.
 */
export function rankBusiest<T extends { tgid: number; call_count: number; category: string | null }>(
  talkgroups: readonly T[],
  categories: readonly string[],
  lastHour: ReadonlyMap<number, number>,
): T[] {
  const seen = new Set<number>();
  return talkgroups
    .filter(
      (talkgroup) => categories.length === 0 || categories.includes((talkgroup.category ?? "").toLowerCase()),
    )
    .sort((a, b) => (lastHour.get(b.tgid) ?? 0) - (lastHour.get(a.tgid) ?? 0) || b.call_count - a.call_count)
    .filter((talkgroup) => !seen.has(talkgroup.tgid) && seen.add(talkgroup.tgid))
    .slice(0, BUSIEST_SHOWN);
}

/**
 * The channel chips, as tgids: the chosen ones, then the busiest. Ordered once per category
 * filter and then left alone, because a chip that moves is a chip the thumb misses: calls
 * arriving do not rank it again, and tapping one lights it where it is. Empty until the
 * counts are in (`lastHour` null), rather than drawn in one order and redrawn in another.
 */
function useChannelRow(
  talkgroups: readonly Talkgroup[] | undefined,
  categories: readonly string[],
  chosen: readonly number[],
  lastHour: ReadonlyMap<number, number> | null,
): number[] {
  const [row, setRow] = useState<{ key: string; tgids: number[] } | null>(null);
  const key = categories.join(",");
  const settled = row?.key === key;
  if (!settled && talkgroups !== undefined && lastHour !== null) {
    const ranked = rankBusiest(talkgroups, categories, lastHour).map((talkgroup) => talkgroup.tgid);
    setRow({ key, tgids: [...new Set([...chosen, ...ranked])] });
  }
  const held = settled ? row.tgids : [];
  // One chosen from elsewhere (a link) still has to show: it leads, as at the start.
  return [...chosen.filter((tgid) => !held.includes(tgid)), ...held];
}

/** Calls as they arrive, plus who has been heard in the last ten minutes. */
export function Live() {
  // A bare /live is the deployment's default listen (the emergency services); the chip
  // below widens it to `category=all`.
  const { radioDirectory, defaultListenCategories } = useCurrentUser();
  const { filters, patch, query, defaultCategories } = useCallFilters(
    DEFAULT_PRESET,
    defaultListenCategories,
  );
  const [paused, setPaused] = useState(false);
  const talkgroups = useTalkgroups();
  const live = usePlayerStore((state) => state.live);
  const autoPlayNew = usePlayerStore((state) => state.autoPlayNew);
  const setLive = usePlayerStore((state) => state.setLive);
  const setAutoPlayNew = usePlayerStore((state) => state.setAutoPlayNew);
  const liveArrived = usePlayerStore((state) => state.liveArrived);
  const supersededInPlayer = usePlayerStore((state) => state.superseded);
  const select = usePlayerStore((state) => state.select);
  const togglePlay = usePlayerStore((state) => state.toggle);
  const currentId = usePlayerStore((state) => state.current?.id ?? null);
  const playingId = usePlayerStore((state) => (state.playing ? (state.current?.id ?? null) : null));
  const categories = usePresentCategories();
  // Below `lg` the page scrolls as one, with "Who's active" folded under the feed; from
  // `lg` the feed and the side column scroll on their own, and the column starts open.
  const desk = useMediaQuery("(min-width: 1024px)");
  const [whoOpen, setWhoOpen] = useState<boolean | null>(null);
  const whoShown = whoOpen ?? desk;

  // Opening this page is asking for the feed; leaving it does not stop it, because
  // the player's own Live toggle is what owns that decision.
  // biome-ignore lint/correctness/useExhaustiveDependencies: deliberately once, on mount — re-running on `live` would fight the reader every time they switched the feed off while still on this page.
  useEffect(() => {
    if (!live) setLive(true);
  }, []);

  const { params, refresh: refreshWindow, day } = useApiParams(filters);
  // `query` (the filters, not the params) is what clears the buffer: a new talkgroup or
  // search starts an empty list, while a rolling window re-read on resume keeps it. The
  // categories ride along because a changed default listen leaves the URL clean, and the
  // day because Today is another question once midnight passes.
  const feed = useLiveFeed(params, live && !paused, `${query}#${filters.category.join(",")}#${day}`);

  /**
   * What the stream missed while the page was asleep.
   *
   * A phone playing a call is a phone whose screen locks, and the socket goes with it.
   * Nothing is buffered for us, so on the way back the feed says so (`resumedAt`) and
   * this query fetches the recent window from the archive instead.
   *
   * It also runs on arrival: a stream only carries what happens from now on, so a page
   * that waited for it opened on "Listening…" for most of a minute while calls were
   * flowing. The newest page of the archive fills the list at once.
   */
  const backfillParams = useMemo(() => ({ ...params, page_size: BACKFILL_SIZE }), [params]);
  const backfill = useCalls(backfillParams);
  const resumedAt = feed.resumedAt;
  const backfillRefetch = backfill.refetch;
  useEffect(() => {
    if (resumedAt === null) return;
    // A rolling window is measured from now again; when that moved its start the new
    // query key fetches on its own, and only an unchanged one needs the refetch.
    if (!refreshWindow()) void backfillRefetch();
  }, [resumedAt, refreshWindow, backfillRefetch]);

  // A new filter is a clean slate, as though the page had just opened: the feed's buffer
  // clears itself (`useLiveFeed`) and the backfill asks again under the new filter. Until
  // it answers, the previous filter's page (kept as placeholder data) is not shown.
  const backfillItems = backfill.isPlaceholderData ? undefined : backfill.data?.items;

  /**
   * "Who's active" is about the last ten minutes, which the stream alone cannot answer until
   * ten minutes after the page opened. One request seeds it; the stream and the list keep
   * it current.
   */
  const [activeSince] = useState(() => new Date(Date.now() - ACTIVE_WINDOW_MS).toISOString());
  const activeSeedParams = useMemo(
    () => ({ ...params, date_from: activeSince, page_size: ACTIVE_SEED_SIZE }),
    [params, activeSince],
  );
  const activeSeed = useCalls(activeSeedParams);

  /**
   * Calls reconciliation has demoted: two recorders uploaded the same transmission and
   * this copy lost. The feed says so with `call.superseded` and no call object, because
   * the demoted row no longer passes the filters that would re-read it.
   */
  const superseded = useMemo(() => {
    const ids = new Set<number>();
    for (const event of feed.events) {
      if (event.type === "call.superseded") ids.add(event.id);
    }
    return ids;
  }, [feed.events]);

  // Out of the player's queue too, so previous/next and continuous play never reach a
  // copy. The call actually loaded is left where it is — the store refuses that one.
  useEffect(() => {
    for (const id of superseded) supersededInPlayer(id);
  }, [superseded, supersededInPlayer]);

  const calls = useMemo(() => {
    const seen = new Set<number>();
    const result: Call[] = [];
    /** Where each streamed call sits in `result`, for a fresher backfill copy to replace. */
    const at = new Map<number, number>();
    for (const event of feed.events) {
      if (event.type === "ingest.status" || event.type === "call.superseded") continue;
      if (seen.has(event.call.id)) continue;
      seen.add(event.call.id);
      // The row somebody is listening to stays, dimmed and labelled; every other
      // demoted copy simply goes, so the operator is not shown one call twice.
      if (superseded.has(event.call.id) && event.call.id !== currentId) continue;
      at.set(event.call.id, result.length);
      result.push(event.call);
    }
    if (backfillItems !== undefined) {
      let added = false;
      for (const call of backfillItems) {
        if (seen.has(call.id)) {
          // The stream's copy stands unless the archive's is newer — a transcript or an
          // edit that landed while the page was away, whose event never reached us.
          const position = at.get(call.id);
          const held = position === undefined ? undefined : result[position];
          if (position !== undefined && held !== undefined && isOlderCopy(held, call))
            result[position] = call;
          continue;
        }
        if (superseded.has(call.id) && call.id !== currentId) continue;
        seen.add(call.id);
        result.push(call);
        added = true;
      }
      // Only pay for the sort when the archive actually contributed something the
      // stream had not already delivered.
      if (added) result.sort(compareNewestFirst);
    }
    return result;
  }, [feed.events, backfillItems, superseded, currentId]);

  // Hand every arrival to the player, which decides whether to queue or play it.
  // Only a genuinely new head counts: a backfill after a suspension re-sorts the list
  // without anything having *arrived*, and must not auto-play a call from ten minutes
  // ago as though it had just come over the air.
  const announcedId = useRef<number | null>(null);
  const streamedIds = useMemo(() => {
    const ids = new Set<number>();
    for (const event of feed.events) if ("call" in event) ids.add(event.call.id);
    return ids;
  }, [feed.events]);
  // A call the stream has just delivered keeps an amber key-up edge for a few seconds.
  // The ids already in the buffer when the page opened are history, not arrivals.
  const { freshIds, mark: markFresh } = useFreshIds();
  const heardRef = useRef<Set<number> | null>(null);
  useEffect(() => {
    if (heardRef.current === null) {
      heardRef.current = new Set(streamedIds);
      return;
    }
    const heard = heardRef.current;
    const arrived = [...streamedIds].filter((id) => !heard.has(id));
    for (const id of arrived) heard.add(id);
    markFresh(arrived);
  }, [streamedIds, markFresh]);

  useEffect(() => {
    const newest = calls[0];
    if (!newest || newest.id === announcedId.current) return;
    announcedId.current = newest.id;
    // A head the archive supplied (the arrival or resume backfill) is history, not news.
    if (!streamedIds.has(newest.id)) return;
    liveArrived(newest);
  }, [calls, streamedIds, liveArrived]);

  const seedItems = activeSeed.isPlaceholderData ? undefined : activeSeed.data?.items;
  const active = useMemo(() => {
    const cutoff = Date.now() - ACTIVE_WINDOW_MS;
    const byTalkgroup = new Map<string, { radio: string; at: string }[]>();
    // Newest first, so each radio keeps the time it was *last* heard.
    const seen = new Set(calls.map((call) => call.id));
    const all = [...calls, ...(seedItems ?? []).filter((call) => !seen.has(call.id))].sort(
      compareNewestFirst,
    );
    for (const call of all) {
      if (Date.parse(call.started_at) < cutoff) continue;
      const key = callTalkgroupLabel(call);
      const list = byTalkgroup.get(key) ?? [];
      if (!list.some((entry) => entry.radio === (call.radio_label ?? "unresolved"))) {
        list.push({ radio: call.radio_label ?? "unresolved", at: call.started_at });
      }
      byTalkgroup.set(key, list);
    }
    return [...byTalkgroup.entries()].sort((a, b) => b[1].length - a[1].length);
  }, [calls, seedItems]);
  const activeRadios = active.reduce((sum, [, radios]) => sum + radios.length, 0);

  /**
   * Calls per on-air tgid in the hour before the page opened. Asked once and with none of
   * the page's filters, so no tap asks again; the category is applied to the answer. To the
   * minute, so every reader arriving in it shares the server's cached answer.
   */
  const [busyParams] = useState(() => ({
    date_from: new Date(Math.floor((Date.now() - BUSY_WINDOW_MS) / 60_000) * 60_000).toISOString(),
    has_audio: true,
  }));
  const busy = useCallFacets(busyParams, true, BUSY_FACET);
  const busyBuckets = busy.data?.talkgroup;
  // A failed count is no reason to show no channels: all-time order stands in.
  const busyFailed = busy.failureCount > 0;
  const lastHour = useMemo(() => {
    if (busyBuckets === undefined) return busyFailed ? new Map<number, number>() : null;
    return new Map(mergeByTgid(busyBuckets).map((bucket) => [Number(bucket.key), bucket.count]));
  }, [busyBuckets, busyFailed]);

  // A chosen channel is in the row whether or not it ranks: a filter with no chip on screen
  // narrowed the feed with nothing saying why (a "Listen live" link from a quiet channel's
  // page did exactly that).
  const row = useChannelRow(talkgroups.data?.items, filters.category, filters.talkgroup, lastHour);
  const channelLabels = useMemo(
    () => new Map((talkgroups.data?.items ?? []).map((item) => [item.tgid, talkgroupLabel(item)])),
    [talkgroups.data],
  );
  const chipsLabelId = useId();

  return (
    // On a phone the page scrolls as a whole (`main` is the scroller): two nested scroll
    // panes trapped the thumb and left the feed about four rows. From `lg` it is the
    // console again, the feed and the side column each scrolling in place.
    <div className="flex flex-col lg:h-full lg:min-h-0">
      <PageHeader
        title="Live"
        description="Every call as it is recorded. Turn on auto-play to leave it running like a scanner."
        actions={
          <div className="flex flex-wrap items-center gap-2">
            {/* The feed's state is the header's pill; a second one here said "Live" twice. */}
            <Switch
              checked={live}
              onCheckedChange={setLive}
              label="Follow new calls"
              tip={HELP["live.toggle"]}
            />
            <Switch
              checked={autoPlayNew}
              onCheckedChange={setAutoPlayNew}
              label="Auto-play new calls"
              tip={HELP["live.autoplay"]}
            />
            <Button
              tip={paused ? HELP["live.resume"] : HELP["live.pause"]}
              size="sm"
              active={paused}
              onClick={() => setPaused(!paused)}
            >
              {paused ? <Play size={14} aria-hidden="true" /> : <Pause size={14} aria-hidden="true" />}
              {paused ? "Resume" : "Pause"}
            </Button>
            <Button tip={HELP["live.clear"]} size="sm" variant="ghost" onClick={feed.clear}>
              <Trash2 size={14} aria-hidden="true" /> Clear
            </Button>
          </div>
        }
      />

      {/* The default listen, every category, or one: the same control as on Calls. */}
      <CategoryChips
        selected={filters.category}
        defaultCategories={defaultCategories}
        categories={categories}
        // A chosen channel the new category would hide is dropped, not left filtering
        // the feed out of sight.
        onChange={(category) =>
          patch({
            category,
            talkgroup: talkgroupsAfterCategory(filters.talkgroup, category, talkgroups.data?.items ?? []),
          })
        }
        className="shrink-0 px-4 pb-2 md:px-6"
      />

      <fieldset
        aria-labelledby={chipsLabelId}
        // A fieldset for the group's label; its UA border, margin and min-width reset.
        // One row that scrolls sideways: wrapped, thirteen chips took five lines of a phone.
        // Its height is held while the counts load, so the feed below does not jump.
        className="m-0 flex min-h-[3.25rem] min-w-0 shrink-0 flex-nowrap items-center gap-1.5 overflow-x-auto border-0 px-4 pb-2 pt-0 [scrollbar-width:none] md:min-h-0 md:flex-wrap md:px-6"
      >
        <span id={chipsLabelId} className="mr-1 shrink-0 text-xs font-medium text-ink-2">
          Busiest channels:
        </span>
        {/* `?talkgroup=` is the on-air tgid, never the row's primary key. */}
        {row.map((tgid) => (
          <Chip
            key={tgid}
            label={channelLabels.get(tgid) ?? `TG ${tgid}`}
            tip={HELP["live.filterChip"]}
            active={filters.talkgroup.includes(tgid)}
            onClick={() =>
              patch({
                talkgroup: filters.talkgroup.includes(tgid)
                  ? filters.talkgroup.filter((value) => value !== tgid)
                  : [...filters.talkgroup, tgid],
              })
            }
            className="h-11 shrink-0 whitespace-nowrap md:h-auto"
          />
        ))}
      </fieldset>

      {/* `minmax(0, 1fr)` and `min-w-0`: a grid track's minimum is its content's, so a long
          transcript row pushed "Who's active" off the right edge at 1440 px. */}
      <div className="grid gap-4 p-4 md:p-6 lg:min-h-0 lg:flex-1 lg:grid-cols-[minmax(0,1fr)_18rem]">
        <Card className="flex min-w-0 flex-col lg:min-h-0">
          <CardHeader
            title="Feed"
            hint={HELP["live.feed"]}
            actions={
              <Tip label={HELP["live.quiet"]}>
                <span tabIndex={0} className="text-[11px] tabular-nums text-muted">
                  {feed.lastEventAt
                    ? `last ${formatRelative(new Date(feed.lastEventAt).toISOString())}`
                    : "waiting…"}
                </span>
              </Tip>
            }
          />
          {calls.length === 0 ? (
            <EmptyState
              title={live ? "Listening…" : "The feed is off"}
              hint={
                live
                  ? "Nothing has come through since you opened this page. Calls appear here as they are recorded."
                  : "Turn on Follow new calls to start receiving calls."
              }
              icon={<Radio size={28} />}
            />
          ) : (
            // The same card as Calls and Search: the channel and time, then what was said.
            <div className="lg:min-h-0 lg:flex-1 lg:overflow-y-auto lg:scrollbar-thin">
              <CallCards
                calls={calls}
                selectedId={currentId}
                playingId={playingId}
                freshIds={freshIds}
                // Only ever the row in the player: every other demoted copy is already
                // gone from `calls`.
                supersededIds={superseded}
                onSelect={select}
                onTogglePlay={togglePlay}
                label="Live calls"
              />
            </div>
          )}
        </Card>

        <Card className="flex min-w-0 flex-col lg:min-h-0">
          {/* Folded under the feed on a phone, open beside it on a desk; the summary says
              how many radios are inside before anyone opens it. */}
          <h2 className="m-0">
            <button
              type="button"
              aria-expanded={whoShown}
              aria-controls="live-who-active"
              onClick={() => setWhoOpen(!whoShown)}
              className="flex min-h-11 w-full items-center gap-2 px-4 py-3 text-left hover:bg-surface-2"
            >
              <span className="min-w-0 flex-1">
                <span className="block text-sm font-semibold text-ink">
                  Who's active{" "}
                  <span className="font-normal tabular-nums text-ink-2">
                    ({activeRadios} {activeRadios === 1 ? "radio" : "radios"})
                  </span>
                </span>
                <span className="block text-xs text-ink-2">
                  <HelpText id="live.whoActive" />
                </span>
              </span>
              <ChevronDown
                size={16}
                aria-hidden="true"
                className={cn("shrink-0 text-ink-2 transition-transform", whoShown && "rotate-180")}
              />
            </button>
          </h2>
          <div
            id="live-who-active"
            hidden={!whoShown}
            className="flex min-w-0 flex-col border-t border-line lg:min-h-0 lg:flex-1"
          >
            {active.length === 0 ? (
              <EmptyState title="Nobody yet" hint="Radios heard in the last ten minutes appear here." />
            ) : (
              // The radio chips are not tab stops (they only carry a tooltip), so the list
              // itself is: on a desk it scrolls, and a keyboard has to reach it to scroll it.
              <ul
                className="divide-y divide-line lg:min-h-0 lg:flex-1 lg:overflow-y-auto lg:scrollbar-thin"
                aria-label="Who's active"
                tabIndex={0}
              >
                {active.map(([alias, radios]) => (
                  <li key={alias} className="px-3 py-2">
                    <p className="truncate text-xs font-semibold text-ink">{alias}</p>
                    <ul className="mt-1 flex flex-wrap gap-1">
                      {radios.map((entry) => (
                        <li key={entry.radio}>
                          <Tip
                            label={`${HELP["live.whoActive.radio"]} — last heard ${formatClock(entry.at)}`}
                          >
                            <span
                              tabIndex={0}
                              className="inline-block rounded-full border border-line px-1.5 py-0.5 text-[11px] text-ink-2"
                            >
                              {entry.radio}
                            </span>
                          </Tip>
                        </li>
                      ))}
                    </ul>
                  </li>
                ))}
              </ul>
            )}
            {radioDirectory ? (
              <div className="border-t border-line p-3">
                <Link to="/radios" className="text-xs text-accent-ink hover:underline">
                  Full radio directory
                </Link>
              </div>
            ) : null}
          </div>
        </Card>
      </div>
    </div>
  );
}
