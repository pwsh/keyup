import { lazy, type ReactNode, Suspense, useEffect, useState } from "react";
import { Link, Navigate, Route, Routes, useLocation, useNavigate } from "react-router";
import { useCurrentUser } from "./api/hooks";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { AppLayout } from "./components/layout/AppLayout";
import { Player } from "./components/player/Player";
import { ScannerFeed } from "./components/player/scannerFeed";
import { Button } from "./components/ui/Button";
import { inputClass } from "./components/ui/Field";
import { SkeletonText } from "./components/ui/Skeleton";
import { EmptyState } from "./components/ui/States";
import { Toaster } from "./components/ui/Toast";
import { TooltipProvider } from "./components/ui/Tooltip";
import { cn } from "./lib/cn";
import { usePublicSite } from "./lib/publicSite";
import { useDocumentTitle } from "./lib/useDocumentTitle";
import { useSignInStore } from "./state/auth";
import { watchSystemTheme } from "./state/theme";

// Every route is code-split; the charts (ECharts) are the heavy ones and only
// download when Statistics or a detail page is opened.
const Calls = lazy(() => import("./pages/Calls").then((m) => ({ default: m.Calls })));
const CallDetail = lazy(() => import("./pages/CallDetail").then((m) => ({ default: m.CallDetail })));
const SearchPage = lazy(() => import("./pages/SearchPage").then((m) => ({ default: m.SearchPage })));
const Live = lazy(() => import("./pages/Live").then((m) => ({ default: m.Live })));
const Talkgroups = lazy(() => import("./pages/Talkgroups").then((m) => ({ default: m.Talkgroups })));
const TalkgroupDetail = lazy(() =>
  import("./pages/TalkgroupDetail").then((m) => ({ default: m.TalkgroupDetail })),
);
const Radios = lazy(() => import("./pages/Radios").then((m) => ({ default: m.Radios })));
const Sites = lazy(() => import("./pages/Sites").then((m) => ({ default: m.Sites })));
const RadioDetail = lazy(() => import("./pages/RadioDetail").then((m) => ({ default: m.RadioDetail })));
const Units = lazy(() => import("./pages/Units").then((m) => ({ default: m.Units })));
const UnitDetail = lazy(() => import("./pages/UnitDetail").then((m) => ({ default: m.UnitDetail })));
const Personnel = lazy(() => import("./pages/Personnel").then((m) => ({ default: m.Personnel })));
const PersonDetail = lazy(() => import("./pages/PersonDetail").then((m) => ({ default: m.PersonDetail })));
const Stats = lazy(() => import("./pages/Stats").then((m) => ({ default: m.Stats })));
const Feeds = lazy(() => import("./pages/Feeds").then((m) => ({ default: m.Feeds })));
const Alerts = lazy(() => import("./pages/Alerts").then((m) => ({ default: m.Alerts })));
const Admin = lazy(() => import("./pages/Admin").then((m) => ({ default: m.Admin })));
const FeedStats = lazy(() => import("./pages/FeedStats").then((m) => ({ default: m.FeedStats })));
const Activity = lazy(() => import("./pages/Activity").then((m) => ({ default: m.Activity })));
const Help = lazy(() => import("./pages/Help").then((m) => ({ default: m.Help })));
const Login = lazy(() => import("./pages/Login").then((m) => ({ default: m.Login })));
const Home = lazy(() => import("./pages/Landing").then((m) => ({ default: m.Home })));
const Privacy = lazy(() => import("./pages/Privacy").then((m) => ({ default: m.Privacy })));

/**
 * A page a guest is not shown at all.
 *
 * Hiding the nav entry is not the guard — a typed URL, a bookmark or a shared link all
 * arrive at the route directly. So the roster, the site list and the alert rules send an
 * unauthenticated reader to the sign-in form, remembering where they were headed so
 * signing in lands them there rather than back at the calls. The answer to "who is this"
 * is a request in flight on the first paint, so nothing is decided while it is loading:
 * redirecting on a not-yet-known user would bounce the operator out of their own page.
 */
export function RequireAuth({ children, admin = false }: { children: ReactNode; admin?: boolean }) {
  const { user, isAdmin, isLoading } = useCurrentUser();
  const location = useLocation();
  const setRedirect = useSignInStore((state) => state.setRedirect);
  const destination = `${location.pathname}${location.search}`;

  useEffect(() => {
    if (!isLoading && user === null) setRedirect(destination);
  }, [isLoading, user, destination, setRedirect]);

  if (isLoading) return <SkeletonText lines={6} className="p-6" />;
  if (user === null) return <Navigate to="/login" replace />;
  if (admin && !isAdmin)
    return (
      <EmptyState
        title="Administrators only"
        hint="This page is for the archive's administrators. Ask one to give your account the admin scope."
      />
    );
  return <>{children}</>;
}

/**
 * The operator's pages — the activity log and the export feeds' statistics. A guest is
 * sent to sign in, like `RequireAuth`; a signed-in account without the admin scope is
 * told so rather than shown a page of 403s.
 */
export function RequireAdmin({ children }: { children: ReactNode }) {
  return <RequireAuth admin>{children}</RequireAuth>;
}

/**
 * The radio directory and the radio pages. Open to a guest only while the deployment's
 * `guest_radio_visibility` is `public` (the API answers 401 otherwise); a guest who
 * arrives by a link or a bookmark is sent to sign in, like `RequireAuth`.
 */
export function RequireRadioDirectory({ children }: { children: ReactNode }) {
  const { radioDirectory, isLoading } = useCurrentUser();
  if (isLoading) return <SkeletonText lines={6} className="p-6" />;
  if (radioDirectory) return <>{children}</>;
  return <RequireAuth>{children}</RequireAuth>;
}

/**
 * The not-found route: a heading, a tab title of its own, and a way forward — the latest
 * calls, or a search — rather than a list of directories a guest cannot open.
 */
function NotFound() {
  useDocumentTitle("Page not found");
  const navigate = useNavigate();
  const [q, setQ] = useState("");
  return (
    <div className="p-6">
      <h1 className="sr-only">Page not found</h1>
      <EmptyState
        title="Page not found"
        hint="The link may be old, or mistyped. The latest calls are one tap away, or search the transcripts."
        action={
          <div className="mt-3 flex w-full max-w-sm flex-col items-stretch gap-3">
            <Link
              to="/calls"
              className="inline-flex h-11 items-center justify-center rounded-md bg-accent-fill px-4 text-sm font-semibold text-white hover:bg-accent-hover"
            >
              Go to latest calls
            </Link>
            <form
              aria-label="Search the transcripts"
              onSubmit={(event) => {
                event.preventDefault();
                if (q.trim()) void navigate(`/search?q=${encodeURIComponent(q.trim())}`);
              }}
              className="flex gap-2"
            >
              <input
                type="search"
                value={q}
                onChange={(event) => setQ(event.target.value)}
                placeholder="Search the transcripts"
                aria-label="Search the transcripts"
                className={cn(inputClass, "h-11 min-w-0 flex-1")}
              />
              <Button tip="Search the transcripts" type="submit" className="h-11">
                Search
              </Button>
            </form>
          </div>
        }
      />
    </div>
  );
}

export function App() {
  // Keep following the OS theme while the reader has not picked one of their own.
  useEffect(watchSystemTheme, []);
  usePublicSite();

  return (
    <TooltipProvider>
      <AppLayout>
        <ErrorBoundary>
          <Suspense fallback={<SkeletonText lines={6} className="p-6" />}>
            <Routes>
              <Route path="/" element={<Home />} />
              <Route path="/privacy" element={<Privacy />} />
              <Route path="/calls" element={<Calls />} />
              <Route path="/calls/:id" element={<CallDetail />} />
              <Route path="/search" element={<SearchPage />} />
              <Route path="/live" element={<Live />} />
              <Route path="/talkgroups" element={<Talkgroups />} />
              <Route path="/talkgroups/:id" element={<TalkgroupDetail />} />
              <Route
                path="/radios"
                element={
                  <RequireRadioDirectory>
                    <Radios />
                  </RequireRadioDirectory>
                }
              />
              <Route
                path="/radios/:id"
                element={
                  <RequireRadioDirectory>
                    <RadioDetail />
                  </RequireRadioDirectory>
                }
              />
              <Route
                path="/units"
                element={
                  <RequireAuth>
                    <Units />
                  </RequireAuth>
                }
              />
              <Route
                path="/units/:id"
                element={
                  <RequireAuth>
                    <UnitDetail />
                  </RequireAuth>
                }
              />
              <Route
                path="/personnel"
                element={
                  <RequireAuth>
                    <Personnel />
                  </RequireAuth>
                }
              />
              <Route
                path="/personnel/:id"
                element={
                  <RequireAuth>
                    <PersonDetail />
                  </RequireAuth>
                }
              />
              <Route
                path="/sites"
                element={
                  <RequireAuth>
                    <Sites />
                  </RequireAuth>
                }
              />
              <Route path="/stats" element={<Stats />} />
              <Route path="/feeds" element={<Feeds />} />
              <Route
                path="/alerts"
                element={
                  <RequireAuth>
                    <Alerts />
                  </RequireAuth>
                }
              />
              <Route
                path="/admin"
                element={
                  <RequireAuth>
                    <Admin />
                  </RequireAuth>
                }
              />
              <Route
                path="/feed-stats"
                element={
                  <RequireAdmin>
                    <FeedStats />
                  </RequireAdmin>
                }
              />
              <Route
                path="/activity"
                element={
                  <RequireAdmin>
                    <Activity />
                  </RequireAdmin>
                }
              />
              <Route path="/help" element={<Help />} />
              <Route path="/login" element={<Login />} />
              <Route path="*" element={<NotFound />} />
            </Routes>
          </Suspense>
        </ErrorBoundary>
      </AppLayout>
      {/* One player for the whole app, so it keeps playing across navigation. */}
      <Player />
      <ScannerFeed />
      <Toaster />
    </TooltipProvider>
  );
}
