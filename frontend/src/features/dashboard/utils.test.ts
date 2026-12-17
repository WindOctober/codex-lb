import { describe, expect, it } from "vitest";

import { buildDashboardStats } from "@/features/dashboard/utils";
import { createDashboardOverview } from "@/test/mocks/factories";

describe("buildDashboardStats", () => {
  it("keeps the four summary trends independent of per-account quota windows", () => {
    const overview = createDashboardOverview({ accounts: [] });
    const stats = buildDashboardStats(overview);
    expect(stats.map((stat) => stat.label.split(" (")[0])).toEqual(["Requests", "Tokens", "Cost", "Error rate"]);
    expect(stats[0].value).toBe("228");
    expect(stats[2].value).toContain("1.82");
    expect(stats[3].meta).toBe("Top: rate_limit_exceeded");
    const { requests, tokens, cost, errorRate } = overview.trends;
    expect(stats.map((stat) => stat.trend)).toEqual(
      [requests, tokens, cost, errorRate].map((points) => points.map(({ v }) => ({ value: v }))),
    );
  });

  it("uses hourly averages for the one-day view and daily averages for longer windows", () => {
    const overview = createDashboardOverview();
    const day = { ...overview, timeframe: { ...overview.timeframe, key: "1d" as const, windowMinutes: 1440 } };
    expect(buildDashboardStats(day)[0].meta).toBe("Avg/hr 10");
    expect(buildDashboardStats(overview)[0].meta).toBe("Avg/day 33");
  });
});
