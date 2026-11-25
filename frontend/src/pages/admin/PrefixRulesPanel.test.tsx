/**
 * Admin → Radios: the alias prefix rules panel (P4), the Radios page's "Suggested" cell and
 * its `?suggested=` filter. Rules list with live counts and a link to the suggested radios;
 * accepting a rule's suggestions in bulk; deleting; the county convention's state; the
 * cell's accept / reject for one radio. Synthetic prefixes only.
 */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import * as client from "../../api/client";
import { apiPost } from "../../api/client";
import { RADIOS } from "../../api/mock/dataset";
import type { PrefixRuleList, Radio } from "../../api/types";
import { radioSuggestions, SuggestionCell } from "../../components/directory/SuggestionCell";
import { renderWithProviders } from "../../test/render";
import { Radios } from "../Radios";
import { PrefixRulesPanel, suggestedLink } from "./PrefixRulesPanel";

vi.mock("../../lib/useMediaQuery", () => ({ useMediaQuery: () => true }));

const signIn = () => apiPost("/auth/login", { username: "alex", password: "hunter2" });

const LIST: PrefixRuleList = {
  items: [
    {
      id: 7,
      system_id: null,
      system_name: null,
      prefix: "ZZ-",
      agency_code: null,
      kind: "mobile",
      notes: null,
      created_by: "tests",
      created_at: "2026-11-11T00:00:00Z",
      matching: 12,
      suggested: 3,
    },
  ],
  county_prefix: { enabled: true, digits: 2, suggested: 5 },
  suggested: { agency: 0, kind: 3, home_system: 5 },
};

function stubRules() {
  const real = client.apiGet;
  const get = vi.spyOn(client, "apiGet");
  get.mockImplementation((path, params, signal) =>
    path === "/admin/radios/prefix-rules" ? Promise.resolve(LIST as never) : real(path, params, signal),
  );
  return get;
}

describe("suggestedLink", () => {
  it("opens the Radios page on the field the rule suggests", () => {
    expect(suggestedLink({ agency_code: "AGY_A", kind: null })).toBe("/radios?suggested=agency");
    expect(suggestedLink({ agency_code: null, kind: "mobile" })).toBe("/radios?suggested=kind");
  });
});

describe("the prefix rules panel", () => {
  it("lists each rule with its live counts and the county convention", async () => {
    await signIn();
    const get = stubRules();
    renderWithProviders(<PrefixRulesPanel />);
    const table = await screen.findByRole("table", { name: /Alias prefix rules/ });
    const row = within(table).getByRole("rowheader", { name: "ZZ-" }).closest("tr") as HTMLElement;
    expect(within(row).getByText("mobile")).toBeInTheDocument();
    expect(within(row).getByText("All systems")).toBeInTheDocument();
    expect(within(row).getByText("12")).toBeInTheDocument();
    expect(within(row).getByRole("link", { name: /3 radios suggested by ZZ-/ })).toHaveAttribute(
      "href",
      "/radios?suggested=kind",
    );
    expect(screen.getByText(/on \(2 digits\)/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /5 home systems suggested/ })).toHaveAttribute(
      "href",
      "/radios?suggested=home_system",
    );
    // Nothing can be added without a prefix and something to suggest.
    expect(screen.getByRole("button", { name: /Add rule/ })).toBeDisabled();
    get.mockRestore();
  });

  it("accepts a rule's suggestions in bulk and deletes a rule", async () => {
    await signIn();
    const get = stubRules();
    const post = vi.spyOn(client, "apiPost");
    const del = vi.spyOn(client, "apiDelete").mockResolvedValue(undefined as never);
    renderWithProviders(<PrefixRulesPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Accept every suggestion from ZZ-" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/admin/radios/suggestions/accept", { rule_id: 7 }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Delete rule ZZ-" }));
    await waitFor(() => expect(del).toHaveBeenCalledWith("/admin/radios/prefix-rules/7"));
    get.mockRestore();
    post.mockRestore();
    del.mockRestore();
  });

  it("tells a non-admin it is for admins", () => {
    renderWithProviders(<PrefixRulesPanel isAdmin={false} />);
    expect(screen.getByText("Admins only")).toBeInTheDocument();
  });
});

/** A radio from the demo archive, which carries no suggestions of its own. */
const PLAIN = RADIOS[0] as Radio;
const SUGGESTED: Radio = {
  ...PLAIN,
  agency_suggested: "AGY_A",
  kind_suggested: "mobile",
  home_system_suggested: null,
  suggestion_meta: {
    agency: {
      rule_id: 7,
      rule: "prefix ZZ-",
      evidence: "alias 'ZZ-E1' starts with 'ZZ-'",
      confidence: "high",
    },
  },
};

describe("the Suggested cell", () => {
  it("lists the radio's suggestions in order", () => {
    expect(radioSuggestions(SUGGESTED)).toEqual([
      { field: "agency", value: "AGY_A" },
      { field: "kind", value: "mobile" },
    ]);
    expect(radioSuggestions(PLAIN)).toEqual([]);
  });

  it("accepts and rejects one field of one radio for an admin", async () => {
    await signIn();
    const post = vi.spyOn(client, "apiPost");
    renderWithProviders(<SuggestionCell radio={SUGGESTED} isAdmin agencyName={(code) => `name ${code}`} />);
    expect(screen.getByText("Agency: name AGY_A")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Accept Agency: name AGY_A/ }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/admin/radios/suggestions/accept", {
        ids: [SUGGESTED.id],
        fields: ["agency"],
      }),
    );
    // One decision at a time: the buttons wait for the first to finish.
    const reject = screen.getByRole("button", { name: /Reject Kind: mobile/ });
    await waitFor(() => expect(reject).toBeEnabled());
    fireEvent.click(reject);
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/admin/radios/suggestions/reject", {
        ids: [SUGGESTED.id],
        fields: ["kind"],
      }),
    );
    post.mockRestore();
  });

  it("shows no buttons to a reader who is not an admin, and a dash when there is nothing", () => {
    const { unmount } = renderWithProviders(
      <SuggestionCell radio={SUGGESTED} isAdmin={false} agencyName={(code) => String(code)} />,
    );
    expect(screen.getByText("Kind: mobile")).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    unmount();
    renderWithProviders(<SuggestionCell radio={PLAIN} isAdmin agencyName={(code) => String(code)} />);
    expect(screen.getByText("—")).toBeInTheDocument();
  });
});

describe("the Radios page suggested filter", () => {
  it("sends the field for a signed-in reader and offers to clear it", async () => {
    await signIn();
    const get = vi.spyOn(client, "apiGet");
    renderWithProviders(<Radios />, "/radios?suggested=home_system");
    expect(await screen.findByRole("button", { name: /Suggested: home system/ })).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith(
      "/radios",
      expect.objectContaining({ suggested: ["home_system"] }),
      expect.anything(),
    );
    expect(await screen.findByRole("columnheader", { name: "Suggested" })).toBeInTheDocument();
    get.mockRestore();
  });
});
