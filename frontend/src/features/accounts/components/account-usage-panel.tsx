import { useState } from "react";

import { AccountQualityPanel } from "@/features/accounts/components/account-quality-panel";
import { Button } from "@/components/ui/button";
import { Clock } from "lucide-react";

import { cn } from "@/lib/utils";
import { AccountQuotaTimelineChart } from "@/features/accounts/components/account-quota-timeline-chart";
import { AccountTrendChart } from "@/features/accounts/components/account-trend-chart";
import type {
  AccountSummary,
  AccountTrendsResponse,
} from "@/features/accounts/schemas";
import { quotaBarColor, quotaBarTrack } from "@/utils/account-status";
import {
  formatCompactNumber,
  formatCurrency,
  formatPercentNullable,
  formatQuotaResetLabel,
} from "@/utils/formatters";

export type AccountUsagePanelProps = {
  account: AccountSummary;
  trends?: AccountTrendsResponse | null;
};

function QuotaRow({
  label,
  percent,
  resetAt,
}: {
  label: string;
  percent: number | null;
  resetAt: string | null | undefined;
}) {
  const clamped = percent === null ? 0 : Math.max(0, Math.min(100, percent));
  const hasPercent = percent !== null;
  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between text-xs">
        <span className="font-medium">{label} remaining</span>
        <span
          className={cn(
            "tabular-nums font-medium",
            !hasPercent
              ? "text-muted-foreground"
              : clamped >= 70
                ? "text-emerald-600 dark:text-emerald-400"
                : clamped >= 30
                  ? "text-amber-600 dark:text-amber-400"
                  : "text-red-600 dark:text-red-400",
          )}
        >
          {formatPercentNullable(percent)}
        </span>
      </div>
      <div
        className={cn(
          "h-1.5 w-full overflow-hidden rounded-full",
          quotaBarTrack(clamped),
        )}
      >
        <div
          className={cn(
            "h-full rounded-full transition-all duration-500 ease-out",
            quotaBarColor(clamped),
          )}
          style={{ width: `${clamped}%` }}
        />
      </div>
      <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
        <Clock className="h-3 w-3 shrink-0" />
        <span>Reset {formatQuotaResetLabel(resetAt ?? null)}</span>
      </div>
    </div>
  );
}

export function AccountUsagePanel({ account, trends }: AccountUsagePanelProps) {
  const [view, setView] = useState<"monitor" | "quota">("monitor");
  const primary = account.usage?.primaryRemainingPercent ?? null;
  const secondary = account.usage?.secondaryRemainingPercent ?? null;
  const requestUsage = account.requestUsage ?? null;
  const hasRequestUsage = (requestUsage?.requestCount ?? 0) > 0;
  const weeklyOnly =
    account.windowMinutesPrimary == null &&
    account.windowMinutesSecondary != null;
  const hasQuotaTimeline = (trends?.quotaTimeline.length ?? 0) > 0;
  const hasTrends =
    trends && (trends.primary.length > 0 || trends.secondary.length > 0);

  return (
    <div className="space-y-4 rounded-lg border bg-muted/30 p-4">
      <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
        Usage
      </h3>
      <div
        className={cn("grid gap-4", weeklyOnly ? "grid-cols-1" : "grid-cols-2")}
      >
        {!weeklyOnly && (
          <QuotaRow
            label="5h"
            percent={primary}
            resetAt={account.resetAtPrimary}
          />
        )}
        <QuotaRow
          label="Weekly"
          percent={secondary}
          resetAt={account.resetAtSecondary}
        />
      </div>
      <div className="rounded-md border bg-background/60 px-3 py-2">
        <p className="text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
          Request logs total
        </p>
        {hasRequestUsage ? (
          <p className="mt-1 text-xs tabular-nums text-muted-foreground">
            {formatCompactNumber(requestUsage?.totalTokens)} tok |{" "}
            {formatCompactNumber(requestUsage?.cachedInputTokens)} cached |{" "}
            {formatCompactNumber(requestUsage?.requestCount)} req |{" "}
            {formatCurrency(requestUsage?.totalCostUsd)}
          </p>
        ) : (
          <p className="mt-1 text-xs text-muted-foreground">
            No request usage yet.
          </p>
        )}
      </div>
      <div
        className="flex items-center gap-2"
        role="group"
        aria-label="账号图表视图"
      >
        <Button
          type="button"
          size="sm"
          variant={view === "monitor" ? "secondary" : "ghost"}
          aria-pressed={view === "monitor"}
          onClick={() => setView("monitor")}
        >
          质量监测
        </Button>
        <Button
          type="button"
          size="sm"
          variant={view === "quota" ? "secondary" : "ghost"}
          aria-pressed={view === "quota"}
          onClick={() => setView("quota")}
        >
          Quota timeline
        </Button>
      </div>
      {view === "monitor" ? <AccountQualityPanel account={account} /> : null}
      {view === "quota" ? (
        <>
          {hasQuotaTimeline ? (
            <div className="pt-3">
              <div className="mb-2 flex items-center justify-between">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                  Quota timeline
                </h4>
                <div className="flex items-center gap-3 text-[10px] text-muted-foreground">
                  <span className="flex items-center gap-1.5">
                    <span className="inline-block h-2 w-2 rounded-sm bg-chart-1" />
                    5h used
                  </span>
                  <span className="flex items-center gap-1.5">
                    <span className="inline-block h-2 w-2 rounded-full bg-chart-2" />
                    Weekly left
                  </span>
                  <span className="flex items-center gap-1.5">
                    <span className="inline-block h-2 w-2 rounded-full bg-chart-3" />
                    7d reset
                  </span>
                </div>
              </div>
              <AccountQuotaTimelineChart
                buckets={trends?.quotaTimeline ?? []}
              />
            </div>
          ) : (
            hasTrends && (
              <div className="pt-3">
                <div className="mb-2 flex items-center justify-between">
                  <h4 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                    7-day trend
                  </h4>
                  <div className="flex items-center gap-3 text-[10px] text-muted-foreground">
                    <span className="flex items-center gap-1.5">
                      <span className="inline-block h-2 w-2 rounded-full bg-chart-1" />
                      5h
                    </span>
                    <span className="flex items-center gap-1.5">
                      <span className="inline-block h-2 w-2 rounded-full bg-chart-2" />
                      Weekly
                    </span>
                  </div>
                </div>
                <AccountTrendChart
                  primary={trends.primary}
                  secondary={trends.secondary}
                />
              </div>
            )
          )}
          {!hasQuotaTimeline && !hasTrends ? (
            <p className="py-8 text-center text-sm text-muted-foreground">
              暂无额度历史。
            </p>
          ) : null}
        </>
      ) : null}
    </div>
  );
}
