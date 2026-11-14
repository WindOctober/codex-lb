import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { AccountProMaxBanner } from "./account-promax-banner";

describe("AccountProMaxBanner", () => {
  it("shows subtype and Pro group without an invented multiplier", () => {
    render(<AccountProMaxBanner planType="PROMAX" />);
    expect(
      screen.getByRole("region", { name: "Pro Max membership" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Pro Max" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Pro group")).toBeInTheDocument();
    expect(screen.getByText("promax")).toBeInTheDocument();
    expect(screen.queryByText(/50x/)).not.toBeInTheDocument();
  });
  it("retains KYC membership", () => {
    render(<AccountProMaxBanner planType="promax" kycEnabled />);
    expect(screen.getByText("Pro + KYC groups")).toBeInTheDocument();
  });
  it.each(["pro", "plus", "free", "future"])(
    "does not promote %s",
    (planType) => {
      const { container } = render(<AccountProMaxBanner planType={planType} />);
      expect(container).toBeEmptyDOMElement();
    },
  );
  it("does not style API providers as Pro Max", () => {
    const { container } = render(
      <AccountProMaxBanner planType="promax" providerKind="api_key" />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
