import { screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { useSignInStore } from "./state/auth";
import { renderWithProviders } from "./test/render";

const auth = vi.hoisted(() => ({
  user: null as { id: number; username: string; is_admin: boolean } | null,
  loading: false,
  radioDirectory: true,
}));

vi.mock("./api/hooks", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./api/hooks")>()),
  useCurrentUser: () => ({
    user: auth.user,
    canWrite: auth.user !== null,
    isAdmin: auth.user?.is_admin === true,
    isLoading: auth.loading,
    // `public` for anybody signed in; for a guest, the deployment's guest_radio_visibility.
    radioDirectory: auth.user !== null || auth.radioDirectory,
    radioVisibility: auth.user !== null || auth.radioDirectory ? "public" : "on_air_only",
    guestRadioVisibility: auth.radioDirectory ? "public" : "on_air_only",
  }),
}));

beforeEach(() => {
  auth.user = null;
  auth.loading = false;
  auth.radioDirectory = true;
});

/**
 * The roster, the site list and the alert rules are hidden from a guest's navigation —
 * but a nav that omits a link is not a lock: a bookmark, a shared URL or a typed path
 * all arrive at the route directly. These are about that second half.
 */
describe("the guarded routes", () => {
  for (const path of ["/units", "/personnel", "/sites", "/alerts", "/units/1", "/personnel/1"]) {
    it(`sends a guest from ${path} to the sign-in form`, async () => {
      renderWithProviders(<App />, path);
      expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
      // …and remembers where they were going, so signing in lands there rather than
      // dumping them back on the calls.
      expect(useSignInStore.getState().redirectTo).toBe(path);
    });
  }

  it("lets a signed-in operator through", async () => {
    auth.user = { id: 1, username: "dispatch", is_admin: true };
    renderWithProviders(<App />, "/units");
    expect(await screen.findByRole("heading", { name: "Units" })).toBeInTheDocument();
  });

  it("decides nothing while the session is still being resolved", () => {
    // `GET /auth/me` is in flight on the first paint. Treating "not yet known" as
    // "anonymous" would bounce the operator out of their own page on every reload.
    auth.loading = true;
    renderWithProviders(<App />, "/units");
    expect(screen.queryByRole("heading", { name: "Sign in" })).not.toBeInTheDocument();
    expect(useSignInStore.getState().redirectTo).toBeNull();
  });

  it("leaves the public pages public", async () => {
    renderWithProviders(<App />, "/talkgroups");
    expect(await screen.findByRole("heading", { name: "Talkgroups" })).toBeInTheDocument();
  });
});

/**
 * `guest_radio_visibility` other than `public` keeps the radio directory from a guest: the
 * API answers 401, so the SPA hides the way in and sends a guest who arrives anyway to
 * sign in rather than rendering a page of errors.
 */
describe("the radio pages", () => {
  for (const path of ["/radios", "/radios/1"]) {
    it(`sends a guest from ${path} to sign in while the directory is closed to guests`, async () => {
      auth.radioDirectory = false;
      renderWithProviders(<App />, path);
      expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
      expect(useSignInStore.getState().redirectTo).toBe(path);
    });
  }

  it("hides the Radios navigation from that guest", async () => {
    auth.radioDirectory = false;
    renderWithProviders(<App />, "/talkgroups");
    expect(await screen.findByRole("heading", { name: "Talkgroups" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /^Radios$/ })).not.toBeInTheDocument();
  });

  it("keeps the directory open to a guest while it is public", async () => {
    renderWithProviders(<App />, "/radios");
    expect(await screen.findByRole("heading", { name: "Radios" })).toBeInTheDocument();
    expect(screen.getAllByRole("link", { name: /Radios/ }).length).toBeGreaterThan(0);
  });

  it("keeps it open to a signed-in reader whatever guests are shown", async () => {
    auth.radioDirectory = false;
    auth.user = { id: 1, username: "dispatch", is_admin: false };
    renderWithProviders(<App />, "/radios");
    expect(await screen.findByRole("heading", { name: "Radios" })).toBeInTheDocument();
  });
});

describe("the not-found page (review 2026-12-09 #21)", () => {
  it("offers the latest calls and a search instead of a list of directories", async () => {
    renderWithProviders(<App />, "/no-such-page");
    expect(await screen.findByRole("link", { name: "Go to latest calls" })).toHaveAttribute("href", "/calls");
    expect(screen.getByRole("searchbox", { name: "Search the transcripts" })).toBeInTheDocument();
    expect(screen.queryByText(/personnel and site directories/)).not.toBeInTheDocument();
  });
});
