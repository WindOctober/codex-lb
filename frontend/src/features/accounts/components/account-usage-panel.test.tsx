import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AccountUsagePanel } from "@/features/accounts/components/account-usage-panel";
import {
  createAccountSummary,
  createAccountTrends,
} from "@/test/mocks/factories";

describe("AccountUsagePanel", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T00:00:00.000Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows '--' for missing quota percent instead of 0%", () => {
    const account = createAccountSummary({
      usage: {
        primaryRemainingPercent: null,
        secondaryRemainingPercent: 67,
      },
      windowMinutesPrimary: 300,
      windowMinutesSecondary: 10_080,
    });

    render(<AccountUsagePanel account={account} trends={null} />);

    expect(screen.getByText("5h remaining")).toBeInTheDocument();
    expect(screen.getByText("--")).toBeInTheDocument();
  });

  it("hides 5h row for weekly-only accounts", () => {
    const account = createAccountSummary({
      planType: "free",
      usage: {
        primaryRemainingPercent: null,
        secondaryRemainingPercent: 76,
      },
      windowMinutesPrimary: null,
      windowMinutesSecondary: 10_080,
    });

    render(<AccountUsagePanel account={account} trends={null} />);

    expect(screen.queryByText("5h remaining")).not.toBeInTheDocument();
    expect(screen.getByText("Weekly remaining")).toBeInTheDocument();
  });

  it("removes the Additional Quotas card without mutating quota data", () => {
    const account = createAccountSummary({
      additionalQuotas: [
        {
          limitName: "codex_spark",
          meteredFeature: "codex_bengalfox",
          primaryWindow: {
            usedPercent: 35,
            resetAt: Math.floor(
              new Date("2026-01-07T13:00:00.000Z").getTime() / 1000,
            ),
            windowMinutes: 300,
          },
          secondaryWindow: null,
        },
      ],
    });

    render(<AccountUsagePanel account={account} trends={null} />);

    expect(screen.queryByText("Additional Quotas")).not.toBeInTheDocument();
    expect(screen.queryByText(/35% used/)).not.toBeInTheDocument();
    expect(account.additionalQuotas[0].primaryWindow?.usedPercent).toBe(35);
    expect(
      screen.getByRole("region", { name: "账号质量监测" }),
    ).toBeInTheDocument();
  });

  it("defaults to monitoring and switches to quota timeline on demand", () => {
    const account = createAccountSummary({
      additionalQuotas: [
        {
          limitName: "codex_spark",
          meteredFeature: "codex_bengalfox",
          primaryWindow: {
            usedPercent: 35,
            resetAt: Math.floor(
              new Date("2026-01-07T13:00:00.000Z").getTime() / 1000,
            ),
            windowMinutes: 300,
          },
          secondaryWindow: null,
        },
      ],
    });

    render(
      <AccountUsagePanel
        account={account}
        trends={createAccountTrends(account.accountId)}
      />,
    );

    expect(screen.getByRole("button", { name: "质量监测" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(
      screen.queryByRole("heading", { name: "Quota timeline" }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Quota timeline" }));
    expect(
      screen.getByRole("heading", { name: "Quota timeline" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("region", { name: "账号质量监测" }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "质量监测" }));
    expect(
      screen.getByRole("region", { name: "账号质量监测" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("GPT-5.3-Codex-Spark")).not.toBeInTheDocument();
  });

  it("renders request log usage summary when available", () => {
    const account = createAccountSummary({
      requestUsage: {
        requestCount: 7,
        totalTokens: 51_480,
        cachedInputTokens: 41_470,
        totalCostUsd: 0.13,
      },
    });

    render(<AccountUsagePanel account={account} trends={null} />);

    expect(screen.getByText("Request logs total")).toBeInTheDocument();
    expect(screen.getByText(/\$0\.13/)).toBeInTheDocument();
    expect(screen.getByText(/51\.48K tok/)).toBeInTheDocument();
  });
});
