/** Review 2026-12-09 #6/#7/#8/#25: one call card, with a play mark, on Calls and Live. */
import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CALLS } from "../../api/mock/dataset";
import { toCall } from "../../api/mock/filter";
import type { Call } from "../../api/types";
import { setSiteZone } from "../../lib/siteTime";
import { renderWithProviders } from "../../test/render";
import { CallCards } from "./CallsTable";

const base = toCall(CALLS[0] as (typeof CALLS)[number]);
const call = (overrides: Partial<Call>): Call => ({ ...base, id: 910_001, ...overrides });

const cardButton = () =>
  within(screen.getByRole("list", { name: "Calls" })).getAllByRole("button")[0] as HTMLElement;

describe("the call card", () => {
  it("leads with a 44 px play mark", () => {
    renderWithProviders(<CallCards calls={[call({})]} selectedId={null} onSelect={vi.fn()} />);
    const glyph = cardButton().querySelector("[data-play-state]") as HTMLElement;
    expect(glyph).toHaveAttribute("data-play-state", "idle");
    expect(glyph).toHaveClass("size-11");
  });

  it("shows the on-air bars on the playing card and pauses it when tapped again", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    const onTogglePlay = vi.fn();
    const one = call({ id: 910_002 });
    renderWithProviders(
      <CallCards
        calls={[one]}
        selectedId={one.id}
        playingId={one.id}
        onSelect={onSelect}
        onTogglePlay={onTogglePlay}
      />,
    );
    expect(cardButton().querySelector("[data-play-state]")).toHaveAttribute("data-play-state", "playing");
    expect(cardButton()).toHaveAttribute("aria-pressed", "true");
    await user.click(cardButton());
    expect(onTogglePlay).toHaveBeenCalledTimes(1);
    expect(onSelect).not.toHaveBeenCalled();
  });

  it("plays a card that is not loaded", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    const onTogglePlay = vi.fn();
    const one = call({ id: 910_003 });
    renderWithProviders(
      <CallCards calls={[one]} selectedId={null} onSelect={onSelect} onTogglePlay={onTogglePlay} />,
    );
    expect(cardButton()).toHaveAttribute("aria-pressed", "false");
    await user.click(cardButton());
    expect(onSelect).toHaveBeenCalledWith(one);
    expect(onTogglePlay).not.toHaveBeenCalled();
  });

  it("opens the detail page from a 44 px chevron, not an external-link icon (#7)", () => {
    renderWithProviders(<CallCards calls={[call({})]} selectedId={null} onSelect={vi.fn()} />);
    const link = screen.getByRole("link", { name: /Open the detail page/ });
    expect(link).toHaveClass("size-11");
    expect(link.querySelector(".lucide-chevron-right")).not.toBeNull();
    expect(link.querySelector(".lucide-external-link")).toBeNull();
  });

  it("drops today's date from the time (#8)", () => {
    const now = new Date();
    now.setHours(9, 4, 5, 0);
    renderWithProviders(
      <CallCards calls={[call({ started_at: now.toISOString() })]} selectedId={null} onSelect={vi.fn()} />,
    );
    const time = cardButton().querySelector("time") as HTMLElement;
    expect(time).toHaveTextContent(/^09:04:05$/);
    expect(time).toHaveAttribute("dateTime", now.toISOString());
  });

  it('says "Unknown radio" rather than "unresolved" (#25)', () => {
    renderWithProviders(
      <CallCards calls={[call({ radio_label: null })]} selectedId={null} onSelect={vi.fn()} />,
    );
    expect(screen.getByText("Unknown radio")).toBeInTheDocument();
    expect(screen.queryByText("unresolved")).not.toBeInTheDocument();
  });

  it("marks a superseded copy", () => {
    const one = call({ id: 910_004 });
    renderWithProviders(
      <CallCards calls={[one]} selectedId={null} supersededIds={new Set([one.id])} onSelect={vi.fn()} />,
    );
    expect(screen.getByText("superseded")).toBeInTheDocument();
    expect(document.querySelector(".key-edge")).toHaveAttribute("data-superseded", "true");
  });
});

describe("a card left on screen over midnight", () => {
  afterEach(() => vi.useRealTimers());

  it("gains its date, though the card itself did not change", () => {
    vi.useFakeTimers();
    setSiteZone("America/Menominee");
    vi.setSystemTime(new Date("2026-12-19T05:59:00Z"));
    renderWithProviders(
      <CallCards
        calls={[call({ started_at: "2026-12-19T05:58:10Z" })]}
        selectedId={null}
        onSelect={vi.fn()}
      />,
    );
    const time = cardButton().querySelector("time") as HTMLElement;
    expect(time).toHaveTextContent(/^23:58:10$/);
    act(() => void vi.advanceTimersByTime(90_000));
    expect(time).toHaveTextContent(/^Dec 18, 23:58$/);
  });
});
