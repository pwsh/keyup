/**
 * Alias provenance (P1) on the Radios page and the radio's page: the source badge, the
 * Alias card with its candidates and "Use this" — for a signed-in operator only. A guest is
 * never sent provenance (the mock strips it as the API does), so neither appears for one.
 */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiPost } from "../api/client";
import { RADIOS } from "../api/mock/dataset";
import { renderWithProviders } from "../test/render";
import { RadioDetail } from "./RadioDetail";
import { Radios } from "./Radios";

vi.mock("../lib/useMediaQuery", () => ({
  useMediaQuery: (query: string) => {
    const min = /\(min-width:\s*(\d+)px\)/.exec(query);
    return min ? window.innerWidth >= Number(min[1]) : false;
  },
}));

const signIn = () => apiPost("/auth/login", { username: "alex", password: "hunter2" });
const named = RADIOS.find(
  (radio) => radio.alias && radio.alias_source === "recorder",
) as (typeof RADIOS)[number];

describe("alias provenance", () => {
  it("shows a guest no source badge and no Alias card", async () => {
    renderWithProviders(<Radios />, "/radios");
    await screen.findByRole("table");
    expect(screen.queryByText("recorder")).not.toBeInTheDocument();

    renderWithProviders(<RadioDetail />, `/radios/${named.id}`, "/radios/:id");
    await screen.findByRole("heading", { level: 1 });
    expect(screen.queryByRole("heading", { name: "Alias" })).not.toBeInTheDocument();
  });

  it("badges each alias with its source for an operator", async () => {
    await signIn();
    renderWithProviders(<Radios />, "/radios");
    await screen.findByRole("table");
    expect((await screen.findAllByText("recorder")).length).toBeGreaterThan(0);
  });

  it("lists the proposed aliases and makes one manual with Use this", async () => {
    await signIn();
    renderWithProviders(<RadioDetail />, `/radios/${named.id}`, "/radios/:id");
    const heading = await screen.findByRole("heading", { name: "Alias" });
    const card = heading.closest("section") as HTMLElement;
    const list = await within(card).findByRole("list", { name: "Proposed aliases" });
    expect(within(list).getByText(named.alias as string)).toBeInTheDocument();
    fireEvent.click(within(list).getByRole("button", { name: /^Use .* as the alias$/ }));
    await waitFor(() => expect(within(card).getAllByText("manual").length).toBeGreaterThan(0));
  });
});
