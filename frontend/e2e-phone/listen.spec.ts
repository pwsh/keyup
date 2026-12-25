import { expect, type Page, test, type WebSocketRoute } from "@playwright/test";

const call = (id: number) => ({
  id,
  kind: "group",
  talkgroup_id: 1,
  tgid: 100,
  talkgroup_alias: `Channel ${id}`,
  duration_s: 1,
  started_at: new Date(Date.now() + id).toISOString(),
  transcript_status: "pending",
  transcript_quality: "good",
  audio_state: "present",
  ingest_priority: "live",
});

/** Opens Live with its socket in the test's hands. */
async function openLive(page: Page): Promise<(id: number) => Promise<void>> {
  await page.request.get("/reset");
  let socket: WebSocketRoute | undefined;
  await page.routeWebSocket(/\/api\/live/, (route) => {
    socket = route;
    route.onMessage(() => route.send(JSON.stringify({ type: "filter.ok", heartbeat_s: 15 })));
  });
  await page.goto("/live");
  await expect.poll(() => socket !== undefined).toBe(true);
  return async (id) => {
    await page.request.get(`/announce/${id}`);
    socket?.send(JSON.stringify({ type: "call.new", call: call(id) }));
  };
}

/** Every call the audio element really played to its end, from the page itself. */
async function recordEnded(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const ended: string[] = [];
    Object.assign(window, { ended });
    document.addEventListener(
      "ended",
      (event) => ended.push((event.target as HTMLAudioElement).currentSrc),
      true,
    );
  });
}

const endedIds = (page: Page) =>
  page.evaluate(() =>
    (window as unknown as { ended: string[] }).ended
      .map((src) => /calls\/(\d+)\//.exec(src)?.[1])
      .filter((id) => id !== undefined)
      .map(Number),
  );

test("one tap, then every new call plays, in order and processed", async ({ page }) => {
  await recordEnded(page);
  const announce = await openLive(page);
  // The only tap: from here on nothing the listener does may be needed.
  await page.getByRole("switch", { name: "Auto-play new calls" }).tap();

  await announce(1);
  await announce(2);
  await announce(3);

  await expect.poll(() => endedIds(page), { timeout: 40_000 }).toEqual([1, 2, 3]);
  const served = (await (await page.request.get("/requests")).json()) as { id: number; copy: string }[];
  expect(served.filter((entry) => entry.copy !== "processed")).toEqual([]);
});

test("auto-play carries on after leaving the Live page", async ({ page }) => {
  await recordEnded(page);
  const announce = await openLive(page);
  await page.getByRole("switch", { name: "Auto-play new calls" }).tap();
  await announce(1);
  await expect.poll(() => endedIds(page)).toEqual([1]);

  await page.evaluate(() => {
    history.pushState({}, "", "/help");
    dispatchEvent(new PopStateEvent("popstate"));
  });
  await expect(page.getByRole("heading", { level: 1, name: "Help" })).toBeVisible();
  await page.waitForTimeout(500); // the feed at the app root connects
  await announce(2);
  await expect.poll(() => endedIds(page)).toEqual([1, 2]);
});
