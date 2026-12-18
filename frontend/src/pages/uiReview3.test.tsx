/**
 * The 2026-12-09 frontend review: one case per fix a test can hold in place. Numbers are
 * the review's.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { apiPost } from "../api/client";
import { useLiveFeed } from "../api/live";
import { CALLS, TALKGROUPS } from "../api/mock/dataset";
import type { Call } from "../api/types";
import { AppLayout } from "../components/layout/AppLayout";
import { talkgroupLabel } from "../lib/format";
import { renderWithProviders } from "../test/render";
import { CallDetail } from "./CallDetail";
import { Calls } from "./Calls";
import { Help } from "./Help";
import { Live, rankBusiest } from "./Live";
import { SearchPage } from "./SearchPage";
import { Stats } from "./Stats";
import { Talkgroups } from "./Talkgroups";

vi.mock("../lib/useMediaQuery", () => ({
  useMediaQuery: (query: string) => {
    const min = /\(min-width:\s*(\d+)px\)/.exec(query);
    return min ? window.innerWidth >= Number(min[1]) : false;
  },
}));

afterEach(() => {
  vi.restoreAllMocks();
  window.innerWidth = 1440;
});

const renderDetail = (call: Call) => renderWithProviders(<CallDetail />, `/calls/${call.id}`, "/calls/:id");

describe("#3 the emergency header chip", () => {
  it('says "Emergency", never "failed"', async () => {
    const urgent = CALLS.find((call) => call.emergency === true) as Call;
    renderDetail(urgent);
    await screen.findByRole("heading", { level: 1 });
    expect(await screen.findByText("Emergency")).toBeInTheDocument();
    expect(screen.queryByText("failed")).not.toBeInTheDocument();
  });
});

describe("#5 Statistics", () => {
  it("shows placeholders, not zeros, until the numbers arrive", () => {
    renderWithProviders(<Stats />, "/stats");
    // The first paint, before the overview answers.
    expect(screen.queryByText("0.0")).not.toBeInTheDocument();
    expect(screen.queryByText(/h in total/)).not.toBeInTheDocument();
    expect(screen.queryByText("0%")).not.toBeInTheDocument();
    const tile = screen.getByText("Calls today").closest("dl") as HTMLElement;
    expect(within(tile).getByText("Loading")).toBeInTheDocument();
  });

  it("keeps the pipeline's own tiles from a guest", async () => {
    renderWithProviders(<Stats />, "/stats");
    await screen.findByText(/in the archive/);
    for (const label of ["STT speed", "Queue depth", "Ingest lag", "Disk free"]) {
      expect(screen.queryByText(label)).not.toBeInTheDocument();
    }
    expect(screen.getByText("Calls today")).toBeInTheDocument();
  });

  it("shows them to an operator", async () => {
    await apiPost("/auth/login", { username: "alex", password: "hunter2" });
    renderWithProviders(<Stats />, "/stats");
    expect(await screen.findByText("Ingest lag")).toBeInTheDocument();
    expect(screen.getByText("Disk free")).toBeInTheDocument();
  });

  it("puts two tiles to a row on a phone", async () => {
    renderWithProviders(<Stats />, "/stats");
    const tile = await screen.findByText("Calls today");
    const grid = tile.closest("dl")?.parentElement?.parentElement as HTMLElement;
    expect(grid).toHaveClass("grid-cols-2");
  });
});

describe("#1/#4 Live on a phone", () => {
  it("lists the feed as call cards, transcript included", async () => {
    window.innerWidth = 390;
    renderWithProviders(<Live />, "/live?category=all");
    const list = await screen.findByRole("list", { name: "Live calls" });
    await waitFor(() => expect(within(list).getAllByRole("listitem").length).toBeGreaterThan(0));
    // Each card carries its play mark and its two-line transcript.
    expect(list.querySelector("[data-play-state]")).not.toBeNull();
    expect(list.querySelector(".line-clamp-2")).not.toBeNull();
  });

  it("folds Who's active on a phone and opens it on a tap", async () => {
    window.innerWidth = 390;
    const user = userEvent.setup();
    renderWithProviders(<Live />, "/live");
    const toggle = await screen.findByRole("button", { name: /Who's active/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent(/\(\d+ radios?\)/);
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
  });

  it("starts Who's active open on a desk", async () => {
    renderWithProviders(<Live />, "/live");
    expect(await screen.findByRole("button", { name: /Who's active/ })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
  });

  it("ranks the busiest channels by the last hour, all time breaking ties", () => {
    const tg = (tgid: number, call_count: number, category = "fire") => ({ tgid, call_count, category });
    const ranked = rankBusiest(
      [tg(1, 9000), tg(2, 10), tg(3, 500), tg(4, 20, "transit")],
      [],
      new Map([
        [2, 40],
        [3, 40],
      ]),
    );
    expect(ranked.map((t) => t.tgid)).toEqual([3, 2, 1, 4]);
    expect(rankBusiest([tg(1, 1), tg(4, 2, "transit")], ["fire"], new Map()).map((t) => t.tgid)).toEqual([1]);
  });
});

describe("#9 the header's live pill on a phone", () => {
  function Streaming() {
    useLiveFeed({}, true);
    return <p>streaming page</p>;
  }

  it("is a dot below md, its words kept for screen readers", async () => {
    renderWithProviders(
      <AppLayout>
        <Streaming />
      </AppLayout>,
      "/calls",
    );
    const banner = screen.getByRole("banner");
    const pill = await waitFor(() => {
      const found = banner.querySelector("[data-dot-on-phone]");
      expect(found).not.toBeNull();
      return found as HTMLElement;
    });
    const words = [...pill.querySelectorAll("span")].find((span) => span.textContent?.trim());
    expect(words).toHaveClass("max-md:sr-only");
  });
});

describe("#10/#11 Search", () => {
  it("shows a guest no save or feed buttons, only a line about signing in", async () => {
    renderWithProviders(<SearchPage />, "/search?q=fire");
    await screen.findByRole("heading", { name: "Search" });
    expect(screen.queryByRole("button", { name: /Save this search/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Feed/ })).not.toBeInTheDocument();
    expect(screen.getByText(/Sign in to save searches/)).toBeInTheDocument();
  });

  it("does not show a guest the published-feeds card", async () => {
    renderWithProviders(<SearchPage />, "/search");
    await screen.findByRole("heading", { name: "Search" });
    expect(screen.queryByRole("heading", { name: "Feeds" })).not.toBeInTheDocument();
  });

  it("keeps them for a signed-in user", async () => {
    await apiPost("/auth/login", { username: "alex", password: "hunter2" });
    renderWithProviders(<SearchPage />, "/search?q=fire");
    expect(await screen.findByRole("button", { name: /Save this search/ })).toBeInTheDocument();
    expect(screen.queryByText(/Sign in to save searches/)).not.toBeInTheDocument();
  });

  it("folds the syntax help into Search tips once there is a query", async () => {
    renderWithProviders(<SearchPage />, "/search?q=fire");
    const tips = (await screen.findByText("Search tips")).closest("details") as HTMLDetailsElement;
    expect(tips.open).toBe(false);
    expect(within(tips).getByText('"structure fire"')).toBeInTheDocument();
  });

  it("shows the syntax help open before the first query", async () => {
    renderWithProviders(<SearchPage />, "/search");
    await screen.findByRole("heading", { name: "Search" });
    expect(screen.queryByText("Search tips")).not.toBeInTheDocument();
    expect(screen.getByText('"structure fire"')).toBeVisible();
  });

  it("drops the header's search box on the Search page", async () => {
    renderWithProviders(
      <AppLayout>
        <p>page</p>
      </AppLayout>,
      "/search?q=fire",
    );
    expect(screen.queryByRole("search", { name: "Search transcripts" })).not.toBeInTheDocument();
    expect(screen.queryByRole("form", { name: "Search transcripts" })).not.toBeInTheDocument();
  });
});

describe("#13 the phone's Filters sheet", () => {
  afterEach(async () => {
    const { setMockDefaultListen } = await import("../api/mock");
    setMockDefaultListen(["law", "fire", "ems", "multi", "interop"]);
  });

  it("rises from the bottom, says the default range, and asks for words", async () => {
    const { setMockDefaultListen } = await import("../api/mock");
    setMockDefaultListen([]);
    window.innerWidth = 390;
    const user = userEvent.setup();
    renderWithProviders(<Calls />, "/calls");
    await user.click(await screen.findByRole("button", { name: /^Filters/ }));
    const sheet = await screen.findByRole("dialog", { name: "Filters" });
    expect(sheet).toHaveClass("bottom-0");
    // The rail fits inside the 85dvh sheet, so "Show results" stays pinned at its foot
    // (follow-up review #5): a flex column, no inner vh cap that outgrows it on iOS.
    expect(sheet).toHaveClass("flex", "flex-col", "max-h-[85dvh]", "overflow-hidden");
    const results = within(sheet).getByRole("button", { name: "Show results" });
    const rail = results.parentElement?.parentElement as HTMLElement;
    expect(rail).toHaveClass("min-h-0", "flex-1");
    expect(rail.className).not.toMatch(/\d+vh\]/);
    expect(within(sheet).getByText("Last 24 hours (default)")).toBeInTheDocument();
    expect(within(sheet).queryByText("No filters active")).not.toBeInTheDocument();
    expect(within(sheet).getByRole("searchbox", { name: /Search transcripts/ })).toHaveAttribute(
      "placeholder",
      "Words in the transcript",
    );
  });
});

describe("#15 Talkgroups on a phone", () => {
  it("makes the whole card the link", async () => {
    window.innerWidth = 390;
    renderWithProviders(<Talkgroups />, "/talkgroups");
    const list = await screen.findByRole("list", { name: "Talkgroups" });
    const link = within(list).getAllByRole("link")[0] as HTMLElement;
    // A stretched link: its hit area covers the card (`li` is the positioned box).
    expect(link).toHaveClass("after:absolute", "after:inset-0");
    expect(link.closest("li")).toHaveClass("relative");
  });

  it("does not repeat a service tag that only restates the category", async () => {
    window.innerWidth = 390;
    renderWithProviders(<Talkgroups />, "/talkgroups?category=transit");
    const list = await screen.findByRole("list", { name: "Talkgroups" });
    const transit = TALKGROUPS.find(
      (talkgroup) => talkgroup.category === "transit" && talkgroup.service_tag === "Transportation",
    ) as (typeof TALKGROUPS)[number];
    const card = within(list)
      .getAllByRole("link", { name: talkgroupLabel(transit) })[0]
      ?.closest("li");
    expect(within(card as HTMLElement).getAllByText("Transportation")).toHaveLength(1);
  });

  it("offers the category chips and a full-width search first", async () => {
    window.innerWidth = 390;
    const user = userEvent.setup();
    renderWithProviders(<Talkgroups />, "/talkgroups");
    const row = await screen.findByRole("group", { name: "Categories" });
    await user.click(within(row).getByRole("button", { name: "Fire" }));
    expect(within(row).getByRole("button", { name: "Fire" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("searchbox", { name: "Search talkgroups" })).toHaveClass("max-md:w-full");
  });
});

describe("#25 the ticker's nav item", () => {
  it("is named for what it is and says it opens a new tab", () => {
    renderWithProviders(
      <AppLayout>
        <p>page</p>
      </AppLayout>,
      "/calls",
    );
    const links = screen.getAllByRole("link", { name: /Transcript ticker\s*\(opens in a new tab\)/ });
    expect(links.length).toBeGreaterThan(0);
    expect(links[0]).toHaveAttribute("href", "/embed/transcripts");
  });
});

describe("#22 Help, for the listener", () => {
  const chips = async () =>
    within(await screen.findByRole("navigation", { name: "Help sections" }))
      .getAllByRole("link")
      .map((link) => link.textContent);

  it("leads with the listener's topics and keeps operator ones from a guest", async () => {
    renderWithProviders(<Help />, "/help");
    const names = await chips();
    expect(names.slice(0, 6)).toEqual(["Getting around", "Calls", "Player", "Live", "Search", "Feeds"]);
    for (const hidden of ["Admin", "Sites", "Systems", "Units and personnel", "Talkgroup fields"]) {
      expect(names).not.toContain(hidden);
    }
    expect(screen.queryByRole("heading", { name: "Talkgroup fields" })).not.toBeInTheDocument();
  });

  it("shows an operator every topic", async () => {
    await apiPost("/auth/login", { username: "alex", password: "hunter2" });
    renderWithProviders(<Help />, "/help");
    await waitFor(async () => expect(await chips()).toContain("Admin"));
    expect(await chips()).toContain("Talkgroup fields");
  });
});
