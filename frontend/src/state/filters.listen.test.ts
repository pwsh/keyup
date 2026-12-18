/**
 * The default listen: on Live and Calls a URL with no `category` means the deployment's
 * `default_listen_categories`, `category=all` means every category, and the default view
 * keeps a clean URL. The categories are generic ones; none names a real channel.
 */
import { act, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { MemoryRouter, useLocation } from "react-router";
import { describe, expect, it } from "vitest";
import {
  activeFilterCount,
  DEFAULT_LISTEN_CATEGORIES,
  DEFAULT_PRESET,
  defaultFilters,
  parseFilters,
  serializeFilters,
  toApiParams,
  useCallFilters,
} from "./filters";

const LISTEN = ["law", "fire", "ems"];
const listen = defaultFilters(DEFAULT_PRESET, LISTEN);
const parse = (query: string) => parseFilters(new URLSearchParams(query), listen);
const serialize = (query: string) => serializeFilters(parse(query), listen).toString();

describe("the default listen categories", () => {
  it("ships the emergency services, the same list the backend defaults to", () => {
    expect(DEFAULT_LISTEN_CATEGORIES).toEqual(["law", "fire", "ems", "multi", "interop"]);
  });

  it("reads an absent category as the default", () => {
    expect(parse("").category).toEqual(LISTEN);
    expect(parse("preset=7d").category).toEqual(LISTEN);
    expect(toApiParams(parse("")).category).toEqual(LISTEN);
  });

  it("reads category=all as every category, and sends none to the API", () => {
    expect(parse("category=all").category).toEqual([]);
    expect(toApiParams(parse("category=all")).category).toBeUndefined();
    // `all` wins over anything listed beside it.
    expect(parse("category=law&category=all").category).toEqual([]);
  });

  it("round-trips an explicit list", () => {
    expect(parse("category=transit&category=pw").category).toEqual(["transit", "pw"]);
    expect(serialize("category=transit&category=pw")).toBe("category=transit&category=pw");
    expect(serialize("category=law")).toBe("category=law");
  });

  it("keeps the default view's URL clean", () => {
    expect(serializeFilters(listen, listen).toString()).toBe("");
    expect(serialize("")).toBe("");
    // Naming the default list explicitly is the default view, in any order.
    expect(serialize("category=ems&category=law&category=fire")).toBe("");
  });

  it("writes category=all when the categories are cleared", () => {
    expect(serializeFilters({ ...listen, category: [] }, listen).toString()).toBe("category=all");
    expect(serialize("category=all")).toBe("category=all");
  });

  it("counts the default as an active filter, so the rail says one is on", () => {
    expect(activeFilterCount(listen, listen)).toBe(1);
    expect(activeFilterCount(parse("category=all"), listen)).toBe(0);
  });

  it("changes nothing for a page without a default (Search)", () => {
    const plain = defaultFilters();
    expect(plain.category).toEqual([]);
    expect(serializeFilters(plain, plain).toString()).toBe("");
    expect(parseFilters(new URLSearchParams("category=all"), plain).category).toEqual([]);
    expect(serializeFilters({ ...plain, category: ["law"] }, plain).toString()).toBe("category=law");
  });
});

describe("useCallFilters with default listen categories", () => {
  function setup(route: string, categories: readonly string[] = LISTEN) {
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(MemoryRouter, { initialEntries: [route] }, children);
    return renderHook(
      () => ({ controller: useCallFilters(DEFAULT_PRESET, categories), location: useLocation() }),
      { wrapper },
    );
  }

  it("opens a bare URL on the default categories", () => {
    const { result } = setup("/calls");
    expect(result.current.controller.filters.category).toEqual(LISTEN);
    expect(result.current.controller.isDefault).toBe(true);
    expect(result.current.controller.activeCount).toBe(1);
    expect(result.current.controller.defaultCategories).toEqual(LISTEN);
  });

  it("clearing the categories shows everything, and reset returns to the default", () => {
    const { result } = setup("/calls?preset=7d");
    act(() => result.current.controller.patch({ category: [] }));
    expect(result.current.location.search).toBe("?preset=7d&category=all");
    expect(result.current.controller.filters.category).toEqual([]);
    expect(result.current.controller.isDefault).toBe(false);
    act(() => result.current.controller.reset());
    expect(result.current.location.search).toBe("");
    expect(result.current.controller.filters.category).toEqual(LISTEN);
    expect(result.current.controller.isDefault).toBe(true);
  });

  it("picking the default list again drops the parameter", () => {
    const { result } = setup("/calls?category=all");
    act(() => result.current.controller.patch({ category: [...LISTEN] }));
    expect(result.current.location.search).toBe("");
  });

  it("follows a changed default", () => {
    const { result, rerender } = renderHook(
      ({ categories }: { categories: readonly string[] }) => useCallFilters(DEFAULT_PRESET, categories),
      {
        initialProps: { categories: LISTEN as readonly string[] },
        wrapper: ({ children }: { children: ReactNode }) =>
          createElement(MemoryRouter, { initialEntries: ["/live"] }, children),
      },
    );
    expect(result.current.filters.category).toEqual(LISTEN);
    rerender({ categories: ["fire"] });
    expect(result.current.filters.category).toEqual(["fire"]);
    rerender({ categories: [] });
    expect(result.current.filters.category).toEqual([]);
    expect(result.current.activeCount).toBe(0);
  });
});
