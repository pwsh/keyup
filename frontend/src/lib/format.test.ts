import { describe, expect, it } from "vitest";
import { airModeLabel, formatCardTime, formatLag } from "./format";

describe("formatCardTime (review 2026-12-09 #8)", () => {
  const now = new Date(2026, 11, 9, 17, 30, 0);

  it("drops the date for a call from today", () => {
    expect(formatCardTime(new Date(2026, 11, 9, 17, 5, 6).toISOString(), now)).toBe("17:05:06");
  });

  it("keeps the date for a call from another day", () => {
    expect(formatCardTime(new Date(2026, 11, 8, 23, 59, 1).toISOString(), now)).toBe("Dec 8, 23:59");
  });

  it("falls back to a dash", () => {
    expect(formatCardTime(null, now)).toBe("—");
  });
});

describe("airModeLabel (#17)", () => {
  it("passes the on-air modes", () => {
    expect(airModeLabel("analog")).toBe("analog");
    expect(airModeLabel("digital tdma")).toBe("digital tdma");
    expect(airModeLabel("TDMA")).toBe("TDMA");
  });

  it("drops a file type that landed in the field", () => {
    expect(airModeLabel("audio/mpeg")).toBeNull();
    expect(airModeLabel("")).toBeNull();
    expect(airModeLabel(null)).toBeNull();
  });
});

describe("formatLag (#16)", () => {
  it("never shows a negative lag", () => {
    expect(formatLag(-82)).toBe("0s");
  });
});
