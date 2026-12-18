/**
 * The rail's time-of-day window over midnight. The help always said "set the end earlier
 * than the start to cover an overnight window", and the sliders refused to.
 */
import { fireEvent, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import { type CallFilters, defaultFilters } from "../../state/filters";
import { renderWithProviders } from "../../test/render";
import { FilterRail } from "./FilterRail";

let current: CallFilters;
function Rail({ start }: { start: Partial<CallFilters> }) {
  const [filters, setFilters] = useState<CallFilters>({ ...defaultFilters(), ...start });
  current = filters;
  return (
    <FilterRail
      filters={filters}
      patch={(changes) => setFilters((held) => ({ ...held, ...changes }))}
      reset={() => {}}
      activeCount={0}
    />
  );
}
const slide = (name: string, value: number) =>
  fireEvent.change(screen.getByRole("slider", { name }), { target: { value: String(value) } });

describe("the time-of-day window", () => {
  it("can start in the evening and end the next morning", () => {
    renderWithProviders(<Rail start={{}} />);
    slide("Latest time of day", 2 * 60);
    expect(current).toMatchObject({ time_from: "00:00", time_to: "02:00" });
    slide("Earliest time of day", 22 * 60);
    expect(current).toMatchObject({ time_from: "22:00", time_to: "02:00" });
    expect(screen.getByText(/Overnight/)).toBeInTheDocument();
  });

  it("leaves the other end of an overnight link alone", () => {
    renderWithProviders(<Rail start={{ time_from: "22:00", time_to: "02:00" }} />);
    slide("Earliest time of day", 23 * 60);
    expect(current).toMatchObject({ time_from: "23:00", time_to: "02:00" });
    slide("Latest time of day", 3 * 60);
    expect(current).toMatchObject({ time_from: "23:00", time_to: "03:00" });
  });

  it("reaches midnight again after the end has been moved", () => {
    renderWithProviders(<Rail start={{ time_from: "18:00", time_to: "21:00" }} />);
    const end = screen.getByRole("slider", { name: "Latest time of day" });
    slide("Latest time of day", Number(end.getAttribute("max")));
    // Steps of 15 from 0 never land on 1439, so the top of the slider was 23:45.
    expect(Number(end.getAttribute("max")) % Number(end.getAttribute("step"))).toBe(0);
    expect(current).toMatchObject({ time_from: "18:00", time_to: "23:59" });
    expect(end).toHaveAttribute("aria-valuetext", "23:59");
  });
});
