/**
 * A first tap that is also the pick.
 *
 * On the Calls page the first tap is usually a row, so the gesture primer (capture
 * phase, `unlock.ts`) and the row's own `select()` share one gesture. WebKit settles
 * the primer's `play()` *after* the call has started, and iOS will not let audio
 * unmute outside a gesture: a call that starts on the element the primer muted, or
 * that the primer's late settle pauses, plays in silence while the bar says it is
 * playing. Live was spared only because its first tap is the Live switch.
 */
import { act, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Call } from "../../api/types";
import { usePlayerStore } from "../../state/player";
import { renderWithProviders } from "../../test/render";
import { Player } from "./Player";
import { resetAudioUnlock } from "./unlock";

// The real source on the element, not mock mode's none, so the call can be told apart
// from the primer's silence.
vi.mock("../../api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/client")>()),
  isMockMode: () => false,
}));

const CALL = {
  id: 7,
  talkgroup_alias: "TG 7",
  duration_s: 4,
  started_at: "2027-01-15T08:00:00Z",
} as unknown as Call;

let starts: { src: string; muted: boolean }[];
let pauses: string[];
/** Settles the primer's silence when the test says so, as WebKit does: late. */
let settleSilence: () => void;

beforeEach(() => {
  starts = [];
  pauses = [];
  settleSilence = () => {};
  resetAudioUnlock();
  Object.defineProperty(HTMLMediaElement.prototype, "play", {
    configurable: true,
    writable: true,
    value: function play(this: HTMLMediaElement) {
      const src = this.getAttribute("src") ?? this.src ?? "";
      starts.push({ src, muted: this.muted });
      if (src.startsWith("data:")) {
        return new Promise<void>((resolve) => {
          settleSilence = resolve;
        });
      }
      return Promise.resolve();
    },
  });
  Object.defineProperty(HTMLMediaElement.prototype, "pause", {
    configurable: true,
    writable: true,
    value: function pause(this: HTMLMediaElement) {
      pauses.push(this.getAttribute("src") ?? "");
    },
  });
  Object.defineProperty(HTMLMediaElement.prototype, "load", {
    configurable: true,
    writable: true,
    value: () => {},
  });
});

afterEach(() => {
  resetAudioUnlock();
  usePlayerStore.getState().clear();
});

describe("a first tap that is also the pick (a Calls row)", () => {
  it("starts the call unmuted, and the primer's late settle leaves it alone", async () => {
    renderWithProviders(
      <>
        <button type="button" onClick={() => usePlayerStore.getState().select(CALL)}>
          Row
        </button>
        <Player />
      </>,
      "/calls",
    );

    await userEvent.click(screen.getByRole("button", { name: "Row" }));
    await act(async () => {});
    await act(async () => settleSilence());

    const call = starts.filter((start) => start.src.includes("/calls/7/audio"));
    expect(call.length).toBeGreaterThan(0);
    expect(call.every((start) => !start.muted)).toBe(true);
    expect(pauses.filter((src) => src.includes("/calls/7/audio"))).toEqual([]);
    const element = document.querySelector("audio");
    expect(element?.muted).toBe(false);
    expect(element?.getAttribute("src")).toContain("/calls/7/audio");
  });
});
