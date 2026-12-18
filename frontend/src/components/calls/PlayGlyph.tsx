import { Play } from "lucide-react";
import { cn } from "../../lib/cn";

/** Where a call stands in the player: not loaded, loaded but paused, or sounding now. */
export type PlayState = "idle" | "paused" | "playing";

/**
 * The play mark every call card and search result leads with, so "tap to play" reads the
 * same on Calls, Live and Search. 44 px square (the touch minimum), with a 36 px ring
 * inside it. While the call sounds, the triangle becomes three "on air" bars in squelch
 * amber, the colour its key-up edge is already glowing; under reduced motion the bars
 * stand still.
 *
 * Purely visual: it sits inside the control that plays the call, whose own name and
 * state say what pressing it does.
 */
export function PlayGlyph({ state, className }: { state: PlayState; className?: string }) {
  return (
    <span
      aria-hidden="true"
      data-play-state={state}
      className={cn("inline-flex size-11 shrink-0 items-center justify-center", className)}
    >
      <span
        className={cn(
          "inline-flex size-9 items-center justify-center rounded-full border transition-colors",
          state === "playing"
            ? "border-squelch bg-[color-mix(in_srgb,var(--squelch)_14%,transparent)] text-squelch-ink"
            : state === "paused"
              ? "border-accent text-accent-ink"
              : "border-control-border text-ink-2",
        )}
      >
        {state === "playing" ? (
          <OnAirBars />
        ) : (
          // Nudged right: a triangle's optical centre is left of its box's.
          <Play size={15} className="translate-x-px" fill={state === "paused" ? "currentColor" : "none"} />
        )}
      </span>
    </span>
  );
}

/** Three level bars, staggered; `index.css` animates them and stills them for reduced motion. */
export function OnAirBars() {
  return (
    <span className="on-air inline-flex h-3.5 items-end gap-[2px]">
      <span className="on-air-bar h-[60%]" />
      <span className="on-air-bar h-full" />
      <span className="on-air-bar h-[75%]" />
    </span>
  );
}
