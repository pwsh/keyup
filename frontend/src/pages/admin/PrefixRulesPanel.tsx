/**
 * Admin → Radios: the alias prefix rules (P4).
 *
 * "An alias starting with `52-` belongs to that agency / is that kind of radio", for one
 * system or every system. The rules only ever *suggest*: the server re-evaluates every
 * radio on each change, the counts beside a rule are live (radios its prefix matches,
 * radios carrying its suggestion right now), and the suggestions wait on the Radios page
 * (`/radios?suggested=<field>`) for an admin to accept — here in bulk per rule, or there
 * one radio at a time. The county-prefix convention's state is shown under the table;
 * it is a setting (Admin → Settings → Directory), not a rule.
 *
 * Self-contained (its own queries, no props it needs) so the Radios admin tab can host it
 * beside the suspect-alias report and the import tools.
 */

import { Check, Plus, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { Link } from "react-router";
import {
  useAgencyLabel,
  useCreatePrefixRule,
  useDecideSuggestions,
  useDeletePrefixRule,
  usePrefixRules,
  useSystems,
} from "../../api/hooks";
import type { PrefixRule, PrefixRuleIn } from "../../api/types";
import { AgencySelect } from "../../components/directory/AgencySelect";
import { Button } from "../../components/ui/Button";
import { Card, CardHeader } from "../../components/ui/Card";
import { inputClass } from "../../components/ui/Field";
import { Select } from "../../components/ui/Select";
import { SkeletonText } from "../../components/ui/Skeleton";
import { EmptyState, ErrorState } from "../../components/ui/States";
import { Tip } from "../../components/ui/Tooltip";
import { HELP } from "../../help/help";
import { formatNumber } from "../../lib/format";
import { mutationErrorToast, toast } from "../../state/toasts";

type RuleKind = NonNullable<PrefixRuleIn["kind"]>;
const KIND_OPTIONS: { value: "" | RuleKind; label: string }[] = [
  { value: "", label: "No kind" },
  { value: "console", label: "console" },
  { value: "portable", label: "portable" },
  { value: "mobile", label: "mobile" },
];

/** Where a rule's "suggested" count links: the Radios page narrowed to that suggestion. */
export function suggestedLink(rule: Pick<PrefixRule, "agency_code" | "kind">): string {
  return `/radios?suggested=${rule.agency_code ? "agency" : "kind"}`;
}

export function PrefixRulesPanel({ isAdmin = true }: { isAdmin?: boolean }) {
  const rules = usePrefixRules(isAdmin);
  const systems = useSystems(isAdmin);
  const agencyName = useAgencyLabel();
  const create = useCreatePrefixRule();
  const remove = useDeletePrefixRule();
  const accept = useDecideSuggestions("accept");
  const [prefix, setPrefix] = useState("");
  const [system, setSystem] = useState("");
  const [agency, setAgency] = useState<string | null>(null);
  const [kind, setKind] = useState<"" | RuleKind>("");

  const systemOptions = useMemo(
    () => [
      { value: "", label: "All systems" },
      ...(systems.data ?? []).map((item) => ({ value: String(item.id), label: item.name })),
    ],
    [systems.data],
  );
  const canAdd = prefix.trim() !== "" && (agency !== null || kind !== "") && !create.isPending;

  const add = () => {
    create
      .mutateAsync({
        prefix: prefix.trim(),
        system_id: system ? Number(system) : null,
        agency_code: agency,
        kind: kind || null,
      })
      .then(() => {
        setPrefix("");
        setAgency(null);
        setKind("");
      })
      .catch((error: unknown) => mutationErrorToast(error, "Could not add the rule"));
  };

  const acceptAll = (ruleId: number | "county_prefix", label: string) => {
    accept
      .mutateAsync({ rule_id: ruleId })
      .then((result) => toast(`Accepted ${formatNumber(result.radios)} radios' suggestions from ${label}`))
      .catch((error: unknown) => mutationErrorToast(error, "Could not accept the suggestions"));
  };

  const data = rules.data;
  return (
    <Card>
      <CardHeader title="Alias prefix rules" hint={HELP["admin.radios.prefix"]} />
      {!isAdmin ? (
        <EmptyState title="Admins only" hint={HELP["admin.radios.prefix.adminOnly"]} />
      ) : rules.isLoading ? (
        <div className="p-4">
          <SkeletonText lines={4} />
        </div>
      ) : rules.isError ? (
        <ErrorState error={rules.error} onRetry={() => rules.refetch()} />
      ) : (
        <div className="space-y-3 pb-3">
          <form
            className="flex flex-wrap items-end gap-2 px-4 pt-1"
            onSubmit={(event) => {
              event.preventDefault();
              if (canAdd) add();
            }}
          >
            <Tip label={HELP["admin.radios.prefix.prefix"]}>
              <input
                value={prefix}
                onChange={(event) => setPrefix(event.target.value)}
                placeholder="52-"
                maxLength={32}
                aria-label="Alias prefix"
                className={`${inputClass} h-8 w-28 font-mono text-xs`}
              />
            </Tip>
            <Select
              value={system}
              onValueChange={setSystem}
              options={systemOptions}
              tip={HELP["admin.radios.prefix.system"]}
              ariaLabel="Rule system"
              size="sm"
            />
            <AgencySelect
              value={agency}
              onValueChange={setAgency}
              tip={HELP["admin.radios.prefix.agency"]}
              ariaLabel="Rule agency"
              size="sm"
              className="h-8 w-44 text-xs"
            />
            <Select
              value={kind}
              onValueChange={(value) => setKind(value as "" | RuleKind)}
              options={KIND_OPTIONS}
              tip={HELP["admin.radios.prefix.kind"]}
              ariaLabel="Rule kind"
              size="sm"
            />
            <Button type="submit" tip={HELP["admin.radios.prefix.add"]} size="sm" disabled={!canAdd}>
              <Plus size={14} aria-hidden="true" /> Add rule
            </Button>
          </form>

          {(data?.items ?? []).length === 0 ? (
            <p className="px-4 text-xs text-muted">No rules yet: nothing is suggested from aliases.</p>
          ) : (
            <table className="w-full text-sm">
              <caption className="sr-only">
                Alias prefix rules with the radios each matches and suggests
              </caption>
              <thead>
                <tr className="border-b border-line text-left text-xs text-ink-2">
                  <th scope="col" className="px-4 py-2 font-medium">
                    Prefix
                  </th>
                  <th scope="col" className="px-2 py-2 font-medium">
                    System
                  </th>
                  <th scope="col" className="px-2 py-2 font-medium">
                    Suggests
                  </th>
                  <th scope="col" className="px-2 py-2 text-right font-medium">
                    <Tip label={HELP["admin.radios.prefix.matching"]}>
                      <span tabIndex={0}>Matching</span>
                    </Tip>
                  </th>
                  <th scope="col" className="px-2 py-2 text-right font-medium">
                    <Tip label={HELP["admin.radios.prefix.suggested"]}>
                      <span tabIndex={0}>Suggested</span>
                    </Tip>
                  </th>
                  <th scope="col" className="px-4 py-2">
                    <span className="sr-only">Actions</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {(data?.items ?? []).map((rule) => {
                  const suggests = [rule.agency_code ? agencyName(rule.agency_code) : null, rule.kind]
                    .filter(Boolean)
                    .join(" · ");
                  return (
                    <tr key={rule.id} className="border-b border-line last:border-0">
                      <th scope="row" className="px-4 py-2 text-left font-mono text-xs font-normal">
                        {rule.prefix}
                      </th>
                      <td className="px-2 py-2 text-xs text-ink-2">{rule.system_name ?? "All systems"}</td>
                      <td className="px-2 py-2 text-xs">{suggests}</td>
                      <td className="px-2 py-2 text-right tabular-nums text-ink-2">
                        {formatNumber(rule.matching)}
                      </td>
                      <td className="px-2 py-2 text-right tabular-nums">
                        {rule.suggested > 0 ? (
                          <Link
                            to={suggestedLink(rule)}
                            className="font-medium text-accent hover:underline"
                            aria-label={`${formatNumber(rule.suggested)} radios suggested by ${rule.prefix}`}
                          >
                            {formatNumber(rule.suggested)}
                          </Link>
                        ) : (
                          <span className="text-muted">0</span>
                        )}
                      </td>
                      <td className="whitespace-nowrap px-4 py-2 text-right">
                        <Button
                          tip={HELP["admin.radios.prefix.acceptAll"]}
                          size="iconSm"
                          variant="ghost"
                          disabled={rule.suggested === 0 || accept.isPending}
                          aria-label={`Accept every suggestion from ${rule.prefix}`}
                          onClick={() => acceptAll(rule.id, rule.prefix)}
                        >
                          <Check size={14} aria-hidden="true" />
                        </Button>
                        <Button
                          tip={HELP["admin.radios.prefix.delete"]}
                          size="iconSm"
                          variant="ghost"
                          disabled={remove.isPending}
                          aria-label={`Delete rule ${rule.prefix}`}
                          onClick={() =>
                            remove
                              .mutateAsync(rule.id)
                              .catch((error: unknown) =>
                                mutationErrorToast(error, "Could not delete the rule"),
                              )
                          }
                        >
                          <Trash2 size={14} aria-hidden="true" />
                        </Button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}

          {data ? (
            <div className="flex flex-wrap items-center gap-2 px-4 text-xs text-ink-2">
              <Tip label={HELP["admin.radios.prefix.county"]}>
                <span tabIndex={0}>
                  County-prefixed radio ids:{" "}
                  {data.county_prefix.enabled ? `on (${data.county_prefix.digits} digits)` : "off"}
                </span>
              </Tip>
              {data.county_prefix.suggested > 0 ? (
                <>
                  <Link
                    to="/radios?suggested=home_system"
                    className="font-medium text-accent hover:underline"
                  >
                    {formatNumber(data.county_prefix.suggested)} home systems suggested
                  </Link>
                  <Button
                    tip={HELP["admin.radios.prefix.acceptAll"]}
                    size="sm"
                    variant="ghost"
                    disabled={accept.isPending}
                    onClick={() => acceptAll("county_prefix", "the county prefix")}
                  >
                    <Check size={14} aria-hidden="true" /> Accept all
                  </Button>
                </>
              ) : null}
            </div>
          ) : null}
        </div>
      )}
    </Card>
  );
}
