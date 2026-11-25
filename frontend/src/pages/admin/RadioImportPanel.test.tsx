/**
 * Admin → Radios: the radio list import panel (P3) against the mock API. Read the
 * systems, map them, dry-run, review, commit (with the confirmation's totals and origin),
 * revert; the duplicate refusal offered again with force behind a second confirmation;
 * the drift refusal shown with commit blocked until a fresh dry run. Synthetic lists only.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import * as client from "../../api/client";
import { apiPost } from "../../api/client";
import type { ImportBatchDetail } from "../../api/types";
import { renderWithProviders } from "../../test/render";
import { listSystems, RadioImportPanel, statusLabel } from "./RadioImportPanel";

vi.mock("../../lib/useMediaQuery", () => ({ useMediaQuery: () => true }));

const signIn = () => apiPost("/auth/login", { username: "alex", password: "hunter2" });

const LIST =
  "Date,System,Site,Name,RadioID,Alias\n1/2/2026,ALPHA,Hilltop,x,1001,E1\n1/2/2026,BETA,Hilltop,x,2002,E2\n";

const listFile = (name = "list.csv") => new File([LIST], name, { type: "text/csv" });

type User = ReturnType<typeof userEvent.setup>;

/** Pick the file, write the origin, read its systems, map ALPHA to the demo system, dry-run. */
async function dryRun(user: User, file = listFile()) {
  await user.upload(screen.getByLabelText("Radio list file"), file);
  await user.type(screen.getByRole("textbox", { name: "Origin" }), "external monitor, test county");
  await user.click(screen.getByRole("button", { name: /Read systems/ }));
  const map = await screen.findByRole("table", { name: /System map/ });
  expect(within(map).getByRole("rowheader", { name: "ALPHA" })).toBeInTheDocument();
  expect(within(map).getByRole("rowheader", { name: "BETA" })).toBeInTheDocument();
  // Every list system starts at skip; there is no "create" target.
  await user.click(screen.getByRole("combobox", { name: "Target for ALPHA" }));
  const options = within(screen.getByRole("listbox")).getAllByRole("option");
  expect(options.map((option) => option.textContent)).not.toContain("Create");
  await user.click(within(screen.getByRole("listbox")).getByRole("option", { name: "Example Network" }));
  await user.click(screen.getByRole("button", { name: /Run dry run/ }));
  const report = await screen.findByRole("region", { name: /Import \d+ report/ });
  await within(report).findByRole("button", { name: /Commit/ });
  return report;
}

describe("helpers", () => {
  it("shows a status it does not know as the server wrote it", () => {
    expect(statusLabel("dry_run")).toBe("Dry run");
    expect(statusLabel("committing")).toBe("committing");
  });

  it("lists the systems a dry run found, rows naming none last", () => {
    const batch = {
      system_map: { "*": "skip" },
      report: { rows: { unmapped_by_system: { BETA: 1, ALPHA: 2 }, skipped_by_system: { "*": 3 } } },
    } as unknown as ImportBatchDetail;
    expect(listSystems(batch)).toEqual(["ALPHA", "BETA", "*"]);
  });
});

describe("the radio import panel", () => {
  it("tells a non-admin it is for admins", () => {
    renderWithProviders(<RadioImportPanel isAdmin={false} />);
    expect(screen.getByText("Admins only")).toBeInTheDocument();
    expect(screen.queryByLabelText("Radio list file")).not.toBeInTheDocument();
  });

  it("says imported aliases rank lowest and stay hidden from guests", async () => {
    await signIn();
    renderWithProviders(<RadioImportPanel />);
    expect(await screen.findByText(/lowest-ranked alias/)).toBeInTheDocument();
    expect(screen.getByText(/never shown to guests — not under on_air_only/)).toBeInTheDocument();
  });

  it("dry-runs with the map, shows the report, commits after a confirmation and reverts", async () => {
    await signIn();
    const user = userEvent.setup();
    const form = vi.spyOn(client, "apiPostForm");
    renderWithProviders(<RadioImportPanel />);
    // No dry run until the systems are read.
    expect(screen.queryByRole("button", { name: /Run dry run/ })).not.toBeInTheDocument();
    const report = await dryRun(user);

    const sent = form.mock.calls.at(-1)?.[1] as FormData;
    expect(JSON.parse(String(sent.get("system_map")))).toEqual({ ALPHA: "Example Network", BETA: "skip" });
    expect(sent.get("origin")).toBe("external monitor, test county");
    expect(sent.get("format")).toBe("auto");

    expect(await within(report).findByText("Not heard by this archive (skipped)")).toBeInTheDocument();
    expect(within(report).getByRole("table", { name: "Totals a commit would change" })).toBeInTheDocument();
    expect(
      within(report).getByRole("table", { name: "Aliases the list gives to many radios" }),
    ).toHaveTextContent("ENGINE");
    expect(within(report).getByRole("table", { name: "Control-channel findings" })).toHaveTextContent(
      "Hilltop",
    );
    expect(within(report).getByRole("table", { name: "Suggestions by rule" })).toHaveTextContent(
      "prefix ZZ-",
    );
    expect(within(report).getByText(/needs the county-prefix convention/)).toBeInTheDocument();
    expect(within(report).getByRole("link", { name: /Per-row CSV/ })).toHaveAttribute(
      "href",
      expect.stringMatching(/\/api\/admin\/radios\/import\/\d+\/report\.csv$/),
    );

    await user.click(within(report).getByRole("button", { name: /Commit/ }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("external monitor, test county")).toBeInTheDocument();
    const totals = within(dialog).getByRole("table", { name: "What the commit would change" });
    expect(
      within(
        within(totals).getByRole("rowheader", { name: "Radio aliases" }).closest("tr") as HTMLElement,
      ).getByText("2"),
    ).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Commit" }));
    await waitFor(() =>
      expect(within(report).getByRole("heading", { name: /Committed/ })).toBeInTheDocument(),
    );
    expect(within(report).getByText(/Committed by alex/)).toBeInTheDocument();

    const batches = screen.getByRole("table", { name: /Radio list imports/ });
    expect(within(batches).getByText("Committed")).toBeInTheDocument();
    expect(within(batches).getAllByText("external monitor, test county").length).toBeGreaterThan(0);

    await user.click(within(report).getByRole("button", { name: /Revert/ }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Revert" }));
    await waitFor(() =>
      expect(within(report).getByRole("heading", { name: /Reverted/ })).toBeInTheDocument(),
    );
    form.mockRestore();
  });

  it("offers a duplicate again only with force, behind a second confirmation", async () => {
    await signIn();
    const user = userEvent.setup();
    const post = vi.spyOn(client, "apiPost");
    renderWithProviders(<RadioImportPanel />);
    let report = await dryRun(user);
    await user.click(within(report).getByRole("button", { name: /Commit/ }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Commit" }));
    await waitFor(() =>
      expect(within(report).getByRole("heading", { name: /Committed/ })).toBeInTheDocument(),
    );

    // The same list, the same map: a second dry run, then a commit the server refuses.
    await user.click(screen.getByRole("combobox", { name: "Target for ALPHA" }));
    await user.click(within(screen.getByRole("listbox")).getByRole("option", { name: "Example Network" }));
    await user.click(screen.getByRole("button", { name: /Run dry run/ }));
    report = await screen.findByRole("region", { name: "Import 3 report" });
    await user.click(await within(report).findByRole("button", { name: /Commit/ }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Commit" }));

    const again = await screen.findByRole("dialog", { name: /again\?/ });
    expect(within(again).getByText(/already committed as import 2/)).toBeInTheDocument();
    await user.click(within(again).getByRole("button", { name: "Commit anyway" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(expect.stringMatching(/\/commit$/), undefined, { force: true }),
    );
    await waitFor(() =>
      expect(within(report).getByRole("heading", { name: /Committed/ })).toBeInTheDocument(),
    );
    post.mockRestore();
  });

  it("shows the drift and blocks the commit until a fresh dry run", async () => {
    await signIn();
    const user = userEvent.setup();
    renderWithProviders(<RadioImportPanel />);
    const report = await dryRun(user, listFile("drift.csv"));
    await user.click(within(report).getByRole("button", { name: /Commit/ }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Commit" }));

    const alert = await within(report).findByRole("alert");
    expect(alert).toHaveTextContent(/changed since this dry run/);
    expect(alert).toHaveTextContent("outcome=kept");
    expect(within(report).getByRole("button", { name: /Commit/ })).toBeDisabled();
    // Nothing was committed.
    expect(within(report).getByRole("heading", { name: /Dry run/ })).toBeInTheDocument();

    await user.click(within(alert).getByRole("button", { name: /fresh dry run/ }));
    await waitFor(() =>
      expect(
        within(screen.getByRole("region", { name: /Import \d+ report/ })).queryByRole("alert"),
      ).toBeNull(),
    );
  });
});
