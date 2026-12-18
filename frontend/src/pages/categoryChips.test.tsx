/**
 * Review 2026-12-09 #2: one tap to fire, EMS or law on Live and Calls. The chips write the
 * same `category` filter as the rail, so the URL stays the link. Generic categories only.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TALKGROUPS } from "../api/mock/dataset";
import type { CallFilterParams } from "../api/types";
import { talkgroupLabel } from "../lib/format";
import { renderWithProviders } from "../test/render";
import { Calls } from "./Calls";
import { Live } from "./Live";
import { TalkgroupDetail } from "./TalkgroupDetail";

const feedParams: CallFilterParams[] = [];

vi.mock("../api/live", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/live")>();
  return {
    ...actual,
    useLiveFeed: (params: CallFilterParams, enabled: boolean, questionKey?: string) => {
      feedParams.push(params);
      return actual.useLiveFeed(params, enabled, questionKey);
    },
  };
});

let search = "";
function LocationProbe() {
  search = useLocation().search;
  return null;
}
const lastFeed = () => feedParams[feedParams.length - 1];

beforeEach(async () => {
  feedParams.length = 0;
  search = "";
  const { resetMockState } = await import("../api/mock");
  resetMockState();
});

afterEach(() => localStorage.clear());

describe.each([
  ["Live", "/live", () => <Live />],
  ["Calls", "/calls", () => <Calls />],
] as const)("%s's category chips", (_name, path, page) => {
  it("lead with Default listen, All, Fire, EMS and Law", async () => {
    renderWithProviders(page(), path);
    const row = await screen.findByRole("group", { name: "Categories" });
    const names = within(row)
      .getAllByRole("button")
      .map((chip) => chip.textContent);
    expect(names.slice(0, 5)).toEqual(["Default listen", "All", "Fire", "EMS", "Law"]);
    expect(within(row).getByRole("button", { name: "Default listen" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("narrow to one category in one tap, and back to All on a second", async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <>
        {page()}
        <LocationProbe />
      </>,
      path,
    );
    const row = await screen.findByRole("group", { name: "Categories" });
    await user.click(within(row).getByRole("button", { name: "Fire" }));
    expect(search).toBe("?category=fire");
    expect(within(row).getByRole("button", { name: "Fire" })).toHaveAttribute("aria-pressed", "true");
    await waitFor(() => expect(lastFeed()?.category).toEqual(["fire"]));

    await user.click(within(row).getByRole("button", { name: "Fire" }));
    expect(search).toBe("?category=all");
    expect(within(row).getByRole("button", { name: "All" })).toHaveAttribute("aria-pressed", "true");
  });

  it("are 44 px tall on a phone and carry their category's edge colour", async () => {
    renderWithProviders(page(), path);
    const row = await screen.findByRole("group", { name: "Categories" });
    const fire = within(row).getByRole("button", { name: "Fire" });
    expect(fire).toHaveClass("h-11");
    expect(fire.style.getPropertyValue("--chip")).toMatch(/^#|^rgb/);
    expect(row).toHaveClass("overflow-x-auto", "flex-nowrap");
  });
});

/**
 * Review of fix/frontend-review #2: Live must never be narrowed by a talkgroup it does not
 * show. A chosen channel is always a visible, removable chip, and a category chip that
 * would hide it drops it from the filter (rather than leaving the feed silent).
 */
describe("Live's talkgroup filter stays visible", () => {
  // The quietest visible channel: never among the twelve busiest.
  const quiet = [...TALKGROUPS]
    .filter((talkgroup) => !talkgroup.is_hidden)
    .sort((a, b) => a.call_count - b.call_count)[0] as (typeof TALKGROUPS)[number];

  it("from the talkgroup page's Listen live link, even outside the top twelve", async () => {
    const user = userEvent.setup();
    renderWithProviders(<TalkgroupDetail />, `/talkgroups/${quiet.id}`, "/talkgroups/:id");
    const link = await screen.findByRole("link", { name: "Listen live" });
    const href = link.getAttribute("href") as string;
    expect(href).toBe(`/live?talkgroup=${quiet.tgid}&category=all`);

    renderWithProviders(
      <>
        <Live />
        <LocationProbe />
      </>,
      href,
    );
    const row = await screen.findByRole("group", { name: "Busiest channels:" });
    const chip = await within(row).findByRole("button", { name: talkgroupLabel(quiet) });
    expect(chip).toHaveAttribute("aria-pressed", "true");
    // Leading the row as a chosen channel, not because it happened to rank.
    expect(within(row).getAllByRole("button")[0]).toBe(chip);
    await user.click(chip);
    expect(search).toBe("?category=all");
  });

  it("drops a channel the new category would hide", async () => {
    const user = userEvent.setup();
    const fire = TALKGROUPS.find((talkgroup) => talkgroup.category === "fire") as (typeof TALKGROUPS)[number];
    renderWithProviders(
      <>
        <Live />
        <LocationProbe />
      </>,
      `/live?talkgroup=${fire.tgid}&category=all`,
    );
    const categories = await screen.findByRole("group", { name: "Categories" });
    // Wait for the directory, which is what says which category the channel is in.
    await screen.findByRole("button", { name: talkgroupLabel(fire) });
    await user.click(within(categories).getByRole("button", { name: "EMS" }));
    expect(search).toBe("?category=ems");
  });

  it("keeps a channel the new category includes", async () => {
    const user = userEvent.setup();
    const fire = TALKGROUPS.find((talkgroup) => talkgroup.category === "fire") as (typeof TALKGROUPS)[number];
    renderWithProviders(
      <>
        <Live />
        <LocationProbe />
      </>,
      `/live?talkgroup=${fire.tgid}&category=all`,
    );
    const categories = await screen.findByRole("group", { name: "Categories" });
    await screen.findByRole("button", { name: talkgroupLabel(fire) });
    await user.click(within(categories).getByRole("button", { name: "Fire" }));
    expect(search).toBe(`?talkgroup=${fire.tgid}&category=fire`);
  });
});
