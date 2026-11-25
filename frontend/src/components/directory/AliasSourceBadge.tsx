import type { AliasCandidate, Radio } from "../../api/types";
import { HELP } from "../../help/help";
import { cn } from "../../lib/cn";
import { Tip } from "../ui/Tooltip";

type AliasSource = NonNullable<Radio["alias_source"]>;
type AliasConfidence = AliasCandidate["confidence"];

/** The short word each alias source reads as on the Radios page and the radio's page. */
export const ALIAS_SOURCE_LABEL: Record<AliasSource, string> = {
  manual: "manual",
  talker: "on-air",
  import: "imported",
  playlist: "playlist",
  recorder: "recorder",
};

const SOURCE_HELP: Record<AliasSource, keyof typeof HELP> = {
  manual: "radios.alias.source.manual",
  talker: "radios.alias.source.talker",
  import: "radios.alias.source.import",
  playlist: "radios.alias.source.playlist",
  recorder: "radios.alias.source.recorder",
};

/**
 * Where an alias came from, as a small pill, plus a `head7` marker when only its first seven
 * characters are known. Nothing at all when the source is unknown — which is always the case
 * for a guest, who is never sent provenance.
 */
export function AliasSourceBadge({
  source,
  confidence,
  className,
}: {
  source: Radio["alias_source"] | undefined;
  confidence?: AliasConfidence | null;
  className?: string;
}) {
  if (!source) return null;
  return (
    <span className={cn("inline-flex shrink-0 items-center gap-1", className)}>
      <Tip label={HELP[SOURCE_HELP[source]]}>
        <span
          tabIndex={0}
          className={cn(
            "rounded-full border px-1.5 py-px text-[10px] font-medium leading-4",
            source === "manual"
              ? "border-accent bg-accent-soft text-accent-ink"
              : source === "talker"
                ? "border-line bg-surface-2 text-ink"
                : "border-line text-muted",
          )}
        >
          {ALIAS_SOURCE_LABEL[source]}
        </span>
      </Tip>
      {confidence === "head7" ? (
        <Tip label={HELP["radios.alias.head7"]}>
          <span
            tabIndex={0}
            className="rounded-full border border-dashed border-line px-1.5 py-px text-[10px] font-medium leading-4 text-muted"
          >
            7 chars?
          </span>
        </Tip>
      ) : null}
    </span>
  );
}
