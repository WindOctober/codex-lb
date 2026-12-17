import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import {
  AccountQualityBadge,
  AccountQualityPanel,
} from "@/features/accounts/components/account-quality-panel";
import type { AccountQuality } from "@/features/accounts/schemas";
import { createAccountSummary } from "@/test/mocks/factories";

function quality(overrides: Partial<AccountQuality> = {}): AccountQuality {
  return {
    enabled: true,
    eligible: true,
    label: "smart",
    checking: false,
    nextCheckAt: "2026-11-14T13:00:00Z",
    recoveryStartedAt: null,
    recoveryPasses: 0,
    history: [],
    last: {
      checkedAt: "2026-11-14T12:00:00Z",
      candyAnswer: 21,
      error: null,
      action: null,
      fingerprint: { model: "gpt-6-astra", confidence: 0.99, validSamples: 3 },
    },
    ...overrides,
  };
}

describe("Account quality presentation", () => {
  it("shows visible quality labels without relying only on color", () => {
    const { rerender } = render(<AccountQualityBadge quality={quality()} />);
    expect(screen.getByText("正常")).toBeInTheDocument();
    const degraded = quality({ label: "unknown" });
    degraded.last!.candyAnswer = 29;
    rerender(<AccountQualityBadge quality={degraded} />);
    expect(screen.getByText("降智")).toBeInTheDocument();
    rerender(<AccountQualityBadge quality={quality({ label: "suspect" })} />);
    expect(screen.getByText("正常")).toBeInTheDocument();
  });

  it("shows the observation progress and final Astra gate", () => {
    render(
      <AccountQualityPanel
        account={createAccountSummary({
          status: "paused",
          quality: quality({
            label: "smart",
            recoveryPasses: 2,
            recoveryStartedAt: "2026-11-14T11:40:00Z",
          }),
        })}
      />,
    );
    expect(screen.getByText("2/3 次复检")).toBeInTheDocument();
    expect(screen.getByText("每 10 分钟复检")).toBeInTheDocument();
    expect(screen.getByText(/最后一次确认 Astra/)).toBeInTheDocument();
    expect(screen.getByText(/99.0% 置信度/)).toBeInTheDocument();
    expect(screen.getByText("正常")).toBeInTheDocument();
  });

  it("displays a 30-minute regular cadence for paused accounts outside recovery", () => {
    render(
      <AccountQualityPanel
        account={createAccountSummary({
          status: "paused",
          quality: quality({
            label: "degraded",
            recoveryStartedAt: null,
            recoveryPasses: 0,
            last: {
              checkedAt: "2026-11-14T12:00:00Z",
              candyAnswer: 29,
              error: null,
              action: null,
              fingerprint: null,
            },
          }),
        })}
      />,
    );
    expect(screen.getByText("每 30 分钟检测")).toBeInTheDocument();
  });

  it("does not display a stale smart label as a successful failed check", () => {
    const state = quality();
    state.last = {
      ...state.last!,
      error: "Probe failed (TimeoutError)",
      candyAnswer: null,
    };
    render(
      <AccountQualityPanel
        account={createAccountSummary({ quality: state })}
      />,
    );
    expect(screen.getByText("检测异常")).toBeInTheDocument();
    expect(screen.queryByText("正常")).not.toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("不据此切换账号状态");
  });

  it("makes the disabled monitor explicit", () => {
    render(
      <AccountQualityPanel
        account={createAccountSummary({ quality: quality({ enabled: false }) })}
      />,
    );
    expect(screen.getByText("监测未启用")).toBeInTheDocument();
    expect(screen.queryByText("正常")).not.toBeInTheDocument();
  });

  it.each([21, 29] as const)(
    "keeps Candy %s visible despite a fingerprint failure",
    (answer) => {
      const state = quality({ label: "unknown" });
      state.last = {
        ...state.last!,
        candyAnswer: answer,
        fingerprint: null,
        error: "Probe failed (TimeoutError)",
      };
      state.history = [state.last];
      render(
        <AccountQualityPanel
          account={createAccountSummary({ quality: state })}
        />,
      );
      expect(screen.getAllByText(answer === 21 ? "正常" : "降智")).toHaveLength(
        2,
      );
      expect(screen.getAllByText(String(answer))).toHaveLength(2);
      expect(screen.queryByText("检测异常")).not.toBeInTheDocument();
      expect(screen.queryByRole("status")).not.toBeInTheDocument();
      expect(
        screen.getByText("未取得切换依据，保持当前账号状态"),
      ).toBeInTheDocument();
    },
  );

  it("omits the fingerprint card for a routine Candy-only observation", () => {
    const state = quality();
    state.last!.fingerprint = null;
    render(
      <AccountQualityPanel
        account={createAccountSummary({ quality: state })}
      />,
    );
    expect(screen.getByText("正常")).toBeInTheDocument();
    expect(screen.queryByText("切换确认指纹")).not.toBeInTheDocument();
  });

  it.each([null, "Probe failed (TimeoutError)"])(
    "shows malformed completed answers as degraded even when fingerprint confirmation fails (%s)",
    (error) => {
      const state = quality();
      state.last = {
        ...state.last!,
        candyAnswer: "invalid",
        fingerprint: null,
        error,
      };
      state.history = [state.last];
      render(
        <AccountQualityPanel
          account={createAccountSummary({ quality: state })}
        />,
      );
      expect(screen.getAllByText("降智")).toHaveLength(3);
      expect(
        screen.getByText("未按要求在最后一行输出 21 或 29。"),
      ).toBeInTheDocument();
      expect(screen.queryByText("检测异常")).not.toBeInTheDocument();
      expect(screen.queryByText("正常")).not.toBeInTheDocument();
      expect(screen.queryByRole("status")).not.toBeInTheDocument();
      expect(screen.queryByText("29")).not.toBeInTheDocument();
      if (error) {
        expect(
          screen.getByText("未取得切换依据，保持当前账号状态"),
        ).toBeInTheDocument();
      } else {
        expect(screen.queryByText("切换确认指纹")).not.toBeInTheDocument();
      }
    },
  );

  it("merges 29 and format failures into one degraded span without crossing transport failures", () => {
    const base = { ...quality().last!, fingerprint: null };
    const history: AccountQuality["history"] = [
      { ...base, checkedAt: "2026-11-14T00:00:00Z", candyAnswer: 29 },
      { ...base, checkedAt: "2026-11-14T01:00:00Z", candyAnswer: "invalid" },
      { ...base, checkedAt: "2026-11-14T02:00:00Z", candyAnswer: 29 },
      { ...base, checkedAt: "2026-11-14T03:00:00Z", candyAnswer: "invalid" },
      {
        ...base,
        checkedAt: "2026-11-14T04:00:00Z",
        candyAnswer: null,
        error: "Probe failed (TimeoutError)",
      },
      { ...base, checkedAt: "2026-11-14T05:00:00Z", candyAnswer: "invalid" },
      { ...base, checkedAt: "2026-11-14T06:00:00Z", candyAnswer: 21 },
    ];
    render(
      <AccountQualityPanel
        account={createAccountSummary({ quality: quality({ history }) })}
      />,
    );
    const groups = within(
      screen.getByRole("list", { name: "检测时间段" }),
    ).getAllByRole("listitem");
    expect(groups).toHaveLength(4);
    expect(groups[0]).toHaveTextContent("正常");
    expect(groups[1]).toHaveTextContent("降智");
    expect(groups[2]).toHaveTextContent("检测异常");
    expect(groups[3]).toHaveTextContent("降智");
    expect(groups[3]).toHaveTextContent("4 次检测");
    expect(groups[3]).toHaveTextContent("含 2 次未按格式输出");
    expect(groups[3]).not.toHaveTextContent("检测异常");
    const times = groups[3].querySelectorAll("time");
    expect(times[0]).toHaveAttribute("datetime", history[0].checkedAt);
    expect(times[1]).toHaveAttribute("datetime", history[3].checkedAt);
  });

  it("groups chronological runs newest-first without merging across changed answers or losing evidence", () => {
    const base = quality().last!;
    const history: AccountQuality["history"] = [
      { ...base, checkedAt: "2026-11-13T23:50:00Z", action: "activated" },
      { ...base, checkedAt: "2026-11-14T00:10:00Z", fingerprint: null },
      {
        ...base,
        checkedAt: "2026-11-14T01:00:00Z",
        candyAnswer: 29,
        action: "paused",
        fingerprint: {
          model: "gpt-5.6-luna",
          confidence: 0.99,
          validSamples: 3,
        },
      },
      {
        ...base,
        checkedAt: "2026-11-14T03:00:00Z",
        candyAnswer: 29,
        fingerprint: null,
      },
      { ...base, checkedAt: "2026-11-14T05:00:00Z", fingerprint: null },
    ];
    const unordered = [
      history[3],
      history[1],
      history[0],
      history[4],
      history[2],
    ];
    render(
      <AccountQualityPanel
        account={createAccountSummary({
          quality: quality({ history: unordered }),
        })}
      />,
    );
    const groups = within(
      screen.getByRole("list", { name: "检测时间段" }),
    ).getAllByRole("listitem");
    expect(groups).toHaveLength(3);
    expect(groups[0]).toHaveTextContent("正常");
    expect(groups[0]).toHaveTextContent("1 次检测");
    expect(groups[0].querySelectorAll("time")).toHaveLength(1);
    expect(groups[1]).toHaveTextContent("降智");
    expect(groups[1]).toHaveTextContent("2 次检测");
    expect(groups[1]).toHaveTextContent("自动暂停");
    expect(groups[2]).toHaveTextContent("正常");
    expect(groups[2]).toHaveTextContent("2 次检测");
    expect(groups[2]).toHaveTextContent("自动恢复");
    expect(groups[2]).toHaveTextContent("gpt-6-astra");
    const times = groups[2].querySelectorAll("time");
    expect(times[0]).toHaveAttribute("datetime", history[0].checkedAt);
    expect(times[1]).toHaveAttribute("datetime", history[1].checkedAt);
    expect(unordered).toEqual([
      history[3],
      history[1],
      history[0],
      history[4],
      history[2],
    ]);
  });

  it("breaks runs at each unknown or Candy failure, but not at a fingerprint failure", () => {
    const base = { ...quality().last!, fingerprint: null };
    const history: AccountQuality["history"] = [
      { ...base, checkedAt: "2026-11-14T00:00:00Z" },
      {
        ...base,
        checkedAt: "2026-11-14T01:00:00Z",
        candyAnswer: null,
        error: "Candy timeout",
      },
      { ...base, checkedAt: "2026-11-14T02:00:00Z", candyAnswer: null },
      {
        ...base,
        checkedAt: "2026-11-14T03:00:00Z",
        error: "Fingerprint timeout",
      },
      { ...base, checkedAt: "2026-11-14T04:00:00Z" },
    ];
    render(
      <AccountQualityPanel
        account={createAccountSummary({ quality: quality({ history }) })}
      />,
    );
    const groups = within(
      screen.getByRole("list", { name: "检测时间段" }),
    ).getAllByRole("listitem");
    expect(groups).toHaveLength(4);
    expect(groups[0]).toHaveTextContent("2 次检测");
    expect(groups[0]).toHaveTextContent("正常");
    expect(groups[0]).not.toHaveTextContent("检测异常");
    expect(groups[0]).toHaveTextContent("指纹未确认");
    expect(groups[1]).toHaveTextContent("未判定");
    expect(groups[2]).toHaveTextContent("检测异常");
    expect(groups[3]).toHaveTextContent("1 次检测");
  });
});
