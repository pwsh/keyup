import { useAcceptRadioAlias } from "../../api/hooks";
import type { RadioDetail } from "../../api/types";
import { HELP } from "../../help/help";
import { formatNumber, formatRelative } from "../../lib/format";
import { mutationErrorToast, toast } from "../../state/toasts";
import { Button } from "../ui/Button";
import { Card, CardHeader } from "../ui/Card";
import { EmptyState } from "../ui/States";
import { Tip } from "../ui/Tooltip";
import { ALIAS_SOURCE_LABEL, AliasSourceBadge } from "./AliasSourceBadge";

/**
 * The radio's alias, where it came from and when it changed, and every other name a source
 * proposed for it, each with "Use this". Signed-in readers only: a guest is never sent the
 * provenance or the candidates, so the page does not render this card for one.
 */
export function AliasCard({ radio, canWrite }: { radio: RadioDetail; canWrite: boolean }) {
  const accept = useAcceptRadioAlias(radio.id);
  const candidates = radio.alias_candidates;
  return (
    <Card>
      <CardHeader title="Alias" hint={HELP["radios.detail.alias"]} />
      <div className="flex flex-wrap items-center gap-2 border-b border-line px-4 py-3 text-sm">
        <span className={radio.alias ? "font-medium text-ink" : "text-muted"}>
          {radio.alias ?? "No alias"}
        </span>
        <AliasSourceBadge source={radio.alias_source} confidence={radio.alias_confidence} />
        {radio.alias_updated_at ? (
          <span className="text-xs text-ink-2">changed {formatRelative(radio.alias_updated_at)}</span>
        ) : null}
      </div>
      {candidates.length === 0 ? (
        <EmptyState title="No other names proposed" />
      ) : (
        <ul aria-label="Proposed aliases" className="divide-y divide-line">
          {candidates.map((candidate) => {
            const current = candidate.value === radio.alias && radio.alias_source === "manual";
            return (
              <li key={candidate.id} className="flex items-center gap-2 px-4 py-2 text-xs">
                <span className="min-w-0 flex-1 truncate text-ink">{candidate.value}</span>
                <AliasSourceBadge source={candidate.source} confidence={candidate.confidence} />
                <Tip label="How many times this source has proposed it, and when it last did">
                  <span tabIndex={0} className="w-32 shrink-0 text-right tabular-nums text-muted">
                    {formatNumber(candidate.sightings)}× · {formatRelative(candidate.last_seen_at)}
                  </span>
                </Tip>
                {canWrite ? (
                  <Button
                    tip={HELP["radios.detail.aliasUse"]}
                    size="sm"
                    variant="ghost"
                    disabled={current || accept.isPending}
                    aria-label={`Use ${candidate.value} (${ALIAS_SOURCE_LABEL[candidate.source]}) as the alias`}
                    onClick={() =>
                      accept.mutate(candidate.value, {
                        onSuccess: () => toast("Alias saved", { tone: "success" }),
                        onError: (error) => mutationErrorToast(error, "Could not use that alias"),
                      })
                    }
                  >
                    Use this
                  </Button>
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
    </Card>
  );
}
