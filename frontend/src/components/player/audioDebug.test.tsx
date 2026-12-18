import { screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { Call } from "../../api/types";
import { usePlayerStore } from "../../state/player";
import { renderWithProviders } from "../../test/render";
import { Player } from "./Player";

const CALL = { id: 1, talkgroup_alias: "TG 1", duration_s: 4 } as unknown as Call;

afterEach(() => {
  localStorage.clear();
  window.history.replaceState(null, "", "/");
});

describe("the audio diagnostic readout", () => {
  it("is absent unless asked for", () => {
    usePlayerStore.getState().select(CALL, { play: false });
    renderWithProviders(<Player />, "/calls");
    expect(screen.queryByTestId("audio-debug")).toBeNull();
  });

  it("shows the element and graph state with ?audiodebug=1, and never throws without Web Audio", () => {
    window.history.replaceState(null, "", "/calls?audiodebug=1");
    usePlayerStore.getState().select(CALL, { play: false });
    renderWithProviders(<Player />, "/calls");
    const readout = screen.getByTestId("audio-debug");
    expect(readout.textContent).toContain("claimed=false");
  });
});
