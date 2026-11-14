import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AccountSubscriptionPanel } from "./account-subscription-panel";

describe("AccountSubscriptionPanel", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
    vi.setSystemTime(new Date(2026, 10, 1, 12));
  });
  afterEach(() => vi.useRealTimers());

  it.each([
    ["2026-11-21T00:00:00Z", "20 days left", "text-emerald-700"],
    ["2026-11-08T00:00:00Z", "7 days left", "text-amber-700"],
    ["2026-11-02T00:00:00Z", "1 day left", "text-amber-700"],
    ["2026-11-01T00:00:00Z", "Today", "text-rose-700"],
    ["2026-10-31T00:00:00Z", "1 day past", "text-rose-700"],
  ])(
    "shows the recorded date and calendar distance for %s",
    (value, countdown, tone) => {
      render(
        <AccountSubscriptionPanel
          value={value}
          busy={false}
          onSave={vi.fn()}
        />,
      );
      expect(screen.getByText(value.slice(0, 10))).toHaveAttribute(
        "datetime",
        value.slice(0, 10),
      );
      expect(screen.getByText(countdown)).toBeInTheDocument();
      expect(
        screen.getByRole("region", { name: "Subscription expiry" }),
      ).toHaveClass(tone);
      expect(screen.getByText(/Manually recorded/)).toBeInTheDocument();
      expect(
        screen.queryByLabelText("Subscription date"),
      ).not.toBeInTheDocument();
      expect(screen.queryByText("Expired")).not.toBeInTheDocument();
    },
  );

  it.each([null, undefined, "invalid"])(
    "handles missing/invalid date %s",
    (value) => {
      render(
        <AccountSubscriptionPanel
          value={value}
          busy={false}
          onSave={vi.fn()}
        />,
      );
      expect(screen.getByText("Not set")).toBeInTheDocument();
      expect(screen.getByText("Date needed")).toBeInTheDocument();
    },
  );

  it("updates across local midnight and clears its timer on unmount", () => {
    vi.setSystemTime(new Date(2026, 10, 1, 23, 59, 30));
    const { unmount } = render(
      <AccountSubscriptionPanel
        value="2026-11-02T00:00:00Z"
        busy={false}
        onSave={vi.fn()}
      />,
    );
    expect(screen.getByText("1 day left")).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(60_000));
    expect(screen.getByText("Today")).toBeInTheDocument();
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("opens a prefilled dialog, validates and saves the UTC date", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    const { rerender } = render(
      <AccountSubscriptionPanel
        value="2026-11-21T00:00:00Z"
        busy={false}
        onSave={onSave}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Update" }));
    expect(
      screen.getByRole("dialog", { name: "Update subscription date" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Subscription date")).toHaveValue(
      "2026-11-21",
    );
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Subscription date"), {
      target: { value: "" },
    });
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Subscription date"), {
      target: { value: "2026-11-25" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith("2026-11-25T00:00:00.000Z"),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    rerender(
      <AccountSubscriptionPanel
        value="2026-11-25T00:00:00Z"
        busy={false}
        onSave={onSave}
      />,
    );
    expect(screen.getByText("24 days left")).toBeInTheDocument();
  });

  it("cancels without saving and discards the draft on reopen", () => {
    const onSave = vi.fn();
    render(
      <AccountSubscriptionPanel
        value="2026-11-21T00:00:00Z"
        busy={false}
        onSave={onSave}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Update" }));
    fireEvent.change(screen.getByLabelText("Subscription date"), {
      target: { value: "2026-11-25" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Update" }));
    expect(screen.getByLabelText("Subscription date")).toHaveValue(
      "2026-11-21",
    );
    expect(onSave).not.toHaveBeenCalled();
  });

  it("clears only through the dialog", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(
      <AccountSubscriptionPanel
        value="2026-11-21T00:00:00Z"
        busy={false}
        onSave={onSave}
      />,
    );
    expect(
      screen.queryByRole("button", { name: "Clear date" }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Update" }));
    fireEvent.click(screen.getByRole("button", { name: "Clear date" }));
    await waitFor(() => expect(onSave).toHaveBeenCalledWith(null));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
  });

  it("preserves a failed draft and allows retry", async () => {
    const onSave = vi
      .fn()
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue(undefined);
    render(
      <AccountSubscriptionPanel value={null} busy={false} onSave={onSave} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Update" }));
    expect(screen.getByRole("button", { name: "Clear date" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Subscription date"), {
      target: { value: "2026-11-25" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not update",
    );
    expect(screen.getByLabelText("Subscription date")).toHaveValue(
      "2026-11-25",
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(onSave).toHaveBeenCalledTimes(2);
  });

  it("disables Update while an account mutation is busy", () => {
    render(<AccountSubscriptionPanel value={null} busy onSave={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Update" })).toBeDisabled();
  });
});
