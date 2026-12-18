/**
 * The talkgroup picker lists the talkgroups active in the window, not the whole directory.
 *
 * Reviewing an incident means picking the channels that carried it out of ~2,500 that
 * mostly sat silent. With a time window, the options come from `/calls/facets` for the
 * current filters minus `category` and `talkgroup` — so a channel outside the default
 * listen still shows, and picking one does not shrink the list — busiest first.
 */

import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as client from "../../api/client";
import { TALKGROUPS } from "../../api/mock/dataset";
import type { Facets } from "../../api/types";
import { type CallFilters, defaultFilters } from "../../state/filters";
import { renderWithProviders } from "../../test/render";
import { FilterRail } from "./FilterRail";

const realGet = client.apiGet;

const [QUIET, BUSY, SILENT] = TALKGROUPS.filter((tg) => tg.alias) as [
  (typeof TALKGROUPS)[number],
  (typeof TALKGROUPS)[number],
  (typeof TALKGROUPS)[number],
];

function answerFacets(buckets: { tgid: number; label: string; count: number }[]) {
  return vi.spyOn(client, "apiGet").mockImplementation((path, params, signal) => {
    if (path === "/calls/facets") {
      return (realGet(path, params, signal) as Promise<Facets>).then((body) => ({
        ...body,
        talkgroup: buckets.map((b) => ({ key: String(b.tgid), label: b.label, count: b.count })),
        incomplete: false,
      })) as never;
    }
    return realGet(path, params, signal);
  });
}

afterEach(() => vi.restoreAllMocks());

function renderRail(filters: CallFilters = defaultFilters(), patch = vi.fn()) {
  renderWithProviders(
    <FilterRail filters={filters} patch={patch} reset={vi.fn()} activeCount={0} />,
    "/calls",
  );
  return patch;
}

async function openPicker() {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /^Talkgroups/ }));
  const search = await screen.findByRole("searchbox", { name: "Search Talkgroups" });
  const panel = search.closest("[role=dialog]") as HTMLElement;
  return { user, panel };
}

const optionNames = (panel: HTMLElement) =>
  within(panel)
    .queryAllByRole("button")
    .filter((b) => b.hasAttribute("aria-pressed"))
    .map((b) => b.textContent ?? "");

const tgName = (tg: (typeof TALKGROUPS)[number]) => `${tg.alias} · ${tg.tgid}`;

describe("the active-talkgroup picker", () => {
  it("lists only talkgroups with calls in the window, busiest first, with counts", async () => {
    answerFacets([
      { tgid: QUIET.tgid, label: QUIET.alias as string, count: 3 },
      { tgid: BUSY.tgid, label: BUSY.alias as string, count: 9 },
    ]);
    renderRail();
    const { panel } = await openPicker();
    await waitFor(() => expect(optionNames(panel)).toEqual([`${tgName(BUSY)}9`, `${tgName(QUIET)}3`]));
  });

  it("ignores the category and talkgroup filters when asking for activity", async () => {
    const get = answerFacets([{ tgid: BUSY.tgid, label: BUSY.alias as string, count: 9 }]);
    renderRail({ ...defaultFilters(), category: ["fire"], talkgroup: [BUSY.tgid] });
    await openPicker();
    await waitFor(() => {
      const asked = get.mock.calls.filter(([path]) => path === "/calls/facets");
      expect(asked.length).toBeGreaterThan(0);
      const params = asked[asked.length - 1]?.[1] as Record<string, unknown>;
      expect(params).not.toHaveProperty("category");
      expect(params).not.toHaveProperty("talkgroup");
      expect(params.limit).toBe(500);
      // Only the dimension the picker reads: the other nine are work nobody looks at.
      expect(params.dimensions).toBe("talkgroup");
      expect(params).toHaveProperty("date_from");
    });
  });

  it("keeps a selected talkgroup with no calls in the window", async () => {
    answerFacets([{ tgid: BUSY.tgid, label: BUSY.alias as string, count: 9 }]);
    renderRail({ ...defaultFilters(), talkgroup: [SILENT.tgid] });
    const { panel } = await openPicker();
    await waitFor(() => expect(optionNames(panel)).toEqual([`${tgName(SILENT)}0`, `${tgName(BUSY)}9`]));
    const silent = within(panel).getByRole("button", { name: new RegExp(`${SILENT.alias} `) });
    expect(silent).toHaveAttribute("aria-pressed", "true");
  });

  it("lists the selected talkgroups first, so the picker's cut never drops them", async () => {
    // More active talkgroups than the picker shows (400), the selected one the quietest.
    const crowd = Array.from({ length: 450 }, (_, n) => ({
      tgid: 900000 + n,
      label: `CROWD ${n}`,
      count: 1000 - n,
    }));
    answerFacets([...crowd, { tgid: QUIET.tgid, label: QUIET.alias as string, count: 1 }]);
    renderRail({ ...defaultFilters(), talkgroup: [QUIET.tgid, SILENT.tgid] });
    const { panel } = await openPicker();
    await waitFor(() => {
      const names = optionNames(panel);
      expect(names.slice(0, 2)).toEqual([`${tgName(QUIET)}1`, `${tgName(SILENT)}0`]);
      expect(names[2]).toBe("CROWD 0 · 9000001000");
    });
  });

  it("show all talkgroups falls back to the full directory", async () => {
    answerFacets([{ tgid: BUSY.tgid, label: BUSY.alias as string, count: 9 }]);
    renderRail();
    const { user, panel } = await openPicker();
    await waitFor(() => expect(optionNames(panel)).toHaveLength(1));
    await user.keyboard("{Escape}");
    await user.click(screen.getByRole("switch", { name: "Show all talkgroups" }));
    const reopened = await openPicker();
    await waitFor(() => expect(optionNames(reopened.panel).length).toBeGreaterThan(3));
    expect(optionNames(reopened.panel).some((name) => name.startsWith(tgName(QUIET)))).toBe(true);
  });

  it("merges buckets that share a tgid into one option with the summed count", async () => {
    // The facets group by tgid and alias: one tgid on two systems is two buckets, but
    // `?talkgroup=` is the tgid alone, so it is one option.
    answerFacets([
      { tgid: BUSY.tgid, label: BUSY.alias as string, count: 9 },
      { tgid: QUIET.tgid, label: QUIET.alias as string, count: 5 },
      { tgid: BUSY.tgid, label: "OTHER SYSTEM", count: 4 },
    ]);
    renderRail();
    const { panel } = await openPicker();
    await waitFor(() => expect(optionNames(panel)).toEqual([`${tgName(BUSY)}13`, `${tgName(QUIET)}5`]));
  });

  it("never shows the previous window's talkgroups while the new window settles", async () => {
    const yesterdayOnly = { tgid: QUIET.tgid, label: QUIET.alias as string, count: 2 };
    const todayOnly = { tgid: BUSY.tgid, label: BUSY.alias as string, count: 9 };
    vi.spyOn(client, "apiGet").mockImplementation((path, params, signal) => {
      if (path === "/calls/facets") {
        const bucket = params?.date_to ? yesterdayOnly : todayOnly;
        return Promise.resolve({
          talkgroup: [{ key: String(bucket.tgid), label: bucket.label, count: bucket.count }],
          incomplete: false,
        }) as never;
      }
      return realGet(path, params, signal);
    });
    function Harness() {
      const [preset, setPreset] = useState<CallFilters["preset"]>("today");
      return (
        <>
          <button type="button" onClick={() => setPreset("yesterday")}>
            switch to yesterday
          </button>
          <FilterRail
            filters={{ ...defaultFilters(), preset }}
            patch={vi.fn()}
            reset={vi.fn()}
            activeCount={0}
          />
        </>
      );
    }
    renderWithProviders(<Harness />, "/calls");
    const first = await openPicker();
    await waitFor(() => expect(optionNames(first.panel)).toEqual([`${tgName(BUSY)}9`]));
    await first.user.keyboard("{Escape}");
    await first.user.click(screen.getByRole("button", { name: "switch to yesterday" }));
    const second = await openPicker();
    // Today's list must not stand in for yesterday's, not even for the debounce.
    expect(optionNames(second.panel)).not.toEqual([`${tgName(BUSY)}9`]);
    await waitFor(() => expect(optionNames(second.panel)).toEqual([`${tgName(QUIET)}2`]));
  });

  it("lists the whole directory when the view has no time window", async () => {
    answerFacets([{ tgid: BUSY.tgid, label: BUSY.alias as string, count: 9 }]);
    renderRail({ ...defaultFilters(), preset: "all" });
    const { panel } = await openPicker();
    await waitFor(() => expect(optionNames(panel).length).toBeGreaterThan(3));
  });
});
