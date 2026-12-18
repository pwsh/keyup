/** Calls and Live left open on Today: at the site's midnight the old day's calls go. */
import { act, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as client from "../api/client";
import type { Call, Paginated } from "../api/types";
import { setSiteZone } from "../lib/siteTime";
import { renderWithProviders } from "../test/render";
import { Calls } from "./Calls";
import { Live } from "./Live";

const realGet = client.apiGet;

/** What the stream delivers: one call on the 18th, in place of the mock's steady traffic. */
const streamed = vi.hoisted(() => ({ call: null as unknown }));
vi.mock("../api/mock/live", () => ({
  subscribeMockLive: (params: { date_from?: string }, push: (event: unknown) => void) => {
    if (params.date_from !== "2026-12-18") return () => {};
    const timer = setTimeout(() => push({ type: "call.new", call: streamed.call }), 1000);
    return () => clearTimeout(timer);
  },
}));

beforeEach(async () => {
  const template = ((await realGet("/calls", { page_size: 1 })) as Paginated<Call>).items[0] as Call;
  const on = (day: string, id: number): Call => ({
    ...template,
    id,
    started_at: `${day}T20:00:00Z`,
    transcript_text: `said on ${day}`,
  });
  streamed.call = {
    ...on("2026-12-18", 910_003),
    transcript_text: "streamed on 2026-12-18",
  };
  // The mock site's zone, as a second visit has it: known before the page asks anything.
  setSiteZone("America/Denver");
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-19T06:58:30Z")); // 23:58:30 on the 18th in Denver
  vi.spyOn(client, "apiGet").mockImplementation(async (path, params, signal) => {
    const body = await realGet(path, params, signal);
    if (path !== "/calls") return body as never;
    const items =
      params?.date_from === "2026-12-18"
        ? [on("2026-12-18", 910_001)]
        : params?.date_from === "2026-12-19"
          ? [on("2026-12-19", 910_002)]
          : [];
    return { ...(body as Paginated<Call>), items, total: items.length, next_cursor: null } as never;
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe.each([
  ["Calls", "/calls", () => <Calls />],
  ["Live", "/live", () => <Live />],
] as const)("%s on Today", (_name, path, page) => {
  it("starts the new day's list at midnight", async () => {
    renderWithProviders(page(), `${path}?preset=today&category=all`);
    expect(await screen.findByText(/said on 2026-12-18/)).toBeInTheDocument();
    expect(
      await screen.findByText(/streamed on 2026-12-18/, undefined, { timeout: 5000 }),
    ).toBeInTheDocument();
    await act(async () => void (await vi.advanceTimersByTimeAsync(100_000)));
    expect(await screen.findByText(/said on 2026-12-19/)).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText(/on 2026-12-18/)).not.toBeInTheDocument());
  });
});
