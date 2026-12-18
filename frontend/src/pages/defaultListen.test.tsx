/**
 * Live and Calls open on the deployment's default listen (`default_listen_categories`,
 * read from `/auth/me`): the backfill, the list and the live feed all ask for those
 * categories until the reader widens to `category=all`. Generic categories only.
 */
import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CallFilterParams } from "../api/types";
import { AppLayout } from "../components/layout/AppLayout";
import { formatCallTime } from "../lib/format";
import { renderWithProviders } from "../test/render";
import { Calls } from "./Calls";
import { Live } from "./Live";

/** Every filter object a live feed was opened with, newest last. */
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

const DEFAULT = ["law", "fire", "ems", "multi", "interop"];

/** The current URL's query, for asserting what the controls wrote. */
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

afterEach(async () => {
  const { setMockDefaultListen } = await import("../api/mock");
  setMockDefaultListen(DEFAULT);
  localStorage.clear();
});

describe("Live", () => {
  it("asks the live feed for the default categories when the URL names none", async () => {
    renderWithProviders(<Live />, "/live");
    await screen.findByRole("heading", { name: "Live" });
    await waitFor(() => expect(lastFeed()?.category).toEqual(DEFAULT));
  });

  it("asks for every category under category=all", async () => {
    renderWithProviders(<Live />, "/live?category=all");
    await screen.findByRole("heading", { name: "Live" });
    await waitFor(() => expect(feedParams.length).toBeGreaterThan(0));
    expect(lastFeed()?.category).toBeUndefined();
  });

  it("follows the deployment's setting", async () => {
    const { setMockDefaultListen } = await import("../api/mock");
    setMockDefaultListen(["fire"]);
    renderWithProviders(<Live />, "/live");
    await waitFor(() => expect(lastFeed()?.category).toEqual(["fire"]));
  });

  it("shows the default listen as an active chip that widens to every category", async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <>
        <Live />
        <LocationProbe />
      </>,
      "/live",
    );
    const chip = await screen.findByRole("button", { name: /Default listen/ });
    expect(chip).toHaveAttribute("aria-pressed", "true");
    await user.click(chip);
    expect(search).toBe("?category=all");
    await waitFor(() => expect(lastFeed()?.category).toBeUndefined());
    await user.click(screen.getByRole("button", { name: /Default listen/ }));
    expect(search).toBe("");
  });
});

describe("Calls", () => {
  it("opens on the default categories and says so in the rail", async () => {
    renderWithProviders(<Calls />, "/calls");
    await waitFor(() => expect(lastFeed()?.category).toEqual(DEFAULT));
    expect(await screen.findByText(/Default listen:/)).toBeInTheDocument();
  });

  it("the rail's All categories writes category=all, and reset returns to the default", async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <>
        <Calls />
        <LocationProbe />
      </>,
      "/calls",
    );
    await user.click(await screen.findByRole("button", { name: "All categories" }));
    expect(search).toBe("?category=all");
    await waitFor(() => expect(lastFeed()?.category).toBeUndefined());
    const [reset] = screen.getAllByRole("button", { name: "Clear every filter" });
    await act(async () => {
      await user.click(reset as HTMLElement);
    });
    expect(search).toBe("");
    await waitFor(() => expect(lastFeed()?.category).toEqual(DEFAULT));
  });

  it("offers no default-listen control when the deployment has none", async () => {
    const { setMockDefaultListen } = await import("../api/mock");
    setMockDefaultListen([]);
    renderWithProviders(<Calls />, "/calls");
    await waitFor(() => expect(lastFeed()?.category).toBeUndefined());
    expect(screen.queryByText(/Default listen:/)).not.toBeInTheDocument();
  });
});

describe("the site's clock", () => {
  it("is taken from /auth/me, and the page is drawn again on it", async () => {
    renderWithProviders(
      <AppLayout>
        <SiteTime />
      </AppLayout>,
      "/calls",
    );
    // The mock site is in America/Denver, seven hours behind UTC in December.
    expect(await screen.findByText("Dec 18, 22:30:00")).toBeInTheDocument();
  });
});

function SiteTime() {
  return <p>{formatCallTime("2026-12-19T05:30:00Z")}</p>;
}
