/**
 * The site's clock: the deployment's `TZ`, which every time in the app is shown in.
 *
 * The server cuts bare dates, the time of day and the day of the week on that clock, so a
 * reader whose phone is on another zone must see it too: otherwise "Today" starts at the
 * wrong midnight and a call filtered to 22:00 reads 20:00. `/auth/me` names the zone; until
 * it answers (or when an older API does not say) the browser's own is used, which for a
 * local listener is the same one.
 */
import { useSyncExternalStore } from "react";

export interface WallClock {
  year: number;
  /** 1 to 12. */
  month: number;
  day: number;
  hour: number;
  minute: number;
  second: number;
}

const makeFormat = (timeZone?: string) =>
  new Intl.DateTimeFormat("en-US", {
    timeZone,
    hourCycle: "h23",
    year: "numeric",
    month: "numeric",
    day: "numeric",
    hour: "numeric",
    minute: "numeric",
    second: "numeric",
  });

/** A zone's canonical name: `US/Eastern` is another name for `America/New_York`. */
const canonicalZone = (timeZone?: string): string => makeFormat(timeZone).resolvedOptions().timeZone;

/** `null` is "the browser's own". */
let zone: string | null = null;
let clock = makeFormat();

const listeners = new Set<() => void>();
const notify = () => {
  for (const listener of listeners) listener();
};

/** Take the zone `/auth/me` names. An unknown name is ignored rather than breaking every time shown. */
export function setSiteZone(next: string | null | undefined): void {
  let wanted: string | null = null;
  try {
    const named = next ? canonicalZone(next) : null;
    if (named !== canonicalZone()) wanted = named;
  } catch {
    return;
  }
  if (wanted === zone) return;
  clock = makeFormat(wanted ?? undefined);
  zone = wanted;
  cached = null;
  notify();
}

/** The wall clock of an instant at the site. */
export function siteClock(instant: Date): WallClock {
  const parts: Record<string, number> = {};
  for (const part of clock.formatToParts(instant)) parts[part.type] = Number(part.value);
  return parts as unknown as WallClock;
}

const pad = (value: number, width = 2): string => String(value).padStart(width, "0");

/** `2026-12-18`: the site's calendar date at an instant. */
export function siteDay(instant: Date = new Date()): string {
  const { year, month, day } = siteClock(instant);
  return `${pad(year, 4)}-${pad(month)}-${pad(day)}`;
}

/** The date before an ISO date. Calendar arithmetic: a day is not always 24 hours. */
export function previousDay(day: string): string {
  return new Date(Date.parse(`${day}T00:00:00Z`) - 86_400_000).toISOString().slice(0, 10);
}

/* ------------------------------------------------------------- the rollover */

/** The last answer, good for the minute it was asked in: a day never turns mid-minute. */
let cached: { minute: number; day: string } | null = null;

function today(): string {
  const minute = Math.floor(Date.now() / 60_000);
  if (cached?.minute !== minute) cached = { minute, day: siteDay() };
  return cached.day;
}

let timer: ReturnType<typeof setTimeout> | undefined;

/**
 * Wake at the site's midnight. At most an hour at a time, so a clock change on the way
 * cannot make it an hour late.
 */
function arm(): void {
  clearTimeout(timer);
  const { hour, minute, second } = siteClock(new Date());
  const left = 86_400 - (hour * 3600 + minute * 60 + second);
  timer = setTimeout(() => {
    notify();
    arm();
  }, Math.min(left, 3600) * 1000);
}

/** A phone that was locked over midnight had its timers frozen; look again when it wakes. */
function onVisible(): void {
  if (document.visibilityState !== "visible") return;
  notify();
  arm();
}

function subscribe(listener: () => void): () => void {
  if (listeners.size === 0) {
    arm();
    document.addEventListener("visibilitychange", onVisible);
  }
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (listeners.size > 0) return;
    clearTimeout(timer);
    document.removeEventListener("visibilitychange", onVisible);
  };
}

/** The site's date today, re-rendering the component when midnight passes. */
export const useSiteDay = (): string => useSyncExternalStore(subscribe, today);

const currentZone = (): string => zone ?? "";

/** The site's zone when it is not the browser's, else `""`. Changes once, when `/auth/me` answers. */
export const useSiteZone = (): string => useSyncExternalStore(subscribe, currentZone);
