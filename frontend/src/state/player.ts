/**
 * The audio player's state.
 *
 * The `<audio>` element itself lives in `components/player/Player.tsx`; this
 * store owns everything *around* it — which call is loaded, the queue the
 * previous/next buttons walk, and the toggles that make the player behave like a
 * scanner (continuous, auto-play-new, live, speed, normalize). Keeping it in a
 * store rather than in the Calls page means the player survives navigating to a call's
 * detail page and back, which is exactly what "keep listening while I read this"
 * requires.
 */
import { create } from "zustand";
import { type Call, type CallFilterParams, hasPlayableAudio } from "../api/types";

const STORAGE_KEY = "keyup-player";

export const MIN_SPEED = 1;
export const MAX_SPEED = 2;

/**
 * How long an arrival is held before scanner mode plays it. The server announces a call when
 * it is stored and has the leveled, tone-softened copy about a third of a second later
 * (95% within 0.9 s); playing at once fetched the raw recording, tones at full volume.
 */
export const AUTO_PLAY_HOLD_MS = 1_000;

/** How many calls scanner mode may fall behind before it drops the oldest. */
export const WAITING_CAP = 20;

/** How many handed-over calls are remembered, so that none plays twice. */
const HEARD_CAP = 1_000;

interface Waiting {
  call: Call;
  /** When it arrived, for `AUTO_PLAY_HOLD_MS`. */
  at: number;
}

interface Persisted {
  speed: number;
  volume: number;
  muted: boolean;
  continuous: boolean;
  autoPlayNew: boolean;
  /** Live loudness leveling through Web Audio; the files are never touched. */
  normalize: boolean;
  /**
   * Play the recorder's own file rather than the processed copy the server prefers.
   * Persisted, because somebody who wants the raw audio wants it for the whole session —
   * an operator checking what the processing did, or a listener who dislikes the gate.
   */
  rawAudio: boolean;
}

const DEFAULTS: Persisted = {
  speed: 1,
  volume: 1,
  muted: false,
  continuous: false,
  autoPlayNew: false,
  normalize: true,
  rawAudio: false,
};

function readPersisted(): Persisted {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return DEFAULTS;
    const parsed = JSON.parse(raw) as Partial<Persisted>;
    return {
      speed: clampSpeed(parsed.speed ?? DEFAULTS.speed),
      volume: Math.min(1, Math.max(0, parsed.volume ?? DEFAULTS.volume)),
      muted: parsed.muted ?? DEFAULTS.muted,
      continuous: parsed.continuous ?? DEFAULTS.continuous,
      autoPlayNew: parsed.autoPlayNew ?? DEFAULTS.autoPlayNew,
      normalize: parsed.normalize ?? DEFAULTS.normalize,
      rawAudio: parsed.rawAudio ?? DEFAULTS.rawAudio,
    };
  } catch {
    return DEFAULTS;
  }
}

export const clampSpeed = (speed: number): number =>
  Math.min(MAX_SPEED, Math.max(MIN_SPEED, Number.isFinite(speed) ? speed : 1));

export interface PlayerState extends Persisted {
  /** The list previous/next walk — normally whatever the current page is showing. */
  queue: Call[];
  current: Call | null;
  playing: boolean;
  /** Seconds into the current call; the transcript highlight follows this. */
  currentTime: number;
  duration: number;
  /** A seek the `<audio>` element has not applied yet, or null when there is none. */
  pendingSeek: number | null;
  /** Follow the live feed: new matching calls are appended to the queue. */
  live: boolean;
  /** Arrivals scanner mode has still to play, oldest first. */
  waiting: Waiting[];
  /** Scanner mode chose the current call, not the listener. */
  scanning: boolean;
  /** What the Live page was last following; `null` until it has been opened. */
  scannerParams: CallFilterParams | null;
  /** The Live page is feeding scanner mode itself, or was left paused. */
  scannerAttended: boolean;

  setScanner: (params: CallFilterParams | null, attended: boolean) => void;
  setQueue: (calls: Call[]) => void;
  select: (call: Call, options?: { play?: boolean }) => void;
  /**
   * A fresher copy of the call already loaded — a transcript that has just landed on
   * it, a note somebody saved. It replaces the data and nothing else: the playhead,
   * the playing state and the pending seek are all left exactly as they are, because
   * this is the same call, not a new selection.
   */
  refresh: (call: Call) => void;
  clear: () => void;
  toggle: () => void;
  play: () => void;
  pause: () => void;
  next: () => void;
  previous: () => void;
  seek: (seconds: number) => void;
  seekApplied: () => void;
  setTime: (seconds: number, duration: number) => void;
  setSpeed: (speed: number) => void;
  setVolume: (volume: number) => void;
  toggleMute: () => void;
  setContinuous: (on: boolean) => void;
  setAutoPlayNew: (on: boolean) => void;
  setNormalize: (on: boolean) => void;
  setRawAudio: (on: boolean) => void;
  setLive: (on: boolean) => void;
  /**
   * A call arrived on the live feed: queue it and, in scanner mode, play it when its turn
   * comes. A second copy of a waiting call replaces the first.
   */
  liveArrived: (call: Call) => void;
  /**
   * Reconciliation ruled this queued call a copy of another recorder's: take it out of
   * the queue so previous/next and continuous play never reach it. The call *currently
   * loaded* is left alone — the audio is real and somebody is listening to it.
   */
  superseded: (id: number) => void;
  ended: () => void;
}

const persist = (state: PlayerState): void => {
  try {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        speed: state.speed,
        volume: state.volume,
        muted: state.muted,
        continuous: state.continuous,
        autoPlayNew: state.autoPlayNew,
        rawAudio: state.rawAudio,
        normalize: state.normalize,
      } satisfies Persisted),
    );
  } catch {
    /* private mode: the preferences just won't persist */
  }
};

/** Index of the current call in the queue, or -1 when it is not in it. */
export const currentIndex = (state: PlayerState): number =>
  state.current === null ? -1 : state.queue.findIndex((call) => call.id === state.current?.id);

/** Ids already handed to scanner mode. Not state: nothing renders from it. */
const heard = new Set<number>();
let holdTimer: ReturnType<typeof setTimeout> | undefined;

function markHeard(id: number): void {
  heard.add(id);
  if (heard.size > HEARD_CAP) heard.delete(heard.values().next().value as number);
}

export const usePlayerStore = create<PlayerState>((set, get) => ({
  ...readPersisted(),
  queue: [],
  current: null,
  playing: false,
  currentTime: 0,
  duration: 0,
  pendingSeek: null,
  live: false,
  waiting: [],
  scanning: false,
  scannerParams: null,
  scannerAttended: false,

  setScanner: (scannerParams, scannerAttended) => set({ scannerParams, scannerAttended }),
  setQueue: (calls) => set({ queue: calls }),

  select: (call, options) => {
    markHeard(call.id);
    set((state) => ({
      current: call,
      playing: options?.play ?? true,
      currentTime: 0,
      duration: call.duration_s,
      pendingSeek: 0,
      scanning: false,
      waiting: state.waiting.filter((entry) => entry.call.id !== call.id),
    }));
  },

  refresh: (call) =>
    set((state) => {
      if (state.current === null || state.current.id !== call.id || state.current === call) return {};
      return { current: call };
    }),

  clear: () => set({ current: null, playing: false, currentTime: 0, pendingSeek: null, waiting: [] }),

  toggle: () => set((state) => ({ playing: state.current !== null && !state.playing })),
  play: () => set((state) => ({ playing: state.current !== null })),
  pause: () => set({ playing: false }),

  next: () => {
    const state = get();
    const index = currentIndex(state);
    // The queue is newest-first, so "next" in listening order is the row below.
    const nextCall = state.queue[index + 1];
    if (nextCall) state.select(nextCall, { play: true });
  },

  previous: () => {
    const state = get();
    const index = currentIndex(state);
    const previousCall = index > 0 ? state.queue[index - 1] : undefined;
    if (previousCall) state.select(previousCall, { play: true });
  },

  seek: (seconds) => set({ currentTime: seconds, pendingSeek: seconds }),
  seekApplied: () => set({ pendingSeek: null }),
  setTime: (seconds, duration) => set({ currentTime: seconds, duration }),

  setSpeed: (speed) =>
    set((state) => {
      const next = { ...state, speed: clampSpeed(speed) };
      persist(next);
      return { speed: next.speed };
    }),

  setVolume: (volume) =>
    set((state) => {
      const clamped = Math.min(1, Math.max(0, volume));
      persist({ ...state, volume: clamped, muted: clamped === 0 ? state.muted : false });
      return { volume: clamped, muted: clamped === 0 ? state.muted : false };
    }),

  toggleMute: () =>
    set((state) => {
      persist({ ...state, muted: !state.muted });
      return { muted: !state.muted };
    }),

  setContinuous: (on) =>
    set((state) => {
      persist({ ...state, continuous: on });
      return { continuous: on };
    }),

  setAutoPlayNew: (on) =>
    set((state) => {
      persist({ ...state, autoPlayNew: on });
      // Auto-play-new without the live feed running would never fire, so turning
      // it on turns the feed on too.
      return { autoPlayNew: on, live: on ? true : state.live, waiting: on ? state.waiting : [] };
    }),

  setNormalize: (on) =>
    set((state) => {
      persist({ ...state, normalize: on });
      return { normalize: on };
    }),

  setRawAudio: (on) =>
    set((state) => {
      persist({ ...state, rawAudio: on });
      return { rawAudio: on };
    }),

  setLive: (on) =>
    set((state) => ({
      live: on,
      autoPlayNew: on ? state.autoPlayNew : false,
      waiting: on ? state.waiting : [],
    })),

  liveArrived: (call) => {
    const state = get();
    if (!state.live) return;
    // Newest first, and bounded: the live page keeps a rolling window, not a log.
    const queue = [call, ...state.queue.filter((existing) => existing.id !== call.id)].slice(0, 200);
    set({ queue });
    // Most arrivals can be encrypted ones, which have no recording to play.
    if (!state.autoPlayNew || (call.audio_state && !hasPlayableAudio(call.audio_state))) return;
    if (heard.has(call.id)) {
      if (state.waiting.some((entry) => entry.call.id === call.id))
        set({
          waiting: state.waiting.map((entry) => (entry.call.id === call.id ? { ...entry, call } : entry)),
        });
      return;
    }
    markHeard(call.id);
    set({ waiting: [...state.waiting, { call, at: Date.now() }].slice(-WAITING_CAP) });
    if (!state.playing) playWaiting();
  },

  superseded: (id) =>
    set((state) => {
      if (state.current?.id === id) return {};
      const queue = state.queue.filter((call) => call.id !== id);
      const waiting = state.waiting.filter((entry) => entry.call.id !== id);
      if (queue.length === state.queue.length && waiting.length === state.waiting.length) return {};
      return { queue, waiting };
    }),

  ended: () => {
    const state = get();
    if (state.autoPlayNew && state.waiting.length > 0) {
      playWaiting();
      return;
    }
    // The row below is an older call. After one that scanner mode chose, wait for the next
    // arrival instead of going back over what has been heard.
    if (!state.continuous || (state.autoPlayNew && state.scanning)) {
      set({ playing: false });
      return;
    }
    const index = currentIndex(state);
    const nextCall = state.queue[index + 1];
    if (nextCall) state.select(nextCall, { play: true });
    else set({ playing: false });
  },
}));

/**
 * Play the oldest waiting call, or come back when it has been held long enough. Called when
 * nothing is playing: an arrival into silence, or the end of the call before.
 */
function playWaiting(): void {
  clearTimeout(holdTimer);
  const [next] = usePlayerStore.getState().waiting;
  if (next === undefined) return;
  const left = next.at + AUTO_PLAY_HOLD_MS - Date.now();
  // `left` is over the hold only if the clock was set back; do not wait for that.
  if (left > 0 && left <= AUTO_PLAY_HOLD_MS) {
    usePlayerStore.setState({ playing: false });
    holdTimer = setTimeout(() => {
      // Something the listener chose meanwhile plays out first; its end comes back here.
      if (!usePlayerStore.getState().playing) playWaiting();
    }, left);
    return;
  }
  usePlayerStore.getState().select(next.call, { play: true });
  usePlayerStore.setState({ scanning: true });
}

/** Tests reset the singleton between cases. */
export function resetPlayer(): void {
  clearTimeout(holdTimer);
  heard.clear();
  usePlayerStore.setState({
    ...DEFAULTS,
    queue: [],
    current: null,
    playing: false,
    currentTime: 0,
    duration: 0,
    pendingSeek: null,
    live: false,
    waiting: [],
    scanning: false,
    scannerParams: null,
    scannerAttended: false,
  });
}
