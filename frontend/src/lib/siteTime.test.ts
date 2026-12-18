/**
 * The site's clock: days, dates and times are the deployment's (`tz` on `/auth/me`), not the
 * browser's, and "today" moves on at the site's midnight on a page left open.
 */
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { parseFilters, presetRange, toApiParams, useApiParams } from "../state/filters";
import { formatCallTime, formatCardTime, formatDate, formatDateTime } from "./format";
import { previousDay, setSiteZone, siteDay, useSiteDay, useSiteZone } from "./siteTime";

/** Far from any zone this suite is likely to run in, and half an hour off the hour. */
const FAR = "Australia/Adelaide"; // UTC+10:30 in December
const filters = (query: string) => parseFilters(new URLSearchParams(query));

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe("the site's clock", () => {
  it("shows times and dates in the site's zone", () => {
    setSiteZone(FAR);
    expect(formatCallTime("2026-12-18T14:00:05Z")).toBe("Dec 19, 00:30:05");
    expect(formatDateTime("2026-12-18T14:00:05Z")).toBe("2026-12-19 00:30:05");
    expect(formatDate("2026-12-18T14:00:05Z")).toBe("2026-12-19");
  });

  it("leaves a value that carries no zone as written", () => {
    setSiteZone(FAR);
    // `started_local`, and a bare date: already the site's, and shifting them is the bug.
    expect(formatDateTime("2026-12-18T23:59:59")).toBe("2026-12-18 23:59:59");
    expect(formatDate("2026-12-18")).toBe("2026-12-18");
  });

  it("calls a card's time today's by the site's date", () => {
    setSiteZone(FAR);
    const now = new Date("2026-12-18T14:00:00Z"); // 00:30 on the 19th there
    expect(formatCardTime("2026-12-18T13:45:00Z", now)).toBe("00:15:00");
    expect(formatCardTime("2026-12-18T13:15:00Z", now)).toBe("Dec 18, 23:45");
  });

  it("ignores a zone the browser does not know", () => {
    setSiteZone("Nowhere/Atall");
    expect(formatCallTime("2026-12-18T14:00:05Z")).not.toBe("—");
  });
});

describe("the zone a page is drawn again for", () => {
  afterEach(() => vi.unstubAllEnvs());

  it("is not another name of the browser's own", () => {
    vi.stubEnv("TZ", "America/New_York");
    const { result } = renderHook(() => useSiteZone());
    act(() => setSiteZone("US/Eastern"));
    expect(result.current).toBe("");
    act(() => setSiteZone("America/Denver"));
    expect(result.current).toBe("America/Denver");
    act(() => setSiteZone("US/Mountain"));
    expect(result.current).toBe("America/Denver");
  });
});

describe("today and yesterday", () => {
  it("are the site's calendar days, which the server cuts", () => {
    setSiteZone(FAR);
    const now = new Date("2026-12-18T14:00:00Z");
    expect(presetRange("today", now)).toEqual({ from: "2026-12-19", to: null });
    expect(presetRange("yesterday", now)).toEqual({ from: "2026-12-18", to: "2026-12-18" });
  });

  it("stay whole days when the clocks change", () => {
    setSiteZone("America/Menominee");
    // 1 November 2026 is 25 hours long there: 24 hours before 23:30 is still 1 November.
    expect(presetRange("yesterday", new Date("2026-11-02T05:30:00Z"))?.from).toBe("2026-10-31");
    expect(previousDay("2026-03-01")).toBe("2026-02-28");
  });

  it("move on at the site's midnight on a page left open", () => {
    setSiteZone("America/Menominee");
    vi.setSystemTime(new Date("2026-12-19T05:58:00Z")); // 23:58 on the 18th
    const today = filters("preset=today");
    const yesterday = filters("preset=yesterday");
    const rolling = filters("preset=24h");
    const { result } = renderHook(() => ({
      today: useApiParams(today),
      yesterday: useApiParams(yesterday),
      rolling: useApiParams(rolling),
    }));
    expect(result.current.today.params.date_from).toBe("2026-12-18");
    const held = result.current.rolling.params;
    const question = result.current.today.day;
    act(() => void vi.advanceTimersByTime(3 * 60_000));
    expect(result.current.today.params.date_from).toBe("2026-12-19");
    expect(result.current.yesterday.params).toMatchObject({ date_from: "2026-12-18", date_to: "2026-12-18" });
    // A new day is a new question; a rolling window has no midnight and holds still.
    expect(result.current.today.day).not.toBe(question);
    expect(result.current.rolling.params).toBe(held);
    expect(result.current.rolling.day).toBe("");
  });

  it("name one day to the API and to the list, even as midnight passes between the two", () => {
    setSiteZone("America/Menominee");
    vi.setSystemTime(new Date("2026-12-19T05:59:59.999Z"));
    const today = filters("preset=today");
    // The clock strikes after the hook has read the day and before it builds the request.
    const striking = {
      ...today,
      get preset() {
        vi.setSystemTime(new Date("2026-12-19T06:00:00.001Z"));
        return "today" as const;
      },
    };
    const drawn: (string | undefined)[][] = [];
    renderHook(() => {
      const { params, day } = useApiParams(striking);
      drawn.push([params.date_from, day]);
    });
    // Every render, not only the last: one mixed pair is a request filed under the old day.
    for (const [asked, filed] of drawn) expect(asked).toBe(filed);
  });

  it("catch up when a phone locked over midnight wakes", () => {
    setSiteZone("America/Menominee");
    vi.setSystemTime(new Date("2026-12-19T04:00:00Z"));
    const { result } = renderHook(() => useSiteDay());
    expect(result.current).toBe("2026-12-18");
    // The timers were frozen with the page: only the clock moved.
    vi.setSystemTime(new Date("2026-12-19T13:00:00Z"));
    act(() => void document.dispatchEvent(new Event("visibilitychange")));
    expect(result.current).toBe("2026-12-19");
  });

  it("sends a custom range and a rolling start as before", () => {
    setSiteZone(FAR);
    const now = new Date("2026-12-18T14:00:30Z");
    expect(toApiParams(filters("preset=24h"), {}, now).date_from).toBe("2026-12-17T14:00:00.000Z");
    expect(siteDay(now)).toBe("2026-12-19");
  });
});
