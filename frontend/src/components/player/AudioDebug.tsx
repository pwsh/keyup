import { useEffect, useState } from "react";
import { type AudioGraphProbe, probeAudioGraph } from "./normalize";

/** `?audiodebug=1` once turns the readout on for this browser; `?audiodebug=0` turns it off. */
export function audioDebugEnabled(): boolean {
  try {
    const flag = new URLSearchParams(window.location.search).get("audiodebug");
    if (flag === "1") localStorage.setItem("keyup-audiodebug", "1");
    if (flag === "0") localStorage.removeItem("keyup-audiodebug");
    return localStorage.getItem("keyup-audiodebug") === "1";
  } catch {
    return false;
  }
}

const db = (value: number): string =>
  Number.isNaN(value) ? "n/a" : value === Number.NEGATIVE_INFINITY ? "-inf" : `${value.toFixed(1)}`;

/**
 * A diagnostic readout for playback that is silent on one device: the element's own
 * state next to the Normalize graph's, sampled twice a second, so a listener can read
 * off where the sound stops (element not playing, source fed zeros, or the chain's
 * output silent).
 */
export function AudioDebug({ audio }: { audio: HTMLAudioElement | null }) {
  const [, tick] = useState(0);
  useEffect(() => {
    const timer = window.setInterval(() => tick((n) => n + 1), 500);
    return () => window.clearInterval(timer);
  }, []);
  const probe: AudioGraphProbe = probeAudioGraph();
  const session = (navigator as { audioSession?: { type?: string } }).audioSession?.type ?? "n/a";
  const lines = audio
    ? [
        `el paused=${audio.paused} t=${audio.currentTime.toFixed(2)} ready=${audio.readyState} net=${audio.networkState} vol=${audio.volume} muted=${audio.muted}`,
        `el err=${audio.error?.code ?? "-"} src=${(audio.currentSrc || "-").replace(window.location.origin, "")}`,
        `ctx claimed=${probe.claimed} state=${probe.state} rate=${probe.sampleRate} lat=${probe.baseLatency ?? "n/a"} session=${session}`,
        `dB in=${db(probe.sourceDb)} out=${db(probe.outDb)}`,
      ]
    : ["no element"];
  return (
    <pre
      data-testid="audio-debug"
      className="overflow-x-auto whitespace-pre-wrap break-all rounded bg-surface-2 p-1.5 text-[10px] leading-tight text-ink-2"
    >
      {lines.join("\n")}
    </pre>
  );
}
