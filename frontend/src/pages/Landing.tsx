import { Radio } from "lucide-react";
import { useMemo } from "react";
import { Link, Navigate } from "react-router";
import { useCalls, useCurrentUser } from "../api/hooks";
import { CallCards } from "../components/calls/CallsTable";
import { Card, CardHeader } from "../components/ui/Card";
import { SkeletonRows } from "../components/ui/Skeleton";
import { isPublicHost, publicSite } from "../lib/publicSite";
import { useDocumentTitle } from "../lib/useDocumentTitle";
import { DEFAULT_LISTEN_CATEGORIES, presetRange } from "../state/filters";
import { usePlayerStore } from "../state/player";

const LINK = "text-accent-ink hover:underline";

/** How many of the newest calls the front page plays from. */
const LATEST = 5;

/** The public host's front page; everywhere else, and for a signed-in reader, the calls. */
export function Home() {
  const { user, isLoading } = useCurrentUser();
  if (!isPublicHost() || (!isLoading && user !== null)) return <Navigate to="/calls" replace />;
  return <Landing />;
}

/**
 * What a visitor from a search engine lands on: the radio first (Listen live and the
 * newest calls, playable where they are), then the words that say what the site is. The
 * words are static markup, because the shell is all a crawler indexes; the calls are
 * drawn in the browser.
 */
function Landing() {
  const { name, description } = publicSite();
  useDocumentTitle(name);
  return (
    <div className="px-4 py-4 md:px-6 md:py-6">
      <div className="max-w-2xl">
        <h1 className="text-lg font-semibold text-ink md:text-xl">{name}</h1>
        {description ? <p className="mt-1 text-sm text-ink-2">{description}</p> : null}
        <Link
          to="/live"
          className="mt-4 inline-flex h-11 items-center gap-2 rounded-md bg-accent-fill px-5 text-base font-semibold text-white hover:bg-accent-hover"
        >
          <Radio size={18} aria-hidden="true" />
          Listen live
        </Link>

        <LatestCalls />

        <div className="mt-6 space-y-4">
          <p>
            Calls on the county's trunked radio system are recorded here as they happen, labelled by talkgroup
            and transcribed by software.
          </p>
          <ul className="list-disc space-y-1 pl-5">
            <li>
              <Link className={LINK} to="/calls">
                Browse recent calls
              </Link>
            </li>
            <li>
              <Link className={LINK} to="/talkgroups">
                Talkgroups
              </Link>
            </li>
            <li>
              <Link className={LINK} to="/stats">
                Statistics
              </Link>
            </li>
            <li>
              <Link className={LINK} to="/help">
                Help
              </Link>
            </li>
          </ul>
          <p>
            An independent site, not affiliated with any government agency. Do not rely on it in an emergency:
            call 911.
          </p>
          <p>
            <Link className={LINK} to="/privacy">
              Privacy and removal requests
            </Link>
          </p>
        </div>
      </div>
    </div>
  );
}

/** The newest calls on the deployment's default listen, each a card that plays in place. */
function LatestCalls() {
  const { defaultListenCategories } = useCurrentUser();
  const categories = defaultListenCategories ?? DEFAULT_LISTEN_CATEGORIES;
  // The last day only, like a bare /calls: newest first over the whole archive is a
  // question the front page has no reason to ask.
  const from = useMemo(() => presetRange("24h")?.from, []);
  const calls = useCalls({
    page_size: LATEST,
    sort: "-started_at",
    has_audio: true,
    ...(from ? { date_from: from } : {}),
    ...(categories.length ? { category: [...categories] } : {}),
  });
  const items = calls.data?.items ?? [];
  const selectedId = usePlayerStore((state) => state.current?.id ?? null);
  const playingId = usePlayerStore((state) => (state.playing ? (state.current?.id ?? null) : null));
  const select = usePlayerStore((state) => state.select);
  const togglePlay = usePlayerStore((state) => state.toggle);
  const setQueue = usePlayerStore((state) => state.setQueue);

  // Nothing to play (an error, or a quiet day): no card, rather than an empty one.
  if (calls.error || (!calls.isLoading && items.length === 0)) return null;
  return (
    <Card className="mt-5">
      <CardHeader
        title="Latest calls"
        actions={
          <Link to="/calls" className="text-xs text-accent-ink hover:underline">
            All calls
          </Link>
        }
      />
      {calls.isLoading ? (
        <SkeletonRows rows={LATEST} label="Loading the latest calls" className="px-3" />
      ) : (
        <CallCards
          calls={items}
          selectedId={selectedId}
          playingId={playingId}
          // The queue becomes these calls only when one is played: opening the page must
          // not take over the list a listener with Continuous on is working through.
          onSelect={(call) => {
            setQueue(items);
            select(call);
          }}
          onTogglePlay={togglePlay}
          label="Latest calls"
        />
      )}
    </Card>
  );
}
