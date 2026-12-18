/**
 * Selected talkgroups as removable chips, and "Remove this talkgroup" on a row.
 *
 * Reviewing an incident is picking channels and then pruning the ones that turn out not
 * to matter; pruning is one tap, from the chip bar above the results or from the row.
 */

import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useLocation } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { CALLS, TALKGROUPS } from "../../api/mock/dataset";
import { toCall } from "../../api/mock/filter";
import { Calls } from "../../pages/Calls";
import { renderWithProviders } from "../../test/render";
import { CallCards, CallsTable } from "./CallsTable";
import { SelectedTalkgroups } from "./SelectedTalkgroups";

vi.mock("../../lib/useMediaQuery", () => ({
  useMediaQuery: (query: string) => {
    const min = /\(min-width:\s*(\d+)px\)/.exec(query);
    return min ? window.innerWidth >= Number(min[1]) : false;
  },
}));

const call = toCall(CALLS[0] as (typeof CALLS)[number]);
const TGID = call.tgid as number;

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.search}</output>;
}

function renderChips(onRemove = vi.fn()) {
  renderWithProviders(
    <SelectedTalkgroups
      tgids={[11, 22]}
      counts={
        new Map([
          [11, 4],
          [22, 0],
        ])
      }
      labels={
        new Map([
          [11, "FIRE DISPATCH"],
          [22, "EMS OPS"],
        ])
      }
      onRemove={onRemove}
    />,
  );
  return onRemove;
}

function renderTable(props: { talkgroupFilter?: number[]; onRemoveTalkgroup?: (tgid: number) => void }) {
  return renderWithProviders(
    <CallsTable
      calls={[call]}
      selectedId={null}
      onSelect={vi.fn()}
      sort="-started_at"
      onSortChange={vi.fn()}
      onToggleStar={vi.fn()}
      canWrite={false}
      {...props}
    />,
  );
}

describe("selected talkgroups", () => {
  it("shows one chip per selected talkgroup with its count", () => {
    renderChips();
    const bar = screen.getByRole("group", { name: "Selected talkgroups" });
    expect(within(bar).getByText("FIRE DISPATCH")).toBeInTheDocument();
    expect(within(bar).getByText("EMS OPS")).toBeInTheDocument();
    expect(within(bar).getByText("4")).toBeInTheDocument();
    expect(within(bar).getByText("0")).toBeInTheDocument();
    expect(within(bar).getAllByRole("button")).toHaveLength(2);
  });

  it("the chip's × removes only that talkgroup", async () => {
    const user = userEvent.setup();
    const onRemove = renderChips();
    const remove = screen.getByRole("button", { name: "Remove EMS OPS" });
    // A 44 px target: the chip's × is the one control on a phone that prunes a channel.
    expect(remove.className).toMatch(/\bsize-11\b/);
    // To 767 px, like the player's buttons: `sm:` shrank it from 640.
    expect(remove).toHaveClass("md:size-7");
    expect(remove.className).not.toMatch(/(^| )sm:/);
    await user.click(remove);
    expect(onRemove).toHaveBeenCalledTimes(1);
    expect(onRemove).toHaveBeenCalledWith(22);
  });

  it("removing the last chip clears the talkgroup filter only", async () => {
    const user = userEvent.setup();
    const channel = TALKGROUPS.find((tg) => tg.tgid === TGID) ?? TALKGROUPS[0];
    renderWithProviders(
      <>
        <Calls />
        <LocationProbe />
      </>,
      `/calls?talkgroup=${channel?.tgid}&category=fire&preset=7d`,
    );
    const bar = await screen.findByRole("group", { name: "Selected talkgroups" });
    const remove = await within(bar).findByRole("button", { name: /^Remove / });
    await user.click(remove);
    await waitFor(() =>
      expect(screen.queryByRole("group", { name: "Selected talkgroups" })).not.toBeInTheDocument(),
    );
    const search = new URLSearchParams(screen.getByTestId("location").textContent ?? "");
    expect(search.has("talkgroup")).toBe(false);
    expect(search.getAll("category")).toEqual(["fire"]);
    expect(search.get("preset")).toBe("7d");
  });

  it("removing the last chip brings back the default listen when picking had cleared it", async () => {
    // Picking a channel outside the default listen clears the category filter
    // (`category=all`); pruning back to no channel returns to the page's own default.
    const user = userEvent.setup();
    const channel = TALKGROUPS.find((tg) => tg.tgid === TGID) ?? TALKGROUPS[0];
    renderWithProviders(
      <>
        <Calls />
        <LocationProbe />
      </>,
      `/calls?talkgroup=${channel?.tgid}&category=all&preset=7d`,
    );
    const bar = await screen.findByRole("group", { name: "Selected talkgroups" });
    await user.click(await within(bar).findByRole("button", { name: /^Remove / }));
    await waitFor(() =>
      expect(screen.queryByRole("group", { name: "Selected talkgroups" })).not.toBeInTheDocument(),
    );
    const search = new URLSearchParams(screen.getByTestId("location").textContent ?? "");
    expect(search.has("talkgroup")).toBe(false);
    // The default listen is a clean URL: no `category` at all, rather than `category=all`.
    expect(search.has("category")).toBe(false);
    expect(search.get("preset")).toBe("7d");
  });

  it("removing one of several chips leaves the categories alone", async () => {
    const user = userEvent.setup();
    const [a, b] = TALKGROUPS as [(typeof TALKGROUPS)[number], (typeof TALKGROUPS)[number]];
    renderWithProviders(
      <>
        <Calls />
        <LocationProbe />
      </>,
      `/calls?talkgroup=${a.tgid}&talkgroup=${b.tgid}&category=all&preset=7d`,
    );
    const bar = await screen.findByRole("group", { name: "Selected talkgroups" });
    await user.click((await within(bar).findAllByRole("button", { name: /^Remove / }))[0] as HTMLElement);
    await waitFor(() =>
      expect(
        new URLSearchParams(screen.getByTestId("location").textContent ?? "").getAll("talkgroup"),
      ).toEqual([String(b.tgid)]),
    );
    expect(new URLSearchParams(screen.getByTestId("location").textContent ?? "").getAll("category")).toEqual([
      "all",
    ]);
  });

  it('a row\'s "Remove this talkgroup" drops its talkgroup from the filter', async () => {
    const user = userEvent.setup();
    const onRemove = vi.fn();
    renderTable({ talkgroupFilter: [TGID, 99999], onRemoveTalkgroup: onRemove });
    await user.click(await screen.findByRole("button", { name: /Remove this talkgroup/ }));
    expect(onRemove).toHaveBeenCalledWith(TGID);

    const onCardRemove = vi.fn();
    renderWithProviders(
      <CallCards
        calls={[call]}
        selectedId={null}
        onSelect={vi.fn()}
        talkgroupFilter={[TGID]}
        onRemoveTalkgroup={onCardRemove}
      />,
    );
    const buttons = await screen.findAllByRole("button", { name: /Remove this talkgroup/ });
    await user.click(buttons[buttons.length - 1] as HTMLElement);
    expect(onCardRemove).toHaveBeenCalledWith(TGID);
  });

  it("the remove action is absent when no talkgroup filter is set", async () => {
    renderTable({ talkgroupFilter: [], onRemoveTalkgroup: vi.fn() });
    await screen.findByRole("button", { name: /Play the call/ });
    expect(screen.queryByRole("button", { name: /Remove this talkgroup/ })).not.toBeInTheDocument();

    renderWithProviders(
      <CallCards
        calls={[call]}
        selectedId={null}
        onSelect={vi.fn()}
        talkgroupFilter={[99999]}
        onRemoveTalkgroup={vi.fn()}
      />,
    );
    expect(screen.queryByRole("button", { name: /Remove this talkgroup/ })).not.toBeInTheDocument();
  });
});
