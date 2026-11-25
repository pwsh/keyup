/**
 * The Radios page's "Suggested" cell (P4): what the inference suggests for one radio — an
 * agency, a kind, a home P25 system — each with why (the rule and its evidence, on hover)
 * and, for an admin, an accept check and a reject cross. Nothing here changes the radio
 * until one of those is pressed; the server is what writes the real column.
 *
 * Staff-only: a guest's radio rows carry no suggestions (`guest_radio_out`), and the page
 * does not render the column for a reader who cannot edit.
 */

import { Check, X } from "lucide-react";
import { useDecideSuggestions } from "../../api/hooks";
import type { Radio, SuggestionField, SuggestionReason } from "../../api/types";
import { HELP } from "../../help/help";
import { cn } from "../../lib/cn";
import { mutationErrorToast } from "../../state/toasts";
import { Button } from "../ui/Button";
import { Tip } from "../ui/Tooltip";

const FIELD_LABEL: Record<SuggestionField, string> = {
  agency: "Agency",
  kind: "Kind",
  home_system: "Home system",
};

/** The suggestions a radio row carries, in display order. */
export function radioSuggestions(radio: Radio): { field: SuggestionField; value: string | number }[] {
  const out: { field: SuggestionField; value: string | number }[] = [];
  if (radio.agency_suggested) out.push({ field: "agency", value: radio.agency_suggested });
  if (radio.kind_suggested) out.push({ field: "kind", value: radio.kind_suggested });
  if (radio.home_system_suggested != null)
    out.push({ field: "home_system", value: radio.home_system_suggested });
  return out;
}

/** Why: the rule, its evidence and how sure it is, from `suggestion_meta`. */
export function suggestionReason(radio: Radio, field: SuggestionField): SuggestionReason | null {
  const meta = radio.suggestion_meta as Record<string, unknown> | null | undefined;
  const entry = meta?.[field];
  return entry && typeof entry === "object" ? (entry as SuggestionReason) : null;
}

export function SuggestionCell({
  radio,
  isAdmin,
  agencyName,
}: {
  radio: Radio;
  isAdmin: boolean;
  agencyName: (code: string | null | undefined) => string;
}) {
  const accept = useDecideSuggestions("accept");
  const reject = useDecideSuggestions("reject");
  const items = radioSuggestions(radio);
  if (items.length === 0) return <span className="text-muted">—</span>;
  const busy = accept.isPending || reject.isPending;

  const decide = (action: "accept" | "reject", field: SuggestionField) => {
    const mutation = action === "accept" ? accept : reject;
    mutation
      .mutateAsync({ ids: [radio.id], fields: [field] })
      .catch((error: unknown) =>
        mutationErrorToast(
          error,
          action === "accept" ? "Could not accept the suggestion" : "Could not reject it",
        ),
      );
  };

  return (
    <ul className="flex flex-col gap-0.5">
      {items.map(({ field, value }) => {
        const reason = suggestionReason(radio, field);
        const shown = field === "agency" ? agencyName(String(value)) : String(value);
        const label = `${FIELD_LABEL[field]}: ${shown}`;
        const tip = reason
          ? `${label} — ${reason.evidence} (${reason.confidence} confidence). ${HELP["radios.table.suggested"]}`
          : `${label}. ${HELP["radios.table.suggested"]}`;
        return (
          <li key={field} className="flex items-center gap-1">
            <Tip label={tip}>
              <span
                tabIndex={0}
                className={cn(
                  "truncate rounded-full border border-dashed px-1.5 py-px text-[11px] leading-4",
                  reason?.confidence === "low" ? "border-line text-muted" : "border-accent text-accent-ink",
                )}
              >
                {label}
              </span>
            </Tip>
            {isAdmin ? (
              <>
                <Button
                  tip={HELP["radios.suggested.accept"]}
                  size="iconSm"
                  variant="ghost"
                  disabled={busy}
                  aria-label={`Accept ${label} for radio ${radio.radio_id}`}
                  onClick={() => decide("accept", field)}
                >
                  <Check size={13} aria-hidden="true" />
                </Button>
                <Button
                  tip={HELP["radios.suggested.reject"]}
                  size="iconSm"
                  variant="ghost"
                  disabled={busy}
                  aria-label={`Reject ${label} for radio ${radio.radio_id}`}
                  onClick={() => decide("reject", field)}
                >
                  <X size={13} aria-hidden="true" />
                </Button>
              </>
            ) : null}
          </li>
        );
      })}
    </ul>
  );
}
