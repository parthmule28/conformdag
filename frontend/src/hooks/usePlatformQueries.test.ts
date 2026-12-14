import { describe, expect, it } from "vitest";

import {
  ACTIVE_POLL_INTERVAL_MS,
  gateBadgeStatus,
  isActiveScan,
  isBaselineEligible,
  isSuppressionExpired,
} from "./usePlatformQueries";

describe("server-backed presentation predicates", () => {
  it.each([
    ["succeeded", true, true],
    ["succeeded", false, false],
    ["succeeded", null, false],
    ["queued", true, false],
    ["running", true, false],
    ["failed", true, false],
    ["cancelled", true, false],
    ["unknown", true, false],
  ] as const)("baseline affordance for %s with complete=%s is %s", (status, complete, eligible) => {
    expect(isBaselineEligible({ status, complete })).toBe(eligible);
  });

  it.each([
    ["queued", true],
    ["running", true],
    ["succeeded", false],
    ["failed", false],
    ["cancelled", false],
    ["unknown", false],
  ] as const)("treats %s as active=%s", (status, active) => {
    expect(isActiveScan(status)).toBe(active);
  });

  it("keeps active scan polling on the five-second interval", () => {
    expect(ACTIVE_POLL_INTERVAL_MS).toBe(5000);
  });

  it.each([
    [true, "PASS"],
    [false, "FAIL"],
    [null, null],
  ] as const)("maps only the recorded gate verdict %s", (passed, status) => {
    expect(gateBadgeStatus(passed)).toBe(status);
  });

  it("treats an expiry equal to the injected clock as expired", () => {
    expect(
      isSuppressionExpired(
        { expires_at: "2030-01-01T00:00:00.000Z" },
        new Date("2030-01-01T00:00:00.000Z"),
      ),
    ).toBe(true);
  });

  it("treats an invalid expiry as expired", () => {
    expect(isSuppressionExpired({ expires_at: "not-a-timestamp" }, new Date("2030-01-01T00:00:00Z"))).toBe(true);
  });

  it("interprets a timezone-less expiry as UTC", () => {
    expect(
      isSuppressionExpired(
        { expires_at: "2030-01-01T01:00:00" },
        new Date("2030-01-01T00:00:00Z"),
      ),
    ).toBe(false);
  });
});
