/**
 * Where a radio was heard (P5): the radio page's "Where heard" card, the Sites page's
 * "Roamers" card and the Radios page's "Last site" column — for a signed-in operator only.
 * A guest is never sent any of it (the mock answers 401 and strips the columns, as the API
 * does), so none of it renders for one.
 */
import { screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiPost } from "../api/client";
import { RADIOS } from "../api/mock/dataset";
import { renderWithProviders } from "../test/render";
import { RadioDetail } from "./RadioDetail";
import { Radios } from "./Radios";
import { Sites } from "./Sites";

vi.mock("../lib/useMediaQuery", () => ({
  useMediaQuery: (query: string) => {
    const min = /\(min-width:\s*(\d+)px\)/.exec(query);
    return min ? window.innerWidth >= Number(min[1]) : false;
  },
}));

const signIn = () => apiPost("/auth/login", { username: "alex", password: "hunter2" });
// Every fifth radio carries an external list's report in the mock; this one is also placed.
const reported = RADIOS.find(
  (radio) => radio.id % 5 === 0 && radio.last_site_id !== null,
) as (typeof RADIOS)[number];

describe("where a radio was heard", () => {
  it("shows a guest no Where heard card, no Roamers card and no Last site column", async () => {
    renderWithProviders(<RadioDetail />, `/radios/${reported.id}`, "/radios/:id");
    await screen.findByRole("heading", { level: 1 });
    expect(screen.queryByRole("heading", { name: "Where heard" })).not.toBeInTheDocument();

    renderWithProviders(<Radios />, "/radios");
    await screen.findByRole("table");
    expect(screen.queryByText("Last site")).not.toBeInTheDocument();

    renderWithProviders(<Sites />, "/sites");
    await screen.findByRole("heading", { name: "Tower sites" });
    expect(screen.queryByRole("heading", { name: "Roamers" })).not.toBeInTheDocument();
  });

  it("lists heard sites and labels an external list's report as not heard here", async () => {
    await signIn();
    renderWithProviders(<RadioDetail />, `/radios/${reported.id}`, "/radios/:id");
    const heading = await screen.findByRole("heading", { name: "Where heard" });
    const card = heading.closest("section") as HTMLElement;
    const list = await within(card).findByRole("list", { name: "Sites this radio was heard at" });
    expect(within(list).getByText("call")).toBeInTheDocument();
    expect(within(list).getByText("control channel")).toBeInTheDocument();
    expect(within(list).getByText("external list")).toBeInTheDocument();
    expect(within(list).getByText("Example Site 7")).toBeInTheDocument();
    expect(
      within(list).getByText(
        /Reported by an external list \(not heard here\) — external monitor \(example\)/,
      ),
    ).toBeInTheDocument();
  });

  it("gives an operator the Last site column and the Roamers card", async () => {
    await signIn();
    renderWithProviders(<Radios />, "/radios");
    await screen.findByRole("table");
    expect(await screen.findByText("Last site")).toBeInTheDocument();

    renderWithProviders(<Sites />, "/sites");
    // The Sites page loads several queries before the card renders; under a loaded CI
    // container that took longer than findBy's 1 s default (2026-11-24 clean build).
    const heading = await screen.findByRole("heading", { name: "Roamers" }, { timeout: 5000 });
    const card = heading.closest("section") as HTMLElement;
    expect(await within(card).findByText(/radios heard in the last 30 days/)).toBeInTheDocument();
  }, 15000);
});
