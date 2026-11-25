/**
 * Admin → Radios: the suspect-alias panel (P8), and the Radios page's `?flag=` filter it
 * links to. Counts come from the report; each links to `/radios?flag=<rule>`; a rule
 * that is switched off says so; the Radios page sends `flag` only for a signed-in reader.
 */
import { screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import * as client from "../../api/client";
import { apiPost } from "../../api/client";
import type { SuspectAliasReport } from "../../api/types";
import { SUSPECT_RULES } from "../../api/types";
import { renderWithProviders } from "../../test/render";
import { Radios } from "../Radios";
import { flagLink, SuspectAliasesPanel } from "./SuspectAliasesPanel";

vi.mock("../../lib/useMediaQuery", () => ({ useMediaQuery: () => true }));

const signIn = () => apiPost("/auth/login", { username: "alex", password: "hunter2" });

const REPORT: SuspectAliasReport = {
  rules: SUSPECT_RULES.map((rule) => ({
    rule,
    label: `label ${rule}`,
    available: rule !== "county_prefix_mismatch",
    count: rule === "shared_alias" ? 14 : rule === "test_keyword" ? 0 : 2,
    note: rule === "county_prefix_mismatch" ? "needs the county-prefix convention" : null,
  })),
  items: [],
  total: 20,
  page: 1,
  page_size: 1,
};

describe("flagLink", () => {
  it("opens the Radios page on the rule, and the system when one is picked", () => {
    expect(flagLink("head7", "")).toBe("/radios?flag=head7");
    expect(flagLink("shared_alias", "3")).toBe("/radios?flag=shared_alias&system=3");
  });
});

describe("the suspect-alias panel", () => {
  it("lists every rule's count as a link to the flagged radios", async () => {
    await signIn();
    const real = client.apiGet;
    const get = vi.spyOn(client, "apiGet");
    get.mockImplementation((path, params, signal) =>
      path === "/admin/radios/suspect-aliases"
        ? Promise.resolve(REPORT as never)
        : real(path, params, signal),
    );
    renderWithProviders(<SuspectAliasesPanel />);

    const table = await screen.findByRole("table", { name: /suspect-alias rule/ });
    const shared = within(table).getByRole("link", { name: /14 radios: label shared_alias/ });
    expect(shared).toHaveAttribute("href", "/radios?flag=shared_alias");
    expect(within(table).getAllByRole("rowheader")).toHaveLength(SUSPECT_RULES.length);
    // Off, with the reason; and nothing to link to at zero.
    const county = within(table).getByRole("rowheader", { name: /county_prefix_mismatch/ });
    expect(county).toHaveTextContent("needs the county-prefix convention");
    expect(within(county.closest("tr") as HTMLElement).getByText("off")).toBeInTheDocument();
    expect(within(table).queryByRole("link", { name: /label test_keyword/ })).not.toBeInTheDocument();
    expect(get).toHaveBeenCalledWith(
      "/admin/radios/suspect-aliases",
      expect.objectContaining({ page_size: 1 }),
      expect.anything(),
    );
    expect(screen.getByRole("link", { name: "CSV" })).toHaveAttribute(
      "href",
      "/api/admin/radios/suspect-aliases.csv",
    );
    get.mockRestore();
  });

  it("tells a non-admin it is for admins", () => {
    renderWithProviders(<SuspectAliasesPanel isAdmin={false} />);
    expect(screen.getByText("Admins only")).toBeInTheDocument();
  });
});

describe("the Radios page flag filter", () => {
  it("sends the rule for a signed-in reader and offers to clear it", async () => {
    await signIn();
    const get = vi.spyOn(client, "apiGet");
    renderWithProviders(<Radios />, "/radios?flag=numeric_only&system=1");
    expect(await screen.findByRole("button", { name: /Suspect: numeric_only/ })).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith(
      "/radios",
      expect.objectContaining({ flag: ["numeric_only"], system: 1 }),
      expect.anything(),
    );
    get.mockRestore();
  });

  it("ignores an unknown rule", async () => {
    await signIn();
    const get = vi.spyOn(client, "apiGet");
    renderWithProviders(<Radios />, "/radios?flag=bogus");
    await screen.findByRole("table");
    expect(screen.queryByRole("button", { name: /Suspect:/ })).not.toBeInTheDocument();
    const radioCalls = get.mock.calls.filter(([path]) => path === "/radios");
    expect(radioCalls.every(([, params]) => !(params && "flag" in params && params.flag))).toBe(true);
    get.mockRestore();
  });
});
