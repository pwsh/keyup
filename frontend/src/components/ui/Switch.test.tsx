/** Review of fix/frontend-review, #1: switch hit areas must not overlap their neighbours. */
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { renderWithProviders } from "../../test/render";
import { Switch } from "./Switch";

describe("Switch", () => {
  it("does not reach past its own row with an overflowing hit area", () => {
    renderWithProviders(<Switch checked={false} onCheckedChange={vi.fn()} label="Emergency" tip="tip" />);
    const track = screen.getByRole("switch", { name: "Emergency" });
    expect(track.className).not.toMatch(/before:/);
    // The 44 px target is the row itself, on a phone.
    expect(track.parentElement).toHaveClass("max-md:min-h-11");
  });

  it("flips when its words are tapped", async () => {
    const onChange = vi.fn();
    renderWithProviders(<Switch checked={false} onCheckedChange={onChange} label="Emergency" tip="tip" />);
    await userEvent.click(screen.getByText("Emergency"));
    expect(onChange).toHaveBeenCalledWith(true);
  });
});
