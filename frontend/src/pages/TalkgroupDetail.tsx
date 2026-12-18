import { ArrowLeft, Pencil, Radio } from "lucide-react";
import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router";
import { useAgencyLabel, useCalls, useCurrentUser, useTalkgroup, useTalkgroupStats } from "../api/hooks";
import { CallCards } from "../components/calls/CallsTable";
import { BarChart } from "../components/charts/BarChart";
import { EditTalkgroupDialog } from "../components/directory/EditTalkgroupDialog";
import { PageHeader } from "../components/layout/PageHeader";
import { Button } from "../components/ui/Button";
import { Card, CardHeader } from "../components/ui/Card";
import { StatusChip } from "../components/ui/Chip";
import { SkeletonText } from "../components/ui/Skeleton";
import { EmptyState, ErrorState } from "../components/ui/States";
import { Tip } from "../components/ui/Tooltip";
import { HELP } from "../help/help";
import { seriesColor } from "../lib/colors";
import { categoryLabel, formatDuration, formatNumber, hourLabel, talkgroupLabel } from "../lib/format";
import { usePlayerStore } from "../state/player";
import { useTheme } from "../state/theme";

/** One channel: its policies, its shape over the day, and who uses it. */
export function TalkgroupDetail() {
  const { id } = useParams();
  const talkgroupId = Number(id);
  const navigate = useNavigate();
  const mode = useTheme();
  const [editing, setEditing] = useState(false);
  const { canWrite, radioDirectory } = useCurrentUser();
  const agencyName = useAgencyLabel();

  const talkgroup = useTalkgroup(Number.isFinite(talkgroupId) ? talkgroupId : null);
  const stats = useTalkgroupStats(Number.isFinite(talkgroupId) ? talkgroupId : null);
  // The route carries the row's primary key, but `?talkgroup=` speaks the on-air tgid, so
  // the call list waits for the talkgroup itself rather than passing the id straight
  // through — a pk sent there used to match whichever unrelated channel had it as a tgid.
  const tgid = talkgroup.data?.tgid ?? null;
  const calls = useCalls({ talkgroup: tgid === null ? [] : [tgid], page_size: 100 }, tgid !== null);
  const select = usePlayerStore((state) => state.select);
  const togglePlay = usePlayerStore((state) => state.toggle);
  const currentId = usePlayerStore((state) => state.current?.id ?? null);
  const playingId = usePlayerStore((state) => (state.playing ? (state.current?.id ?? null) : null));
  const setQueue = usePlayerStore((state) => state.setQueue);

  const hourly = stats.data?.hourly ?? [];
  const topRadios = stats.data?.top_radios ?? [];

  if (talkgroup.isLoading) return <SkeletonText lines={8} className="p-6" />;
  if (talkgroup.error) return <ErrorState error={talkgroup.error} onRetry={() => void talkgroup.refetch()} />;
  if (!talkgroup.data) return <EmptyState title="Talkgroup not found" />;

  const detail = talkgroup.data;
  const items = calls.data?.items ?? [];
  const recent = items.slice(0, 50);

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PageHeader
        title={talkgroupLabel(detail)}
        description={`Talkgroup ${detail.tgid} on ${detail.group_name ?? "this system"} — ${formatNumber(detail.call_count)} calls recorded.`}
        actions={
          <>
            <Button tip="Go back" size="sm" variant="ghost" onClick={() => void navigate(-1)}>
              <ArrowLeft size={14} aria-hidden="true" /> Back
            </Button>
            {/* Only for someone who can edit; a guest was shown a disabled button. */}
            {canWrite ? (
              <Button tip={HELP["talkgroups.edit"]} size="sm" onClick={() => setEditing(true)}>
                <Pencil size={14} aria-hidden="true" /> Edit
              </Button>
            ) : null}
            <Link
              to={`/calls?talkgroup=${detail.tgid}&category=all`}
              className="inline-flex h-11 items-center rounded-md border border-line px-3 text-sm text-ink hover:bg-surface-2 md:h-8 md:px-2.5"
            >
              Show calls on this channel
            </Link>
            <Link
              to={`/live?talkgroup=${detail.tgid}&category=all`}
              className="inline-flex h-11 items-center gap-1.5 rounded-md bg-accent-fill px-3 text-sm font-medium text-white hover:bg-accent-hover md:h-8 md:px-2.5"
            >
              <Radio size={14} aria-hidden="true" /> Listen live
            </Link>
          </>
        }
      />

      <div className="min-h-0 flex-1 space-y-4 overflow-y-auto scrollbar-thin p-4 pb-40 md:p-6">
        <Card>
          <div className="flex flex-wrap gap-x-8 gap-y-3 p-4 text-sm">
            <Fact label="Category" help="talkgroups.table.category" value={categoryLabel(detail.category)} />
            <Fact label="Service tag" help="talkgroups.edit.serviceTag" value={detail.service_tag ?? "—"} />
            <Fact label="Agency" help="talkgroups.table.agency" value={agencyName(detail.agency_code)} />
            {/* Queue priority and retention are how this archive is run, not facts about
                the channel: a guest is shown what the channel is and how much was heard. */}
            {canWrite ? (
              <>
                <Fact label="Priority" help="talkgroups.table.priority" value={String(detail.priority)} />
                <Fact
                  label="Transcription"
                  help="talkgroups.table.transcribe"
                  value={
                    detail.transcribe
                      ? `On, for calls over ${detail.transcribe_min_seconds}s`
                      : "Off for this channel"
                  }
                />
                <Fact
                  label="Retention"
                  help="talkgroups.edit.retention"
                  value={detail.retention_days ? `${detail.retention_days} days` : "Archive default"}
                />
              </>
            ) : null}
            <Fact
              label="Audio"
              help="talkgroups.detail.stats"
              value={formatDuration(stats.data?.audio_seconds ?? null)}
            />
            {detail.is_hidden ? <StatusChip status="skipped" tip={HELP["talkgroups.edit.hidden"]} /> : null}
          </div>
        </Card>

        <div className="grid gap-4 lg:grid-cols-2">
          <BarChart
            title="Calls per hour of the day"
            tip={HELP["talkgroups.detail.stats"]}
            labels={hourly.map((point) => hourLabel(point.hour))}
            values={hourly.map((point) => point.count)}
            color={seriesColor(detail.alias ?? "tg", mode)}
            seriesName="Calls"
            isLoading={stats.isLoading}
            isEmpty={hourly.every((point) => point.count === 0)}
            filename={`${detail.alias}-by-hour`}
            data={{
              headers: ["Hour", "Calls"],
              rows: hourly.map((point) => [hourLabel(point.hour), point.count]),
            }}
          />
          {radioDirectory ? (
            <BarChart
              title="Top radios"
              tip={HELP["talkgroups.detail.topRadios"]}
              labels={topRadios.map((radio) => radio.label)}
              values={topRadios.map((radio) => radio.count)}
              color={seriesColor("radios", mode)}
              seriesName="Calls"
              horizontal
              isLoading={stats.isLoading}
              isEmpty={topRadios.length === 0}
              filename={`${detail.alias}-top-radios`}
              data={{
                headers: ["Radio", "Calls"],
                rows: topRadios.map((radio) => [radio.label, radio.count]),
              }}
            />
          ) : null}
        </div>

        <Card>
          <CardHeader title="Recent calls" hint={HELP["talkgroups.detail.calls"]} />
          {calls.isLoading ? (
            <SkeletonText lines={6} className="p-4" />
          ) : items.length === 0 ? (
            <EmptyState title="Nothing recorded on this channel yet" />
          ) : (
            // The shared call card: channel, time, radio and what was said, with the play mark.
            <CallCards
              calls={recent}
              selectedId={currentId}
              playingId={playingId}
              onSelect={(call) => {
                setQueue(recent);
                select(call);
              }}
              onTogglePlay={togglePlay}
              label="Recent calls"
            />
          )}
        </Card>
      </div>

      {canWrite ? <EditTalkgroupDialog talkgroup={detail} open={editing} onOpenChange={setEditing} /> : null}
    </div>
  );
}

function Fact({ label, help, value }: { label: string; help: keyof typeof HELP; value: string }) {
  return (
    <Tip label={HELP[help]}>
      <div tabIndex={0}>
        <p className="text-xs text-muted">{label}</p>
        <p className="text-ink">{value}</p>
      </div>
    </Tip>
  );
}
