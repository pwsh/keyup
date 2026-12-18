/**
 * A proxy in front of keyup (a CDN's firewall rule on the public hostname) can refuse the
 * admin API with its own 401/403 page. That is not keyup saying "sign in" or "not your
 * role", and the UI must not say so either.
 */
import { screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ErrorState } from "../components/ui/States";
import { BackendsTab } from "../pages/admin/SttBackendsTab";
import { renderWithProviders } from "../test/render";
import * as client from "./client";
import {
  ApiError,
  describeError,
  PROXY_BLOCKED_GENERIC_MESSAGE,
  PROXY_BLOCKED_MESSAGE,
  readError,
} from "./client";

afterEach(() => vi.restoreAllMocks());

const html = (status: number) =>
  new Response("<!DOCTYPE html><title>Attention Required!</title>", {
    status,
    statusText: status === 403 ? "Forbidden" : "Unauthorized",
    headers: { "content-type": "text/html; charset=UTF-8" },
  });

const json = (status: number, detail: string) =>
  new Response(JSON.stringify({ detail }), {
    status,
    statusText: status === 403 ? "Forbidden" : "Unauthorized",
    headers: { "content-type": "application/json" },
  });

describe("readError", () => {
  it("marks a 403 or 401 that is not keyup's JSON as blocked by a proxy", async () => {
    expect((await readError(html(403), "/api/admin/x")).proxyBlocked).toBe(true);
    expect((await readError(html(401), "/api/admin/x")).proxyBlocked).toBe(true);
  });

  it("leaves keyup's own JSON refusals alone", async () => {
    const error = await readError(json(403, "admin role required"), "/api/admin/x");
    expect(error.proxyBlocked).toBe(false);
    expect(error.detail).toBe("admin role required");
    expect((await readError(json(401, "not signed in"), "/api/x")).proxyBlocked).toBe(false);
  });

  it("does not mark other statuses", async () => {
    const page = new Response("<html>bad gateway</html>", {
      status: 502,
      headers: { "content-type": "text/html" },
    });
    expect((await readError(page, "/api/x")).proxyBlocked).toBe(false);
  });
});

describe("what the reader is told", () => {
  const blocked = new ApiError("403 Forbidden", 403, "/api/admin/x", "Forbidden", undefined, true);
  const refused = new ApiError("403 Forbidden", 403, "/api/admin/x", "admin role required");

  it("names the address, not the account, when a proxy blocked it", () => {
    expect(describeError(blocked).message).toBe(PROXY_BLOCKED_MESSAGE);
    expect(PROXY_BLOCKED_MESSAGE).toBe(
      "This address blocks the admin API. Open the admin pages from the internal address instead.",
    );
    renderWithProviders(<ErrorState error={blocked} />);
    expect(screen.getByText(PROXY_BLOCKED_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByText(/does not have permission/)).not.toBeInTheDocument();
  });

  it("does not talk about the admin API when another route was blocked", () => {
    const calls = new ApiError("403 Forbidden", 403, "/api/calls?page=1", "Forbidden", undefined, true);
    expect(PROXY_BLOCKED_GENERIC_MESSAGE).toBe("This address's proxy blocked the request.");
    expect(describeError(calls).message).toBe(PROXY_BLOCKED_GENERIC_MESSAGE);
    // A path that merely contains the word is not the admin API.
    const lookalike = new ApiError("403", 403, "/api/talkgroups?q=admin/x", "", undefined, true);
    expect(describeError(lookalike).message).toBe(PROXY_BLOCKED_GENERIC_MESSAGE);
  });

  it("uses the admin sentence for every admin route", () => {
    for (const url of ["/api/admin/stt", "/api/admin", "/api/admin?x=1"]) {
      const error = new ApiError("403", 403, url, "", undefined, true);
      expect(describeError(error).message, url).toBe(PROXY_BLOCKED_MESSAGE);
    }
  });

  it("keeps the permission sentence for keyup's own 403", () => {
    expect(describeError(refused).message).toBe("Your account does not have permission for this.");
  });

  it("says so on the backends tab instead of asking for an admin session", async () => {
    vi.spyOn(client, "apiGet").mockRejectedValue(blocked);
    renderWithProviders(<BackendsTab />, "/admin?tab=backends");
    expect(await screen.findByText(PROXY_BLOCKED_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByText("Backend health needs an admin session")).not.toBeInTheDocument();
  });

  it("still asks for an admin session on keyup's own 403", async () => {
    vi.spyOn(client, "apiGet").mockRejectedValue(refused);
    renderWithProviders(<BackendsTab />, "/admin?tab=backends");
    expect(await screen.findByText("Backend health needs an admin session")).toBeInTheDocument();
  });
});
