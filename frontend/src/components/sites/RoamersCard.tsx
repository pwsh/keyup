import { useState } from "react";
import { Link } from "react-router";
import { useSiteRoamers } from "../../api/hooks";
import type { SiteRoamerGroup } from "../../api/types";
import { HELP } from "../../help/help";
import { formatNumber, formatRelative } from "../../lib/format";
import { Card, CardHeader } from "../ui/Card";
import { SkeletonText } from "../ui/Skeleton";
import { EmptyState, ErrorState } from "../ui/States";

const WINDOWS = [7, 30, 90] as const;

const KIND_LABEL: Record<SiteRoamerGroup["kind"], string> = {
  home: "Home system",
  roaming: "Roaming",
  local: "Local id only",
};

/** A P25 system id as the air writes it (hex), for a home system keyup has no row for. */
const p25System = (id: number | null): string =>
  id === null ? "Unknown system" : `System 0x${id.toString(16).toUpperCase()}`;

function groupName(group: SiteRoamerGroup): string {
  if (group.kind === "local") return "Home not on the air";
  return group.home_system_name ?? p25System(group.home_system_id);
}

/**
 * Who is heard at a site from somewhere else: the radios of the last few days counted by the
 * home system their ids carry, and the roaming ones listed. Heard only — an imported list's
 * report is not counted. Signed-in readers only (the API answers a guest 401).
 */
export function RoamersCard({ siteId }: { siteId: number }) {
  const [days, setDays] = useState<number>(30);
  const roamers = useSiteRoamers(siteId, days);
  const data = roamers.data;
  return (
    <Card>
      <CardHeader
        title="Roamers"
        hint={HELP["sites.roamers"]}
        actions={
          <fieldset className="flex gap-1">
            <legend className="sr-only">How far back</legend>
            {WINDOWS.map((value) => (
              <button
                key={value}
                type="button"
                aria-pressed={days === value}
                onClick={() => setDays(value)}
                className={
                  days === value
                    ? "rounded border border-accent bg-accent-soft px-1.5 py-0.5 text-[11px] text-accent-ink"
                    : "rounded border border-line px-1.5 py-0.5 text-[11px] text-ink-2 hover:bg-surface-2"
                }
              >
                {value} d
              </button>
            ))}
          </fieldset>
        }
      />
      {roamers.isLoading ? (
        <SkeletonText lines={4} className="p-4" />
      ) : roamers.error ? (
        <ErrorState error={roamers.error} onRetry={() => void roamers.refetch()} />
      ) : !data || data.radios === 0 ? (
        <EmptyState title="No radios heard here in that window" />
      ) : (
        <>
          <p className="border-b border-line px-4 py-2 text-xs text-ink-2">
            {formatNumber(data.radios)} radios heard in the last {data.days} days: {formatNumber(data.home)}{" "}
            homed here, {formatNumber(data.roaming)} roaming, {formatNumber(data.local)} heard by local id
            only.
            {data.system_p25 === null
              ? " This system's own P25 system id is not known, so every fully qualified id counts as roaming."
              : ""}
          </p>
          <table className="w-full text-left text-xs">
            <caption className="sr-only">
              Radios heard at this site, by the home system their ids carry
            </caption>
            <thead>
              <tr className="text-ink-2">
                <th scope="col" className="px-4 py-1.5 font-medium">
                  Home
                </th>
                <th scope="col" className="px-2 py-1.5 font-medium">
                  Kind
                </th>
                <th scope="col" className="px-2 py-1.5 text-right font-medium">
                  Radios
                </th>
                <th scope="col" className="px-4 py-1.5 text-right font-medium">
                  Last heard
                </th>
              </tr>
            </thead>
            <tbody>
              {data.groups.map((group) => (
                <tr
                  key={`${group.kind}-${group.wacn}-${group.home_system_id}`}
                  className="border-t border-line"
                >
                  <td className="px-4 py-1.5 text-ink">{groupName(group)}</td>
                  <td className="px-2 py-1.5 text-ink-2">{KIND_LABEL[group.kind]}</td>
                  <td className="px-2 py-1.5 text-right tabular-nums text-ink-2">
                    {formatNumber(group.radios)}
                  </td>
                  <td className="px-4 py-1.5 text-right text-muted">{formatRelative(group.last_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {data.roamers.length > 0 ? (
            <ul aria-label="Roaming radios" className="divide-y divide-line border-t border-line">
              {data.roamers.map((radio) => (
                <li key={radio.radio_pk}>
                  <Link
                    to={`/radios/${radio.radio_pk}`}
                    className="flex items-center gap-2 px-4 py-1.5 text-xs hover:bg-surface-2"
                  >
                    <span className="w-20 shrink-0 font-mono tabular-nums text-accent-ink">
                      {radio.radio_id}
                    </span>
                    <span className="min-w-0 flex-1 truncate text-ink">{radio.label ?? "—"}</span>
                    <span className="w-32 shrink-0 truncate text-ink-2">
                      {radio.home_system_name ?? p25System(radio.home_system_id)}
                    </span>
                    <span className="w-20 shrink-0 text-right text-muted">
                      {formatRelative(radio.last_at)}
                    </span>
                  </Link>
                </li>
              ))}
            </ul>
          ) : null}
        </>
      )}
    </Card>
  );
}
