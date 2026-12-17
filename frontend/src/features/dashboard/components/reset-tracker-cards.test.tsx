import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ResetTrackerCards } from "@/features/dashboard/components/reset-tracker-cards";
import { createResetTrackersResponse } from "@/test/mocks/factories";

describe("ResetTrackerCards", () => {
  it("renders loading skeleton before initial tracker data arrives", () => {
    render(<ResetTrackerCards data={undefined} isLoading />);
    expect(screen.getByTestId("reset-tracker-cards-skeleton")).toBeInTheDocument();
  });

  it("renders last reset, scheduled upcoming reset, historical cadence, and 00:00 PT clock", () => {
    const payload = createResetTrackersResponse();
    render(<ResetTrackerCards data={payload} />);

    expect(screen.getByText("OpenAI Codex 额度重置")).toBeInTheDocument();
    expect(screen.getByText("Gemini / Antigravity 额度重置")).toBeInTheDocument();
    expect(screen.getByText("官方已排期重置")).toBeInTheDocument();
    expect(screen.getByText("备用重置额度")).toBeInTheDocument();
    expect(screen.getByText(/全球重置明天大约 4pm PST/)).toBeInTheDocument();
    expect(screen.getByText("AI Studio / Gemini API 每日 RPD 重置")).toBeInTheDocument();
    expect(screen.getByText("均值推算 · 非承诺")).toBeInTheDocument();
  });

  it("renders watch signal state and graceful per-card error state", () => {
    const base = createResetTrackersResponse();
    const payload = createResetTrackersResponse({
      codex: {
        ...base.codex,
        upcoming: {
          kind: "watch",
          isAuthoritative: false,
          signalLevel: "strong",
          label: "重置预警 · 强烈信号",
          targetAt: new Date(Date.now() + 3 * 3600_000).toISOString(),
          resetType: "regular",
          windowNote: "soon",
          summary: "Tibo hinted at an imminent reset",
          sourceUrl: "https://x.com/thsottiaux/status/99",
        },
      },
      gemini: {
        ...base.gemini,
        status: "error",
        lastReset: null,
        upcoming: null,
        error: "timeout",
      },
    });

    render(<ResetTrackerCards data={payload} />);
    expect(screen.getByText("强烈重置信号")).toBeInTheDocument();
    expect(screen.getByText("重置预警 · 强烈信号")).toBeInTheDocument();
    expect(screen.getByText(/暂时无法连接数据源：timeout/)).toBeInTheDocument();
  });
});
