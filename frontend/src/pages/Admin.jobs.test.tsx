import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as client from "../api/client";
import { apiPost } from "../api/client";
import { renderWithProviders } from "../test/render";
import { Admin } from "./Admin";

async function signInAsAdmin(): Promise<void> {
  await apiPost("/auth/login", { username: "alex", password: "hunter2" });
}

/** Pretend the archive holds `total` failed jobs, more than the one page the table loads. */
function failedTotal(total: number): void {
  const real = client.apiGet;
  vi.spyOn(client, "apiGet").mockImplementation(((
    path: string,
    params?: client.QueryParams,
    signal?: AbortSignal,
  ) => {
    const status = params?.status;
    if (path === "/admin/jobs" && Array.isArray(status) && status.length === 1 && status[0] === "failed") {
      return Promise.resolve({ items: [], total, page: 1, page_size: 1, next_cursor: null });
    }
    return real(path, params, signal);
  }) as typeof client.apiGet);
}

function requeueBodies(post: { mock: { calls: unknown[][] } }): unknown[] {
  return post.mock.calls.filter((call) => call[0] === "/admin/jobs/requeue").map((call) => call[1]);
}

/**
 * The "Requeue N failed" button used to send the ids of the failed jobs on the loaded
 * page — at most 100 — so a 297-job outage took three clicks and the label undercounted.
 */
describe("requeueing failed transcription jobs", () => {
  afterEach(() => vi.restoreAllMocks());

  it("requeues every failed job, not the loaded page, and says how many", async () => {
    await signInAsAdmin();
    failedTotal(297);
    const post = vi.spyOn(client, "apiPost");
    const user = userEvent.setup();
    renderWithProviders(<Admin />, "/admin?tab=transcription");

    await user.click(await screen.findByRole("button", { name: /Requeue 297 failed/ }));

    await waitFor(() => expect(requeueBodies(post)).toHaveLength(1));
    const body = requeueBodies(post)[0] as Record<string, unknown> | undefined;
    expect(body?.job_ids).toBeUndefined();
  });

  it("asks before requeueing more than a thousand", async () => {
    await signInAsAdmin();
    failedTotal(2500);
    const post = vi.spyOn(client, "apiPost");
    const user = userEvent.setup();
    renderWithProviders(<Admin />, "/admin?tab=transcription");

    await user.click(await screen.findByRole("button", { name: /Requeue 2,500 failed/ }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Requeue 2,500 failed jobs?")).toBeInTheDocument();
    expect(requeueBodies(post)).toHaveLength(0);

    await user.click(within(dialog).getByRole("button", { name: "Requeue all" }));
    await waitFor(() => expect(requeueBodies(post)).toHaveLength(1));
    expect((requeueBodies(post)[0] as Record<string, unknown> | undefined)?.job_ids).toBeUndefined();
  });
});
