import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { AccountList } from "@/features/accounts/components/account-list";

describe("AccountList", () => {
  it("renders items and filters by search", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    const onOpenOauth = vi.fn();

    render(
      <AccountList
        accounts={[
          {
            accountId: "acc-1",
            email: "primary@example.com",
            displayName: "Primary",
            planType: "plus",
            status: "active",
            additionalQuotas: [],
          },
          {
            accountId: "acc-2",
            email: "secondary@example.com",
            displayName: "Secondary",
            planType: "pro",
            status: "paused",
            additionalQuotas: [],
          },
        ]}
        selectedAccountId="acc-1"
        onSelect={onSelect}
        onOpenImport={() => {}}
        onOpenOauth={onOpenOauth}
        onSetAllFastServiceTier={() => {}}
      />,
    );

    expect(screen.getByText("primary@example.com")).toBeInTheDocument();
    expect(screen.queryByText("secondary@example.com")).not.toBeInTheDocument();
    expect(screen.getByRole("combobox")).toHaveTextContent("Active");
    expect(screen.queryByRole("button", { name: /Need help/i })).not.toBeInTheDocument();
    expect(screen.queryByText("Windows OAuth Help")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "OAuth" }));
    expect(onOpenOauth).toHaveBeenCalledOnce();

    await user.type(screen.getByPlaceholderText("Search accounts..."), "primary");
    expect(screen.getByText("primary@example.com")).toBeInTheDocument();
    expect(screen.queryByText("secondary@example.com")).not.toBeInTheDocument();

    await user.click(screen.getByText("primary@example.com"));
    expect(onSelect).toHaveBeenCalledWith("acc-1");
  });

  it("shows empty state when no items match filter", async () => {
    const user = userEvent.setup();

    render(
      <AccountList
        accounts={[
          {
            accountId: "acc-1",
            email: "primary@example.com",
            displayName: "Primary",
            planType: "plus",
            status: "active",
            additionalQuotas: [],
          },
        ]}
        selectedAccountId={null}
        onSelect={() => {}}
        onOpenImport={() => {}}
        onOpenOauth={() => {}}
        onSetAllFastServiceTier={() => {}}
      />,
    );

    await user.type(screen.getByPlaceholderText("Search accounts..."), "not-found");
    expect(screen.getByText("No matching accounts")).toBeInTheDocument();
  });

  it("shows account id only for duplicate emails", () => {
    render(
      <AccountList
        accounts={[
          {
            accountId: "d48f0bfc-8ea6-48a7-8d76-d0e5ef1816c5_6f12b5d5",
            email: "dup@example.com",
            displayName: "Duplicate A",
            planType: "plus",
            status: "active",
            additionalQuotas: [],
          },
          {
            accountId: "7f9de2ad-7621-4a6f-88bc-ec7f3d914701_91a95cee",
            email: "dup@example.com",
            displayName: "Duplicate B",
            planType: "plus",
            status: "active",
            additionalQuotas: [],
          },
          {
            accountId: "acc-3",
            email: "unique@example.com",
            displayName: "Unique",
            planType: "pro",
            status: "active",
            additionalQuotas: [],
          },
        ]}
        selectedAccountId={null}
        onSelect={() => {}}
        onOpenImport={() => {}}
        onOpenOauth={() => {}}
        onSetAllFastServiceTier={() => {}}
      />,
    );

    expect(screen.getByText((_content, el) => el?.tagName === "P" && !!el.textContent?.match(/dup@example\.com \| ID d48f0bfc\.\.\.12b5d5/))).toBeInTheDocument();
    expect(screen.getByText((_content, el) => el?.tagName === "P" && !!el.textContent?.match(/dup@example\.com \| ID 7f9de2ad\.\.\.a95cee/))).toBeInTheDocument();
    expect(screen.getByText("unique@example.com")).toBeInTheDocument();
    expect(screen.queryByText((_content, el) => el?.tagName === "P" && !!el.textContent?.match(/unique@example\.com \| ID/))).not.toBeInTheDocument();
  });

  it("calls bulk fast mode handlers", async () => {
    const user = userEvent.setup();
    const onSetAllFastServiceTier = vi.fn();

    render(
      <AccountList
        accounts={[
          {
            accountId: "acc-1",
            email: "primary@example.com",
            displayName: "Primary",
            planType: "plus",
            status: "active",
            fastServiceTierEnabled: false,
            additionalQuotas: [],
          },
        ]}
        selectedAccountId="acc-1"
        onSelect={() => {}}
        onOpenImport={() => {}}
        onOpenOauth={() => {}}
        onSetAllFastServiceTier={onSetAllFastServiceTier}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Enable fast mode for all accounts" }));
    expect(onSetAllFastServiceTier).toHaveBeenCalledWith(true);

    expect(screen.getByRole("button", { name: "Disable fast mode for all accounts" })).toBeDisabled();
  });
});
