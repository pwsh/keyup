/**
 * Scanner mode across pages: the Live page feeds it while open, the app root after that.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetLiveTransport } from "../../api/live";
import type { Call } from "../../api/types";
import { Live } from "../../pages/Live";
import { resetPlayer, usePlayerStore } from "../../state/player";
import { TooltipProvider } from "../ui/Tooltip";
import { Player } from "./Player";
import { ScannerFeed } from "./scannerFeed";

vi.mock("../../api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/client")>()),
  isMockMode: () => false,
}));

class StubSocket {
  static open: StubSocket[] = [];
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((message: { data: string }) => void) | null = null;
  readyState = 0;
  constructor(readonly url: string) {
    StubSocket.open.push(this);
  }
  send(text: string): void {
    this.sent.push(text);
  }
  close(): void {
    this.readyState = 3;
    StubSocket.open = StubSocket.open.filter((socket) => socket !== this);
  }
  connect(): void {
    this.readyState = 1;
    this.onopen?.();
  }
  emit(...frames: unknown[]): void {
    for (const frame of frames) this.onmessage?.({ data: JSON.stringify(frame) });
  }
}

const CALL = (id: number, extra: object = {}): Call =>
  ({
    id,
    talkgroup_id: 1,
    talkgroup_alias: `Dispatch ${id}`,
    duration_s: 4,
    started_at: new Date(1_900_000_000_000 + id * 1_000).toISOString(),
    transcript_status: "done",
    transcript_quality: "good",
    audio_state: "present",
    ingest_priority: "live",
    ...extra,
  }) as unknown as Call;

const store = () => usePlayerStore.getState();
const waiting = () => store().waiting.map((entry) => entry.call.id);
let play: () => Promise<void>;

beforeEach(() => {
  resetPlayer();
  resetLiveTransport();
  StubSocket.open = [];
  play = () => Promise.resolve();
  vi.stubGlobal("WebSocket", StubSocket);
  Object.defineProperty(HTMLMediaElement.prototype, "play", {
    configurable: true,
    writable: true,
    value: () => play(),
  });
  Object.defineProperty(HTMLMediaElement.prototype, "pause", {
    configurable: true,
    writable: true,
    value: () => {},
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
  resetPlayer();
});

function App({ page }: { page: "live" | "other" }) {
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/live?talkgroup=42"]}>
        <TooltipProvider>
          {page === "live" ? <Live /> : null}
          <Player />
          <ScannerFeed />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}
let client: QueryClient;

async function mount(page: "live" | "other") {
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = render(<App page={page} />);
  await act(async () => {});
  return view;
}

const connect = () => act(() => StubSocket.open[0]?.connect());
const emit = (...frames: unknown[]) => act(() => StubSocket.open[0]?.emit(...frames));

describe("scanner mode's feed", () => {
  it("takes every call of a batch, in the order they came", async () => {
    await mount("live");
    act(() => {
      store().setAutoPlayNew(true);
      store().select(CALL(1));
    });
    connect();
    emit(...[2, 3, 4].map((id) => ({ type: "call.new", call: CALL(id) })));
    expect(waiting()).toEqual([2, 3, 4]);
  });

  it("carries on with the same filters when the Live page is left, on one connection", async () => {
    const view = await mount("live");
    act(() => {
      store().setAutoPlayNew(true);
      store().select(CALL(1));
    });
    connect();
    expect(StubSocket.open).toHaveLength(1);

    view.rerender(<App page="other" />);
    await act(async () => {});
    expect(StubSocket.open).toHaveLength(1);
    connect();
    const filter = JSON.parse(StubSocket.open[0]?.sent[0] ?? "{}") as Record<string, unknown>;
    expect(JSON.stringify(filter.talkgroup)).toContain("42");
    expect(filter.date_from).toBeUndefined();
    emit({ type: "call.new", call: CALL(5) });
    expect(waiting()).toEqual([5]);

    view.rerender(<App page="live" />);
    await act(async () => {});
    expect(StubSocket.open).toHaveLength(1);
  });

  it("forgets the calls waiting under the old filters when they change", async () => {
    const view = await mount("live");
    act(() => {
      store().setAutoPlayNew(true);
      store().select(CALL(1));
      store().liveArrived(CALL(2));
    });
    expect(waiting()).toEqual([2]);
    const category = view.getAllByRole("button", { name: /^All/ })[0] as HTMLElement;
    act(() => category.click());
    await act(async () => {});
    expect(waiting()).toEqual([]);
  });

  it("opens no connection of its own while auto-play is off", async () => {
    await mount("other");
    expect(StubSocket.open).toHaveLength(0);
    act(() => store().setAutoPlayNew(true));
    expect(StubSocket.open).toHaveLength(1);
  });

  it("does not play history: a backlog upload, or a transcript for an older call", async () => {
    await mount("other");
    act(() => {
      store().setAutoPlayNew(true);
      store().select(CALL(1));
    });
    connect();
    emit(
      { type: "call.new", call: CALL(5) },
      { type: "call.new", call: CALL(6, { ingest_priority: "backlog" }) },
      { type: "call.transcribed", call: CALL(3) },
      { type: "call.transcribed", call: CALL(7) },
    );
    expect(waiting()).toEqual([5, 7]);
  });

  it("moves on from a call that will not play", async () => {
    await mount("other");
    act(() => {
      store().setAutoPlayNew(true);
      store().select(CALL(1));
      store().liveArrived(CALL(2));
      usePlayerStore.setState((state) => ({
        waiting: state.waiting.map((entry) => ({ ...entry, at: 0 })),
      }));
    });
    await act(async () => {});
    play = () => Promise.reject(Object.assign(new Error("gone"), { name: "NotSupportedError" }));
    act(() => store().select(CALL(3)));
    play = () => Promise.resolve();
    await act(async () => {});
    expect(store().current?.id).toBe(2);
    expect(store().playing).toBe(true);
  });
});

describe("choosing another call while one is loading", () => {
  it("does not stop the new one when the browser aborts the old", async () => {
    await mount("other");
    let abort: (error: Error) => void = () => {};
    play = () => new Promise((_resolve, reject) => (abort = reject));
    act(() => store().select(CALL(1)));
    play = () => Promise.resolve();
    act(() => store().select(CALL(2)));
    abort(Object.assign(new Error("aborted"), { name: "AbortError" }));
    await act(async () => {});
    expect(store().current?.id).toBe(2);
    expect(store().playing).toBe(true);
  });
});
