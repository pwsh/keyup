/**
 * Normalize on an iPhone: "the bar says playing, and there is no sound".
 *
 * Normalize is on by default, and it routes the one `<audio>` element through a Web
 * Audio graph. From then on the element's sound only reaches the speaker while the
 * graph's `AudioContext` is `running`. WebKit keeps a context that was created outside a
 * user gesture `suspended`, refuses `resume()` outside a gesture, and moves a running
 * context to `interrupted` when the screen locks, another app takes the audio session
 * or the tab is backgrounded. The element meanwhile plays on: the playhead moves, the
 * bar shows Pause, and nothing comes out.
 *
 * The player used to build the context on page load (no gesture) and resume it from
 * React effects (after the gesture had ended), and only ever tried to resume a
 * `suspended` context, never an `interrupted` one.
 *
 * The fake below models that WebKit policy: a context starts running only when it is
 * created or resumed inside a tap.
 */
import { act, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { Call } from "../../api/types";
import { usePlayerStore } from "../../state/player";
import { renderWithProviders } from "../../test/render";
import { resetAudioGraph } from "./normalize";
import { Player } from "./Player";
import { resetAudioUnlock } from "./unlock";

const CALL = (id: number): Call =>
  ({
    id,
    talkgroup_alias: `TG ${id}`,
    duration_s: 4,
    started_at: new Date(1_800_000_000_000 + id * 1_000).toISOString(),
    transcript_status: "done",
    transcript_quality: "good",
  }) as unknown as Call;

let insideGesture = false;

type State = "running" | "suspended" | "interrupted" | "closed";

interface WebKitContext {
  state: State;
}

const contexts: WebKitContext[] = [];

function node() {
  return { connect: () => {}, disconnect: () => {} };
}

function audioParam() {
  return { value: 0, setValueAtTime: () => {}, cancelScheduledValues: () => {} };
}

function installWebKitAudio(): void {
  (globalThis as { AudioContext?: unknown }).AudioContext = function WebKitAudioContext() {
    const context = {
      state: (insideGesture ? "running" : "suspended") as State,
      currentTime: 0,
      destination: node(),
      createMediaElementSource: () => node(),
      createDynamicsCompressor: () => ({
        ...node(),
        threshold: audioParam(),
        knee: audioParam(),
        ratio: audioParam(),
        attack: audioParam(),
        release: audioParam(),
      }),
      createGain: () => ({ ...node(), gain: audioParam() }),
      resume: () => {
        if (insideGesture && context.state !== "closed") context.state = "running";
        return Promise.resolve();
      },
      suspend: () => {
        context.state = "suspended";
        return Promise.resolve();
      },
    };
    contexts.push(context);
    return context;
  } as unknown as typeof AudioContext;
}

async function tap(element: Element): Promise<void> {
  insideGesture = true;
  await userEvent.click(element);
  insideGesture = false;
}

const latest = () => contexts[contexts.length - 1] as WebKitContext;

beforeEach(() => {
  insideGesture = false;
  contexts.length = 0;
  resetAudioGraph();
  resetAudioUnlock();
  localStorage.clear();
  usePlayerStore.setState({ normalize: true, current: null, playing: false });
  // The element itself is approved: this file is about the graph behind it.
  for (const [name, value] of [
    ["play", () => Promise.resolve()],
    ["pause", () => {}],
    ["load", () => {}],
  ] as const) {
    Object.defineProperty(HTMLMediaElement.prototype, name, {
      configurable: true,
      writable: true,
      value,
    });
  }
  installWebKitAudio();
});

afterEach(() => {
  (globalThis as { AudioContext?: unknown }).AudioContext = undefined;
  resetAudioGraph();
  resetAudioUnlock();
  localStorage.clear();
  usePlayerStore.setState({ normalize: true, current: null, playing: false });
});

describe("Normalize on WebKit", () => {
  it("builds nothing on load: a context made outside a tap would stay suspended", async () => {
    usePlayerStore.getState().select(CALL(1), { play: false });
    renderWithProviders(<Player />, "/calls");
    await act(async () => {});
    expect(contexts).toHaveLength(0);
  });

  it("builds and starts the context inside the first tap, so the call is heard", async () => {
    usePlayerStore.getState().select(CALL(1), { play: false });
    renderWithProviders(<Player />, "/calls");
    await act(async () => {});

    await tap(screen.getByRole("button", { name: "Play" }));
    await act(async () => {});

    expect(contexts).toHaveLength(1);
    expect(latest().state).toBe("running");
  });

  it("wakes an interrupted context (screen lock, app switch) on the next tap anywhere", async () => {
    usePlayerStore.getState().select(CALL(1), { play: false });
    renderWithProviders(<Player />, "/calls");
    await tap(screen.getByRole("button", { name: "Play" }));
    await act(async () => {});
    expect(latest().state).toBe("running");

    latest().state = "interrupted";
    await tap(document.body);

    expect(contexts).toHaveLength(1);
    expect(latest().state).toBe("running");
  });

  it("still wakes the context after Normalize is switched off without a reload", async () => {
    // Off is a bypass, not a teardown: the claimed element still only reaches the speaker
    // through the context, so an interrupted context is silence with Normalize off too.
    usePlayerStore.getState().select(CALL(1), { play: false });
    renderWithProviders(<Player />, "/calls");
    await tap(screen.getByRole("button", { name: "Play" }));
    await act(async () => {});
    act(() => usePlayerStore.getState().setNormalize(false));
    await act(async () => {});

    latest().state = "interrupted";
    await tap(document.body);

    expect(latest().state).toBe("running");
  });

  it("asks for a tap rather than playing silently when the context cannot run", async () => {
    usePlayerStore.getState().select(CALL(1), { play: false });
    renderWithProviders(<Player />, "/calls");
    await tap(screen.getByRole("button", { name: "Play" }));
    await act(async () => {});

    // The phone was locked; a call off the live feed starts with no gesture to wake it.
    latest().state = "interrupted";
    act(() => usePlayerStore.getState().select(CALL(2), { play: true }));
    await act(async () => {});

    const prompt = await screen.findByRole("button", { name: /Tap to enable audio/ });
    await tap(prompt);
    await act(async () => {});

    expect(latest().state).toBe("running");
    expect(usePlayerStore.getState().playing).toBe(true);
    expect(screen.queryByRole("button", { name: /Tap to enable audio/ })).toBeNull();
  });
});

describe("Normalize on iOS", () => {
  const realAgent = navigator.userAgent;
  const setAgent = (agent: string) =>
    Object.defineProperty(navigator, "userAgent", { configurable: true, get: () => agent });
  afterEach(() => setAgent(realAgent));

  it("never claims the element on an iPhone, whose source node is fed only silence", async () => {
    // Measured on iOS 18 Safari with ?audiodebug=1: element playing, context running,
    // RMS into the MediaElementAudioSourceNode -inf for the 8 kHz call MP3s. A claimed
    // element cannot be handed back, so the only safe course is never to claim it there.
    setAgent(
      "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/27.2 Mobile/15E148 Safari/604.1",
    );
    usePlayerStore.getState().select(CALL(1), { play: false });
    renderWithProviders(<Player />, "/calls");
    await tap(screen.getByRole("button", { name: "Play" }));
    await act(async () => {});

    expect(contexts).toHaveLength(0);
    await userEvent.click(screen.getByRole("button", { name: "Player settings" }));
    expect(await screen.findByRole("switch", { name: /Normalize/ })).toBeDisabled();
  });

  it("treats an iPad that reports itself as a Mac the same way", async () => {
    setAgent(
      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15",
    );
    Object.defineProperty(navigator, "maxTouchPoints", { configurable: true, get: () => 5 });
    try {
      usePlayerStore.getState().select(CALL(1), { play: false });
      renderWithProviders(<Player />, "/calls");
      await tap(screen.getByRole("button", { name: "Play" }));
      await act(async () => {});
      expect(contexts).toHaveLength(0);
    } finally {
      Object.defineProperty(navigator, "maxTouchPoints", { configurable: true, get: () => 0 });
    }
  });
});
