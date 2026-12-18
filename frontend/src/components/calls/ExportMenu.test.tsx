/**
 * The Export menu's transcript items: a readable transcript of the view, as text to hand
 * on and as a printable page, from `GET /api/calls/transcript` with the current filters.
 */

import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as client from "../../api/client";
import { renderWithProviders } from "../../test/render";
import { ExportMenu } from "./ExportMenu";

afterEach(() => vi.restoreAllMocks());

const FILTERS = { talkgroup: [1701, 1421], date_from: "2026-08-29", sort: "-started_at" };

function opened(): string[] {
  return vi.mocked(window.open).mock.calls.map(([url]) => String(url));
}

describe("the Export menu's transcript", () => {
  it("opens the transcript in text and printable forms with the current filters", async () => {
    vi.spyOn(client, "isMockMode").mockReturnValue(false);
    vi.spyOn(window, "open").mockImplementation(() => null);
    const user = userEvent.setup();
    renderWithProviders(<ExportMenu filters={FILTERS} visible={[]} />);

    await user.click(screen.getByRole("button", { name: /Export/ }));
    await user.click(await screen.findByRole("button", { name: /Transcript \(text\)/ }));
    await user.click(screen.getByRole("button", { name: /Export/ }));
    await user.click(await screen.findByRole("button", { name: /Transcript \(printable\)/ }));

    const [text, html] = opened();
    for (const url of [text, html]) {
      expect(url).toMatch(/^\/api\/calls\/transcript\?/);
      const query = new URLSearchParams(url?.split("?")[1]);
      expect(query.getAll("talkgroup")).toEqual(["1701", "1421"]);
      expect(query.get("date_from")).toBe("2026-08-29");
      expect(query.has("ids")).toBe(false);
    }
    expect(new URLSearchParams(text?.split("?")[1]).get("format")).toBe("txt");
    expect(new URLSearchParams(html?.split("?")[1]).get("format")).toBe("html");
  });

  it("passes the ticked rows as ids when there is a selection", async () => {
    vi.spyOn(client, "isMockMode").mockReturnValue(false);
    vi.spyOn(window, "open").mockImplementation(() => null);
    const user = userEvent.setup();
    renderWithProviders(<ExportMenu filters={FILTERS} visible={[]} selected={new Set([7, 9])} />);

    await user.click(screen.getByRole("button", { name: /Export/ }));
    await user.click(await screen.findByRole("button", { name: /Transcript \(text\)/ }));

    const query = new URLSearchParams(opened()[0]?.split("?")[1]);
    expect(query.getAll("ids")).toEqual(["7", "9"]);
    expect(query.get("format")).toBe("txt");
  });
});
