/**
 * Review of fix/frontend-review #6 and #7: the busiest-channel chips hold still under a
 * thumb, and ranking them costs one small count rather than an hour of calls per tap.
 */
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, type Mock, vi } from "vitest";
import * as client from "../api/client";
import * as live from "../api/live";
import { TALKGROUPS } from "../api/mock/dataset";
import type { Call, Facets, LiveEvent, Paginated } from "../api/types";
import { talkgroupLabel } from "../lib/format";
import { renderWithProviders } from "../test/render";
import { Live, rankBusiest } from "./Live";

const realGet = client.apiGet;
const pool = TALKGROUPS.filter((talkgroup) => !talkgroup.is_hidden && talkgroup.category === "fire");
const [first, second] = pool as [(typeof TALKGROUPS)[number], (typeof TALKGROUPS)[number]];

let releaseFacets: () => void;
let facets: Mock<(params: unknown) => Promise<Facets>>;

beforeEach(() => {
  const gate = new Promise<void>((resolve) => {
    releaseFacets = resolve;
  });
  // `second` is the busiest of the hour, `first` next.
  facets = vi.fn(async () => {
    await gate;
    return {
      talkgroup: [
        { key: String(second.tgid), label: "", count: 40 },
        { key: String(first.tgid), label: "", count: 30 },
      ],
    } as unknown as Facets;
  });
  vi.restoreAllMocks();
  vi.spyOn(client, "apiGet").mockImplementation((path, params, signal) =>
    path === "/calls/facets" ? (facets(params) as never) : realGet(path, params, signal),
  );
});

const row = () => screen.getByRole("group", { name: "Busiest channels:" });
const names = () =>
  within(row())
    .queryAllByRole("button")
    .map((chip) => chip.textContent);

describe("the busiest channels on Live", () => {
  it("appear ranked, not ranked again in front of the reader", async () => {
    renderWithProviders(<Live />, "/live?category=all");
    await screen.findByRole("list", { name: "Live calls" });
    // The directory is in and the counts are not: an all-time order now would reshuffle.
    expect(names()).toEqual([]);
    releaseFacets();
    await waitFor(() => expect(names().length).toBeGreaterThan(2));
    expect(names().slice(0, 2)).toEqual([talkgroupLabel(second), talkgroupLabel(first)]);
  });

  it("stay where they are when one is tapped, and tapped again", async () => {
    const user = userEvent.setup();
    releaseFacets();
    renderWithProviders(<Live />, "/live?category=all");
    await waitFor(() => expect(names().length).toBeGreaterThan(2));
    const before = names();
    const third = () => within(row()).getAllByRole("button")[2] as HTMLElement;
    await user.click(third());
    expect(third()).toHaveAttribute("aria-pressed", "true");
    expect(names()).toEqual(before);
    await user.click(third());
    expect(third()).toHaveAttribute("aria-pressed", "false");
    expect(names()).toEqual(before);
  });

  it("do not move as calls arrive", async () => {
    releaseFacets();
    const page = (await realGet("/calls", { page_size: 1 })) as Paginated<Call>;
    const template = page.items[0] as Call;
    let events: LiveEvent[] = [];
    vi.spyOn(live, "useLiveFeed").mockImplementation(() => ({
      events,
      state: "open",
      lastEventAt: null,
      resumedAt: null,
      clear: () => {},
    }));
    renderWithProviders(<Live />, "/live?category=all");
    await waitFor(() => expect(names().length).toBeGreaterThan(2));
    const before = names();
    const quiet = before[before.length - 1];
    const talkgroup = TALKGROUPS.find((tg) => talkgroupLabel(tg) === quiet) as (typeof TALKGROUPS)[number];
    events = Array.from({ length: 60 }, (_, i) => ({
      type: "call.new",
      call: { ...template, id: 900_000 + i, tgid: talkgroup.tgid, started_at: new Date().toISOString() },
    })) as LiveEvent[];
    await act(async () => {
      // Any state change on the page re-reads the feed.
      screen.getByRole("button", { name: /Pause/ }).click();
    });
    expect(names()).toEqual(before);
  });

  it("are ranked from one count of the hour, whatever is tapped", async () => {
    const user = userEvent.setup();
    releaseFacets();
    renderWithProviders(<Live />, "/live");
    await waitFor(() => expect(names().length).toBeGreaterThan(1));
    await user.click(within(row()).getAllByRole("button")[0] as HTMLElement);
    await user.click(
      within(screen.getByRole("group", { name: "Categories" })).getByRole("button", { name: "Fire" }),
    );
    await act(() => new Promise((resolve) => setTimeout(resolve, 600)));
    expect(facets).toHaveBeenCalledTimes(1);
    const asked = facets.mock.calls[0]?.[0] as Record<string, unknown>;
    expect(asked).toMatchObject({ dimensions: "talkgroup", has_audio: true });
    expect(asked).not.toHaveProperty("talkgroup");
    expect(asked).not.toHaveProperty("category");
    const age = Date.now() - Date.parse(String(asked.date_from));
    expect(age).toBeGreaterThanOrEqual(60 * 60_000);
    expect(age).toBeLessThan(62 * 60_000);
    // No request on the page carries more than ten minutes of calls, or 200 of them.
    const lists = vi
      .mocked(client.apiGet)
      .mock.calls.filter(([path]) => path === "/calls")
      .map(([, params]) => params as Record<string, unknown>);
    for (const params of lists) expect(Number(params.page_size)).toBeLessThanOrEqual(200);
  });

  it("offer a number two systems share once", () => {
    const tg = (tgid: number, call_count: number) => ({ tgid, call_count, category: "fire" });
    expect(rankBusiest([tg(1, 5), tg(1, 9), tg(2, 7)], [], new Map()).map((t) => t.call_count)).toEqual([
      9, 7,
    ]);
  });
});
