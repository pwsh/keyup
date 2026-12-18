/** Review 2026-12-09 #12: the order of the search results, chosen by the reader and kept in the URL. */
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as client from "../api/client";
import type { SearchResponse } from "../api/types";
import { renderWithProviders } from "../test/render";
import { SearchPage } from "./SearchPage";

const realGet = client.apiGet;
let search = "";
function LocationProbe() {
  search = useLocation().search;
  return null;
}
const render = (route: string) =>
  renderWithProviders(
    <>
      <SearchPage />
      <LocationProbe />
    </>,
    route,
  );

beforeEach(() => {
  vi.spyOn(client, "apiGet").mockImplementation(async (path, params, signal) => {
    const body = await realGet(path, params, signal);
    // Enough left for a second page, so the next request says how it pages.
    if (path !== "/search" || params?.cursor || params?.page) return body as never;
    const first = body as SearchResponse;
    return {
      ...first,
      items: first.items.slice(0, 5),
      page_size: 5,
      total: 500,
      next_cursor: params?.order ? "CURSOR" : null,
    } as never;
  });
});
afterEach(() => vi.restoreAllMocks());

const asked = (path: string) =>
  vi
    .mocked(client.apiGet)
    .mock.calls.filter(([called]) => called === path)
    .map(([, params]) => params as Record<string, unknown>);

describe("the search order", () => {
  it("is best match until the reader picks, and the plain URL says nothing", async () => {
    render("/search?q=fire");
    expect(await screen.findByRole("combobox", { name: "Order of the results" })).toHaveTextContent(
      "Best match",
    );
    expect(asked("/search")[0]).not.toHaveProperty("order");
    expect(search).toBe("?q=fire");
  });

  it("is changed from the keyboard, kept in the URL and sent to the API", async () => {
    const user = userEvent.setup();
    render("/search?q=fire");
    const control = await screen.findByRole("combobox", { name: "Order of the results" });
    control.focus();
    await user.keyboard("{Enter}");
    expect((await screen.findAllByRole("option")).map((option) => option.textContent)).toEqual([
      "Best match",
      "Newest first",
      "Oldest first",
    ]);
    await user.keyboard("{ArrowDown}{Enter}");
    expect(search).toBe("?q=fire&order=newest");
    await waitFor(() => expect(asked("/search").some((params) => params.order === "newest")).toBe(true));
    // Still there to change again, and the focus has not been thrown away.
    expect(screen.getByRole("combobox", { name: "Order of the results" })).toHaveFocus();
    // Not a filter: the counts are the same set's, so they are not asked for again.
    for (const params of asked("/calls/facets")) expect(params).not.toHaveProperty("order");
  });

  it("is read from a link, and continues by cursor", async () => {
    render("/search?q=fire&order=oldest");
    expect(await screen.findByRole("combobox", { name: "Order of the results" })).toHaveTextContent(
      "Oldest first",
    );
    expect(asked("/search")[0]).toMatchObject({ order: "oldest" });
    await waitFor(() =>
      expect(asked("/search").find((params) => params.cursor)).toMatchObject({
        order: "oldest",
        cursor: "CURSOR",
      }),
    );
  });

  it("can still be changed when that order took too long, and says why", async () => {
    const user = userEvent.setup();
    const get = vi.mocked(client.apiGet).getMockImplementation();
    const why = "This search took too long in time order. Pick a shorter date range.";
    vi.mocked(client.apiGet).mockImplementation((path, params, signal) =>
      path === "/search" && params?.order
        ? Promise.reject(new client.ApiError("422 Unprocessable Entity", 422, "/api/search", why))
        : (get?.(path, params, signal) as never),
    );
    render("/search?q=fire&order=newest");
    expect(await screen.findByText(why)).toBeInTheDocument();
    await user.click(screen.getByRole("combobox", { name: "Order of the results" }));
    await user.click(await screen.findByRole("option", { name: "Best match" }));
    expect(await screen.findByText("matching calls", { exact: false })).toBeInTheDocument();
    expect(search).toBe("?q=fire");
  });

  it("falls back to best match for a word it does not know", async () => {
    render("/search?q=fire&order=loudest");
    expect(await screen.findByRole("combobox", { name: "Order of the results" })).toHaveTextContent(
      "Best match",
    );
    expect(asked("/search")[0]).not.toHaveProperty("order");
  });
});
