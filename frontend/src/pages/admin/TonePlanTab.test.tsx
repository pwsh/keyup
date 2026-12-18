/**
 * Admin → Tone plan, the "Paged: …" chip and the page filters (docs/TONE_PAGES.md).
 * Fictional departments only — the mock plan's.
 */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import * as client from "../../api/client";
import { apiPost } from "../../api/client";
import type { CallPage } from "../../api/types";
import { PagedChip, pagedLabels, pagedTest } from "../../components/calls/PagedChip";
import { activeFilterCount, parseFilters, serializeFilters, toApiParams } from "../../state/filters";
import { renderWithProviders } from "../../test/render";
import { TonePlanTab, toneText } from "./TonePlanTab";

vi.mock("../../lib/useMediaQuery", () => ({ useMediaQuery: () => true }));

const signIn = () => apiPost("/auth/login", { username: "alex", password: "hunter2" });

const page = (overrides: Partial<CallPage>): CallPage => ({
  entry_id: 1,
  label: "Riverbend FD",
  role: "department",
  kind: "two_tone",
  start_s: 0.5,
  a_hz: 622,
  b_hz: 848,
  is_test: false,
  event_id: 10,
  ...overrides,
});

describe("toneText", () => {
  it("says which order the tones come in", () => {
    expect(toneText({ kind: "two_tone", a_hz: 620, b_hz: 850 })).toBe("620 → 850 Hz");
    expect(toneText({ kind: "warble", a_hz: 470, b_hz: 880 })).toBe("470 ⇄ 880 Hz");
    expect(toneText({ kind: "single", a_hz: 995, b_hz: null })).toBe("995 Hz");
  });
});

describe("the Paged chip", () => {
  it("names each department once, in order, and leaves unnamed pairs out", () => {
    const pages = [
      page({}),
      page({ entry_id: null, label: null, role: null, a_hz: 690, b_hz: 752 }),
      page({ entry_id: 2, label: "Station 7" }),
      page({}),
    ];
    expect(pagedLabels(pages)).toEqual(["Riverbend FD", "Station 7"]);
    renderWithProviders(<PagedChip pages={pages} />);
    const chip = screen.getByText(/Paged: Riverbend FD, Station 7/);
    expect(chip.closest("[title]")).toHaveAttribute("title", expect.stringContaining("unnamed 690/752 Hz"));
  });

  it("renders nothing for a call with no named page, and marks a test", () => {
    const { container } = renderWithProviders(<PagedChip pages={[page({ entry_id: null, label: null })]} />);
    expect(container).toBeEmptyDOMElement();
    expect(pagedTest([page({ is_test: true })])).toBe(true);
    expect(pagedTest([page({ is_test: true }), page({ label: "Station 7" })])).toBe(false);
  });
});

describe("the page filters", () => {
  it("round-trip through the URL and reach the API once", () => {
    const filters = parseFilters(new URLSearchParams("paged=true&paged_entry=3&paged_entry=4"));
    expect(filters.paged).toBe(true);
    expect(filters.paged_entry).toEqual([3, 4]);
    expect(serializeFilters(filters).toString()).toContain("paged_entry=3&paged_entry=4");
    // naming entries already means a recognised page: `paged` is not sent beside them
    const params = toApiParams(filters);
    expect(params.paged_entry).toEqual([3, 4]);
    expect(params.paged).toBeUndefined();
    expect(toApiParams({ ...filters, paged_entry: [] }).paged).toBe(true);
    expect(
      activeFilterCount(filters) - activeFilterCount({ ...filters, paged: false, paged_entry: [] }),
    ).toBe(1);
  });
});

describe("the tone plan tab", () => {
  it("lists the plan with its tones and counts, each entry linking to its calls", async () => {
    await signIn();
    renderWithProviders(<TonePlanTab />);
    const table = await screen.findByRole("table", { name: /Tone-plan entries/ });
    const row = within(table)
      .getByRole("rowheader", { name: /Riverbend FD/ })
      .closest("tr") as HTMLElement;
    expect(within(row).getByText("620 → 850 Hz")).toBeInTheDocument();
    expect(within(row).getByRole("link", { name: "Riverbend FD" })).toHaveAttribute(
      "href",
      "/calls?paged_entry=1&preset=7d&category=all",
    );
    expect(within(table).getByText("470 ⇄ 880 Hz")).toBeInTheDocument();
  });

  it("adds an entry from the form", async () => {
    await signIn();
    const post = vi.spyOn(client, "apiPost");
    renderWithProviders(<TonePlanTab />);
    await screen.findByRole("table", { name: /Tone-plan entries/ });
    const add = screen.getByRole("button", { name: /Add entry/ });
    expect(add).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox", { name: "Label" }), { target: { value: "Pine Grove FD" } });
    fireEvent.change(screen.getByRole("textbox", { name: "A tone (Hz)" }), { target: { value: "600" } });
    fireEvent.change(screen.getByRole("textbox", { name: "B tone (Hz)" }), { target: { value: "720" } });
    fireEvent.click(add);
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        "/tone-plan",
        expect.objectContaining({
          label: "Pine Grove FD",
          kind: "two_tone",
          a_hz: 600,
          b_hz: 720,
          tolerance_hz: 15,
        }),
      ),
    );
    expect(await screen.findByRole("rowheader", { name: /Pine Grove FD/ })).toBeInTheDocument();
    post.mockRestore();
  });

  it("offers a suggestion pre-filled from the transcripts and accepts it", async () => {
    await signIn();
    const post = vi.spyOn(client, "apiPost");
    renderWithProviders(<TonePlanTab />);
    const label = await screen.findByRole("textbox", { name: "Label for 690 → 752 Hz" });
    expect(label).toHaveValue("Lakeside Fire");
    expect(screen.getByText(/8 pages/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Accept/ }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/tone-plan/suggestions/accept", {
        label: "Lakeside Fire",
        a_hz: 690,
        b_hz: 752,
      }),
    );
    expect(await screen.findByRole("rowheader", { name: /Lakeside Fire/ })).toBeInTheDocument();
    post.mockRestore();
  });

  it("offers a talkgroup scope once a system is chosen, and saves it", async () => {
    await signIn();
    await client.apiPatch("/tone-plan/1", { system_id: 1, talkgroup_id: 1 });
    const patch = vi.spyOn(client, "apiPatch");
    renderWithProviders(<TonePlanTab />);
    await screen.findByRole("table", { name: /Tone-plan entries/ });
    // the add form has no system, so no talkgroup picker
    expect(screen.queryByRole("combobox", { name: "Talkgroup" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Edit Riverbend FD" }));
    // the edit form loads the scope the entry already has; the picker is there to change it
    expect(await screen.findByRole("combobox", { name: "Talkgroup" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Save/ }));
    await waitFor(() =>
      expect(patch).toHaveBeenLastCalledWith(
        "/tone-plan/1",
        expect.objectContaining({ system_id: 1, talkgroup_id: 1 }),
      ),
    );
    patch.mockRestore();
  });

  it("shows a reader the plan without the editing controls", async () => {
    renderWithProviders(<TonePlanTab isAdmin={false} />);
    await screen.findByRole("table", { name: /Tone-plan entries/ });
    expect(screen.queryByRole("button", { name: /Add entry/ })).not.toBeInTheDocument();
    expect(screen.queryByText("Suggested entries")).not.toBeInTheDocument();
  });
});
