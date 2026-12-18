/**
 * Admin → Tone plan (docs/TONE_PAGES.md).
 *
 * Which pager tones mean which department was paged. The audio pass matches every call's
 * tones against these entries and labels the call "Paged: …"; page alert rules fire on the
 * same matches. Editing the plan does not rewrite calls already stored — the re-match
 * button (or `keyup pages rematch`) reads their stored tones again, which costs no audio.
 *
 * Below the plan, the suggestions: pairs nobody has named yet, heard often enough to be
 * worth naming, with the unit the dispatcher said right after the tones. Accepting one
 * creates the entry and relabels the calls that carried the pair.
 */

import { Check, Pencil, Plus, RefreshCw, Trash2, X } from "lucide-react";
import { useMemo, useState } from "react";
import { Link } from "react-router";
import {
  useAcceptToneSuggestion,
  useDeleteToneEntry,
  useRematchPages,
  useSaveToneEntry,
  useSystems,
  useTalkgroups,
  useTonePlan,
  useToneSuggestions,
} from "../../api/hooks";
import {
  TONE_PLAN_KINDS,
  TONE_PLAN_ROLES,
  type TonePlanEntry,
  type TonePlanKind,
  type TonePlanRole,
  type ToneSuggestion,
} from "../../api/types";
import { Button } from "../../components/ui/Button";
import { Card, CardHeader } from "../../components/ui/Card";
import { inputClass } from "../../components/ui/Field";
import { Select } from "../../components/ui/Select";
import { SkeletonText } from "../../components/ui/Skeleton";
import { EmptyState, ErrorState } from "../../components/ui/States";
import { Switch } from "../../components/ui/Switch";
import { Tip } from "../../components/ui/Tooltip";
import { HELP } from "../../help/help";
import { formatNumber, formatRelative } from "../../lib/format";
import { mutationErrorToast, toast } from "../../state/toasts";

const KIND_LABEL: Record<TonePlanKind, string> = {
  two_tone: "Two-tone (A then B)",
  warble: "Warble (alternating)",
  single: "Single long tone",
};

const ROLE_LABEL: Record<TonePlanRole, string> = {
  department: "Department",
  general: "General / all-call",
};

/** "620 → 850 Hz", "470 ⇄ 880 Hz", "995 Hz". */
export function toneText(entry: Pick<TonePlanEntry, "kind" | "a_hz" | "b_hz">): string {
  const a = Math.round(entry.a_hz * 10) / 10;
  if (entry.kind === "single" || entry.b_hz === null) return `${a} Hz`;
  const b = Math.round(entry.b_hz * 10) / 10;
  return `${a} ${entry.kind === "warble" ? "⇄" : "→"} ${b} Hz`;
}

interface Draft {
  id?: number;
  label: string;
  kind: TonePlanKind;
  a_hz: string;
  b_hz: string;
  tolerance_hz: string;
  role: TonePlanRole;
  system_id: string;
  talkgroup_id: string;
}

const EMPTY_DRAFT: Draft = {
  label: "",
  kind: "two_tone",
  a_hz: "",
  b_hz: "",
  tolerance_hz: "15",
  role: "department",
  system_id: "",
  talkgroup_id: "",
};

function draftOf(entry: TonePlanEntry): Draft {
  return {
    id: entry.id,
    label: entry.label,
    kind: entry.kind,
    a_hz: String(entry.a_hz),
    b_hz: entry.b_hz === null ? "" : String(entry.b_hz),
    tolerance_hz: String(entry.tolerance_hz),
    role: entry.role,
    system_id: entry.system_id === null ? "" : String(entry.system_id),
    talkgroup_id: entry.talkgroup_id === null ? "" : String(entry.talkgroup_id),
  };
}

/** A positive number of hertz, or null. */
const hz = (value: string): number | null => {
  const parsed = Number(value);
  return value.trim() !== "" && Number.isFinite(parsed) && parsed > 0 ? parsed : null;
};

export function TonePlanTab({ isAdmin = true }: { isAdmin?: boolean }) {
  return (
    <div className="space-y-4">
      <PlanCard isAdmin={isAdmin} />
      {isAdmin ? <SuggestionsCard /> : null}
    </div>
  );
}

function PlanCard({ isAdmin }: { isAdmin: boolean }) {
  const plan = useTonePlan();
  const systems = useSystems(isAdmin);
  const save = useSaveToneEntry();
  const remove = useDeleteToneEntry();
  const rematch = useRematchPages();
  const [draft, setDraft] = useState<Draft>(EMPTY_DRAFT);

  // A talkgroup scope is offered once a system is: the list is that system's channels.
  const talkgroups = useTalkgroups(
    draft.system_id
      ? { system_id: Number(draft.system_id), page_size: 500, sort: "alias" }
      : { page_size: 1 },
  );
  const talkgroupOptions = useMemo(
    () => [
      { value: "", label: "Any talkgroup" },
      ...(draft.system_id ? (talkgroups.data?.items ?? []) : []).map((tg) => ({
        value: String(tg.id),
        label: `${tg.alias ?? tg.tgid} · ${tg.tgid}`,
      })),
    ],
    [draft.system_id, talkgroups.data],
  );
  const systemOptions = useMemo(
    () => [
      { value: "", label: "Any system" },
      ...(systems.data ?? []).map((item) => ({ value: String(item.id), label: item.name })),
    ],
    [systems.data],
  );
  const a = hz(draft.a_hz);
  const b = hz(draft.b_hz);
  const tolerance = hz(draft.tolerance_hz);
  const canSave =
    draft.label.trim() !== "" &&
    a !== null &&
    tolerance !== null &&
    (draft.kind === "single" || b !== null) &&
    !save.isPending;

  const submit = () => {
    save
      .mutateAsync({
        ...(draft.id !== undefined ? { id: draft.id } : {}),
        entry: {
          label: draft.label.trim(),
          kind: draft.kind,
          a_hz: a,
          b_hz: draft.kind === "single" ? null : b,
          tolerance_hz: tolerance,
          role: draft.role,
          system_id: draft.system_id ? Number(draft.system_id) : null,
          talkgroup_id: draft.system_id && draft.talkgroup_id ? Number(draft.talkgroup_id) : null,
        },
      })
      .then((entry) => {
        toast(`${draft.id !== undefined ? "Saved" : "Added"} ${entry.label}`, { tone: "success" });
        setDraft(EMPTY_DRAFT);
      })
      .catch((error: unknown) => mutationErrorToast(error, "Could not save the entry"));
  };

  const runRematch = () => {
    rematch
      .mutateAsync(30)
      .then((result) =>
        toast(
          `Re-matched ${formatNumber(result.calls)} calls: ${formatNumber(result.matched)} named pages, ${formatNumber(result.unmatched)} unnamed`,
          { tone: "success" },
        ),
      )
      .catch((error: unknown) => mutationErrorToast(error, "Could not re-match the calls"));
  };

  const entries = plan.data ?? [];
  return (
    <Card>
      <CardHeader
        title="Tone plan"
        hint={HELP["admin.tones.plan"]}
        actions={
          isAdmin ? (
            <Button
              tip={HELP["admin.tones.rematch"]}
              size="sm"
              disabled={rematch.isPending}
              onClick={runRematch}
            >
              <RefreshCw size={14} aria-hidden="true" /> Re-match last 30 days
            </Button>
          ) : null
        }
      />
      {plan.isLoading ? (
        <div className="p-4">
          <SkeletonText lines={4} />
        </div>
      ) : plan.isError ? (
        <ErrorState error={plan.error} onRetry={() => plan.refetch()} />
      ) : (
        <div className="space-y-3 pb-3">
          {isAdmin ? (
            <form
              aria-label={draft.id !== undefined ? `Edit ${draft.label}` : "Add a tone-plan entry"}
              className="flex flex-wrap items-end gap-2 px-4 pt-1"
              onSubmit={(event) => {
                event.preventDefault();
                if (canSave) submit();
              }}
            >
              <Tip label={HELP["admin.tones.label"]}>
                <input
                  value={draft.label}
                  onChange={(event) => setDraft({ ...draft, label: event.target.value })}
                  placeholder="Riverbend FD"
                  maxLength={200}
                  aria-label="Label"
                  className={`${inputClass} h-8 w-44 text-xs`}
                />
              </Tip>
              <Select
                value={draft.kind}
                onValueChange={(value) => setDraft({ ...draft, kind: value as TonePlanKind })}
                options={TONE_PLAN_KINDS.map((kind) => ({ value: kind, label: KIND_LABEL[kind] }))}
                tip={HELP["admin.tones.kind"]}
                ariaLabel="Kind"
                size="sm"
              />
              <Tip label={HELP["admin.tones.a"]}>
                <input
                  value={draft.a_hz}
                  onChange={(event) => setDraft({ ...draft, a_hz: event.target.value })}
                  placeholder="A Hz"
                  inputMode="decimal"
                  aria-label="A tone (Hz)"
                  className={`${inputClass} h-8 w-20 text-xs tabular-nums`}
                />
              </Tip>
              {draft.kind !== "single" ? (
                <Tip label={HELP["admin.tones.b"]}>
                  <input
                    value={draft.b_hz}
                    onChange={(event) => setDraft({ ...draft, b_hz: event.target.value })}
                    placeholder="B Hz"
                    inputMode="decimal"
                    aria-label="B tone (Hz)"
                    className={`${inputClass} h-8 w-20 text-xs tabular-nums`}
                  />
                </Tip>
              ) : null}
              <Tip label={HELP["admin.tones.tolerance"]}>
                <input
                  value={draft.tolerance_hz}
                  onChange={(event) => setDraft({ ...draft, tolerance_hz: event.target.value })}
                  inputMode="decimal"
                  aria-label="Tolerance (Hz)"
                  className={`${inputClass} h-8 w-16 text-xs tabular-nums`}
                />
              </Tip>
              <Select
                value={draft.role}
                onValueChange={(value) => setDraft({ ...draft, role: value as TonePlanRole })}
                options={TONE_PLAN_ROLES.map((role) => ({ value: role, label: ROLE_LABEL[role] }))}
                tip={HELP["admin.tones.role"]}
                ariaLabel="Role"
                size="sm"
              />
              <Select
                value={draft.system_id}
                // A talkgroup belongs to one system, so changing the system clears it.
                onValueChange={(value) => setDraft({ ...draft, system_id: value, talkgroup_id: "" })}
                options={systemOptions}
                tip={HELP["admin.tones.scope"]}
                ariaLabel="System"
                size="sm"
              />
              {draft.system_id ? (
                <Select
                  value={draft.talkgroup_id}
                  onValueChange={(value) => setDraft({ ...draft, talkgroup_id: value })}
                  options={talkgroupOptions}
                  tip={HELP["admin.tones.talkgroup"]}
                  ariaLabel="Talkgroup"
                  size="sm"
                />
              ) : null}
              <Button
                type="submit"
                tip={HELP["admin.tones.add"]}
                size="sm"
                variant="primary"
                disabled={!canSave}
              >
                {draft.id !== undefined ? (
                  <>
                    <Check size={14} aria-hidden="true" /> Save
                  </>
                ) : (
                  <>
                    <Plus size={14} aria-hidden="true" /> Add entry
                  </>
                )}
              </Button>
              {draft.id !== undefined ? (
                <Button tip="Stop editing and clear the form" size="sm" onClick={() => setDraft(EMPTY_DRAFT)}>
                  <X size={14} aria-hidden="true" /> Cancel
                </Button>
              ) : null}
            </form>
          ) : null}

          {entries.length === 0 ? (
            <EmptyState
              title="No tone plan yet"
              hint="Add each department's tones, or accept a suggestion below once pages have been heard."
            />
          ) : (
            <table className="w-full text-sm">
              <caption className="sr-only">
                Tone-plan entries with their tones, scope and recent pages
              </caption>
              <thead>
                <tr className="border-b border-line text-left text-xs text-ink-2">
                  <th scope="col" className="px-4 py-2 font-medium">
                    Label
                  </th>
                  <th scope="col" className="px-2 py-2 font-medium">
                    Tones
                  </th>
                  <th scope="col" className="px-2 py-2 font-medium">
                    Scope
                  </th>
                  <th scope="col" className="px-2 py-2 text-right font-medium">
                    <Tip label={HELP["admin.tones.count"]}>
                      <span tabIndex={0}>30 days</span>
                    </Tip>
                  </th>
                  <th scope="col" className="px-2 py-2 font-medium">
                    On
                  </th>
                  <th scope="col" className="px-4 py-2">
                    <span className="sr-only">Actions</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {entries.map((entry) => (
                  <tr key={entry.id} className="border-b border-line last:border-0">
                    <th scope="row" className="px-4 py-2 text-left font-medium">
                      <Link
                        to={`/calls?paged_entry=${entry.id}&preset=7d&category=all`}
                        className="text-ink hover:text-accent hover:underline"
                      >
                        {entry.label}
                      </Link>
                      <span className="ml-2 text-[11px] font-normal text-muted">
                        {entry.role === "general" ? "all-call" : null}
                        {entry.source === "suggested" ? " suggested" : null}
                      </span>
                    </th>
                    <td className="px-2 py-2 text-xs tabular-nums text-ink-2">
                      {toneText(entry)}
                      <span className="ml-1 text-muted">±{entry.tolerance_hz}</span>
                    </td>
                    <td className="px-2 py-2 text-xs text-ink-2">
                      {entry.talkgroup_alias ?? entry.system_name ?? "Anywhere"}
                    </td>
                    <td className="px-2 py-2 text-right text-xs tabular-nums text-ink-2">
                      {formatNumber(entry.pages_30d)}
                      {entry.last_paged_at ? (
                        <span className="ml-1 text-muted">· {formatRelative(entry.last_paged_at)}</span>
                      ) : null}
                    </td>
                    <td className="px-2 py-2">
                      <Switch
                        checked={entry.enabled}
                        disabled={!isAdmin || save.isPending}
                        onCheckedChange={(next) =>
                          save
                            .mutateAsync({ id: entry.id, entry: { enabled: next } })
                            .catch((error: unknown) => mutationErrorToast(error, "Could not save the entry"))
                        }
                        label={null}
                        tip={HELP["admin.tones.enabled"]}
                      />
                    </td>
                    <td className="whitespace-nowrap px-4 py-2 text-right">
                      {isAdmin ? (
                        <>
                          <Button
                            tip={HELP["admin.tones.label"]}
                            size="iconSm"
                            variant="ghost"
                            aria-label={`Edit ${entry.label}`}
                            onClick={() => setDraft(draftOf(entry))}
                          >
                            <Pencil size={14} aria-hidden="true" />
                          </Button>
                          <Button
                            tip={HELP["admin.tones.delete"]}
                            size="iconSm"
                            variant="ghost"
                            disabled={remove.isPending}
                            aria-label={`Delete ${entry.label}`}
                            onClick={() =>
                              remove
                                .mutateAsync(entry.id)
                                .catch((error: unknown) =>
                                  mutationErrorToast(error, "Could not delete the entry"),
                                )
                            }
                          >
                            <Trash2 size={14} aria-hidden="true" />
                          </Button>
                        </>
                      ) : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
    </Card>
  );
}

function SuggestionsCard() {
  const suggestions = useToneSuggestions();
  return (
    <Card>
      <CardHeader title="Suggested entries" hint={HELP["admin.tones.suggestions"]} />
      {suggestions.isLoading ? (
        <div className="p-4">
          <SkeletonText lines={3} />
        </div>
      ) : suggestions.isError ? (
        <ErrorState error={suggestions.error} onRetry={() => suggestions.refetch()} />
      ) : (suggestions.data ?? []).length === 0 ? (
        <EmptyState
          title="Nothing to suggest"
          hint="Every pair heard often enough is already named, or not enough pages have been heard yet."
        />
      ) : (
        <ul className="divide-y divide-line">
          {(suggestions.data ?? []).map((suggestion) => (
            <SuggestionRow key={`${suggestion.a_hz}-${suggestion.b_hz}`} suggestion={suggestion} />
          ))}
        </ul>
      )}
    </Card>
  );
}

function SuggestionRow({ suggestion }: { suggestion: ToneSuggestion }) {
  const accept = useAcceptToneSuggestion();
  const [label, setLabel] = useState(suggestion.label ?? "");
  const sample = suggestion.samples[0];
  const confidence = Math.round(suggestion.confidence * 100);
  return (
    <li className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-2 text-xs">
      <span className="w-28 shrink-0 font-medium tabular-nums text-ink">
        {toneText({ kind: "two_tone", a_hz: suggestion.a_hz, b_hz: suggestion.b_hz })}
      </span>
      <span className="w-28 shrink-0 tabular-nums text-ink-2">
        {formatNumber(suggestion.n)} pages
        {suggestion.named ? (
          <span className={confidence < 60 ? "ml-1 text-warning-ink" : "ml-1 text-muted"}>
            · {confidence}%
          </span>
        ) : null}
      </span>
      <input
        value={label}
        onChange={(event) => setLabel(event.target.value)}
        placeholder="Name this department"
        aria-label={`Label for ${toneText({ kind: "two_tone", a_hz: suggestion.a_hz, b_hz: suggestion.b_hz })}`}
        className={`${inputClass} h-7 w-44 text-xs`}
      />
      <Button
        tip={HELP["admin.tones.accept"]}
        size="sm"
        disabled={!label.trim() || accept.isPending}
        onClick={() =>
          accept
            .mutateAsync({ label: label.trim(), a_hz: suggestion.a_hz, b_hz: suggestion.b_hz })
            .then((entry) => toast(`Added ${entry.label}`, { tone: "success" }))
            .catch((error: unknown) => mutationErrorToast(error, "Could not accept the suggestion"))
        }
      >
        <Check size={14} aria-hidden="true" /> Accept
      </Button>
      {sample ? (
        <Link
          to={`/calls/${sample.call_id}`}
          className="min-w-0 flex-1 truncate italic text-ink-2 hover:text-accent hover:underline"
          title={sample.text}
        >
          “{sample.text}”
        </Link>
      ) : (
        <span className="min-w-0 flex-1 italic text-muted">No transcript named a unit yet</span>
      )}
    </li>
  );
}
