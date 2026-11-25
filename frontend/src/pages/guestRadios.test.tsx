import { screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { setMockGuestRadioVisibility } from "../api/mock";
import { CALLS, RADIOS } from "../api/mock/dataset";
import type { Call } from "../api/types";
import { renderWithProviders } from "../test/render";
import { CallDetail } from "./CallDetail";
import { Calls } from "./Calls";
import { Privacy } from "./Privacy";

/**
 * `guest_radio_visibility` (P6) on the pages a guest reaches: no way into the radio
 * directory unless it is `public` to them, and no broken link in its place. The mock
 * archive serves the calls unredacted — the API does that part — so these are about the
 * links and controls only. Every test starts as a guest (src/test/setup.ts).
 */

const call = CALLS.find((entry) => entry.radio_id !== null && entry.radio_label) as Call;

/** A call whose radio the roster assigns to a unit — the identity line a guest keeps (P6b). */
const rostered = CALLS.find((entry) =>
  RADIOS.some((radio) => radio.id === entry.radio_id && radio.current_unit),
) as Call;
const rosterUnit = RADIOS.find((radio) => radio.id === rostered.radio_id)?.current_unit;

const radioLinks = () =>
  screen.queryAllByRole("link").filter((link) => (link.getAttribute("href") ?? "").startsWith("/radios"));

describe("a guest under on_air_only", () => {
  it("sees the call's radio as text, not as a link to its page", async () => {
    setMockGuestRadioVisibility("on_air_only");
    renderWithProviders(<CallDetail />, `/calls/${call.id}`, "/calls/:id");
    await screen.findByRole("heading", { level: 1 });
    await waitFor(() => expect(screen.getAllByText(call.radio_label as string).length).toBeGreaterThan(0));
    expect(radioLinks()).toHaveLength(0);
  });

  it("sees the roster's unit callsign and name for the call's radio", async () => {
    setMockGuestRadioVisibility("on_air_only");
    renderWithProviders(<CallDetail />, `/calls/${rostered.id}`, "/calls/:id");
    await screen.findByRole("heading", { level: 1 });
    const unit = rosterUnit as NonNullable<typeof rosterUnit>;
    // The identity line, "E1 — Engine 1 · J. Smith": from the call detail, not the radio page.
    const line = unit.name ? `${unit.callsign} — ${unit.name}` : unit.callsign;
    const escaped = line.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    expect((await screen.findAllByText(new RegExp(`^${escaped}( · |$)`))).length).toBeGreaterThan(0);
    expect(radioLinks()).toHaveLength(0);
  });

  it("is not offered the radio filter", async () => {
    setMockGuestRadioVisibility("on_air_only");
    renderWithProviders(<Calls />, "/calls");
    await screen.findByLabelText("Search transcripts, notes and aliases");
    await screen.findByRole("button", { name: /Talkgroups/ });
    expect(screen.queryByRole("button", { name: /^Radios/ })).not.toBeInTheDocument();
  });

  it("is told on the privacy page what the public sees", async () => {
    setMockGuestRadioVisibility("on_air_only");
    renderWithProviders(<Privacy />, "/privacy");
    expect(
      await screen.findByText(/unit callsign and personnel names this archive's roster/),
    ).toBeInTheDocument();
    expect(screen.getByText(/list of radios, and the names the operator or an import/)).toBeInTheDocument();
  });
});

describe("a guest under public", () => {
  it("keeps the link to the radio's page", async () => {
    renderWithProviders(<CallDetail />, `/calls/${call.id}`, "/calls/:id");
    await screen.findByRole("heading", { level: 1 });
    await waitFor(() => expect(radioLinks().length).toBeGreaterThan(0));
  });

  it("keeps the radio filter", async () => {
    renderWithProviders(<Calls />, "/calls");
    expect(await screen.findByRole("button", { name: /^Radios/ })).toBeInTheDocument();
  });
});
