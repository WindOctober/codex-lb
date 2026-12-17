import { useCallback, useMemo } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";

import { AlertMessage } from "@/components/alert-message";
import { useAccountMutations } from "@/features/accounts/hooks/use-accounts";
import { getDashboardModels, getResetTrackers } from "@/features/dashboard/api";
import { AccountCards } from "@/features/dashboard/components/account-cards";
import { BridgeRuntimePanel } from "@/features/dashboard/components/bridge-runtime-panel";
import { DashboardSkeleton } from "@/features/dashboard/components/dashboard-skeleton";
import { OverviewTimeframeSelect } from "@/features/dashboard/components/filters/overview-timeframe-select";
import { RequestFilters } from "@/features/dashboard/components/filters/request-filters";
import { ModelCatalogCard } from "@/features/dashboard/components/model-catalog-card";
import { RecentRequestsTable } from "@/features/dashboard/components/recent-requests-table";
import { ResetTrackerCards } from "@/features/dashboard/components/reset-tracker-cards";
import { StatsGrid } from "@/features/dashboard/components/stats-grid";
import {
  useBridgeRuntime,
  useDashboard,
  useDashboardModels,
  useResetTrackers,
} from "@/features/dashboard/hooks/use-dashboard";
import { useRequestLogs } from "@/features/dashboard/hooks/use-request-logs";
import { buildDashboardStats } from "@/features/dashboard/utils";
import {
  DEFAULT_OVERVIEW_TIMEFRAME,
  parseOverviewTimeframe,
  type AccountSummary,
  type OverviewTimeframe,
} from "@/features/dashboard/schemas";
import { REQUEST_STATUS_LABELS } from "@/utils/constants";
import { formatModelLabel, formatSlug } from "@/utils/formatters";

const MODEL_OPTION_DELIMITER = ":::";

function domainFromEmail(email: string | null | undefined): string | null {
  const normalized = (email ?? "").trim().toLowerCase();
  const at = normalized.lastIndexOf("@");
  if (at <= 0 || at === normalized.length - 1) {
    return null;
  }
  return normalized.slice(at + 1);
}

function domainForGroupedAccount(account: AccountSummary): string | null {
  if (account.accountId.startsWith("domain:")) {
    return account.accountId.slice("domain:".length).trim().toLowerCase() || null;
  }
  const displayName = account.displayName?.trim().toLowerCase();
  if (displayName && !displayName.includes("@")) {
    return displayName;
  }
  return null;
}

function enrichGroupedAccountAvailability(
  groupedAccounts: AccountSummary[],
  sourceAccounts: AccountSummary[],
): AccountSummary[] {
  const byDomain = new Map<string, AccountSummary[]>();
  for (const account of sourceAccounts) {
    if ((account.providerKind ?? "openai_oauth") !== "openai_oauth") {
      continue;
    }
    const domain = domainFromEmail(account.email);
    if (!domain) {
      continue;
    }
    byDomain.set(domain, [...(byDomain.get(domain) ?? []), account]);
  }

  return groupedAccounts.map((account) => {
    if (account.availability) {
      return account;
    }
    const domain = domainForGroupedAccount(account);
    const members = domain ? byDomain.get(domain) : null;
    if (!members || members.length <= 1) {
      return account;
    }
    return {
      ...account,
      availability: {
        total: members.length,
        active: members.filter((member) => member.status === "active").length,
        rateLimited: members.filter((member) => member.status === "rate_limited").length,
        quotaLimited: members.filter((member) => member.status === "quota_exceeded").length,
        paused: members.filter((member) => member.status === "paused").length,
        deactivated: members.filter((member) => member.status === "deactivated").length,
      },
    };
  }).filter((account) => !isFullyDeactivatedGroupedAccount(account));
}

function isFullyDeactivatedGroupedAccount(account: AccountSummary): boolean {
  const availability = account.availability;
  return Boolean(availability && availability.total > 0 && availability.deactivated >= availability.total);
}

export function DashboardPage() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const overviewTimeframe = useMemo(
    () => parseOverviewTimeframe(searchParams.get("overviewTimeframe")),
    [searchParams],
  );
  const dashboardQuery = useDashboard(overviewTimeframe);
  const bridgeRuntimeQuery = useBridgeRuntime();
  const resetTrackersQuery = useResetTrackers();
  const modelsQuery = useDashboardModels();
  const { filters, logsQuery, optionsQuery, updateFilters } = useRequestLogs();
  const { resumeMutation } = useAccountMutations();

  const isRefreshing =
    dashboardQuery.isFetching ||
    bridgeRuntimeQuery.isFetching ||
    resetTrackersQuery.isFetching ||
    modelsQuery.isFetching ||
    logsQuery.isFetching;

  const handleRefreshModels = useCallback(() => {
    void queryClient.fetchQuery({
      queryKey: ["dashboard", "models"],
      queryFn: () => getDashboardModels(true),
    });
    void queryClient.invalidateQueries({ queryKey: ["accounts", "list"] });
  }, [queryClient]);

  const handleRefresh = useCallback(() => {
    void queryClient.invalidateQueries({
      predicate: (query) =>
        query.queryKey[0] === "dashboard" &&
        query.queryKey[1] !== "resetTrackers" &&
        query.queryKey[1] !== "models",
    });
    void queryClient.fetchQuery({
      queryKey: ["dashboard", "resetTrackers"],
      queryFn: () => getResetTrackers(true),
    });
    void queryClient.fetchQuery({
      queryKey: ["dashboard", "models"],
      queryFn: () => getDashboardModels(true),
    });
  }, [queryClient]);

  const handleOverviewTimeframeChange = useCallback(
    (timeframe: OverviewTimeframe) => {
      const next = new URLSearchParams(searchParams);
      if (timeframe === DEFAULT_OVERVIEW_TIMEFRAME) {
        next.delete("overviewTimeframe");
      } else {
        next.set("overviewTimeframe", timeframe);
      }
      setSearchParams(next);
    },
    [searchParams, setSearchParams],
  );

  const handleAccountAction = useCallback(
    (account: AccountSummary, action: string) => {
      switch (action) {
        case "details":
          navigate(`/accounts?selected=${account.accountId}`);
          break;
        case "resume":
          void resumeMutation.mutateAsync(account.accountId);
          break;
        case "reauth":
          navigate(`/accounts?selected=${account.accountId}`);
          break;
      }
    },
    [navigate, resumeMutation],
  );

  const overview = dashboardQuery.data;
  const groupedAccounts = useMemo(() => {
    if (!overview) {
      return [];
    }
    const accounts = overview.groupedAccounts?.length ? overview.groupedAccounts : overview.accounts;
    return enrichGroupedAccountAvailability(accounts, overview.accounts);
  }, [overview]);
  const logPage = logsQuery.data;

  const stats = useMemo(() => (overview ? buildDashboardStats(overview) : null), [overview]);

  const accountOptions = useMemo(() => {
    const entries = new Map<string, { label: string; isEmail: boolean }>();
    for (const account of overview?.accounts ?? []) {
      const raw = account.displayName || account.email || account.accountId;
      const isEmail = !!account.email && raw === account.email;
      entries.set(account.accountId, { label: raw, isEmail });
    }
    return (optionsQuery.data?.accountIds ?? []).map((accountId) => {
      const entry = entries.get(accountId);
      return {
        value: accountId,
        label: entry?.label ?? accountId,
        isEmail: entry?.isEmail ?? false,
      };
    });
  }, [optionsQuery.data?.accountIds, overview?.accounts]);

  const modelOptions = useMemo(
    () =>
      (optionsQuery.data?.modelOptions ?? []).map((option) => ({
        value: `${option.model}${MODEL_OPTION_DELIMITER}${option.reasoningEffort ?? ""}`,
        label: formatModelLabel(option.model, option.reasoningEffort),
      })),
    [optionsQuery.data?.modelOptions],
  );

  const statusOptions = useMemo(
    () =>
      (optionsQuery.data?.statuses ?? []).map((status) => ({
        value: status,
        label: REQUEST_STATUS_LABELS[status] ?? formatSlug(status),
      })),
    [optionsQuery.data?.statuses],
  );

  const errorMessage =
    (dashboardQuery.error instanceof Error && dashboardQuery.error.message) ||
    (bridgeRuntimeQuery.error instanceof Error && bridgeRuntimeQuery.error.message) ||
    (logsQuery.error instanceof Error && logsQuery.error.message) ||
    (optionsQuery.error instanceof Error && optionsQuery.error.message) ||
    null;

  return (
    <div className="animate-fade-in-up space-y-8">
      {/* Page header */}
      <div className="flex items-start justify-between">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Dashboard</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            Overview, account health, and recent request logs.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <OverviewTimeframeSelect
            value={overviewTimeframe}
            onChange={handleOverviewTimeframeChange}
          />
          <button
            type="button"
            onClick={handleRefresh}
            disabled={isRefreshing}
            className="inline-flex h-8 w-8 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground disabled:pointer-events-none disabled:opacity-50"
            title="Refresh dashboard"
          >
            <RefreshCw className={`h-4 w-4${isRefreshing ? " animate-spin" : ""}`} />
          </button>
        </div>
      </div>

      {errorMessage ? <AlertMessage variant="error">{errorMessage}</AlertMessage> : null}

      {!stats || !logPage ? (
        <DashboardSkeleton />
      ) : (
        <>
          <StatsGrid stats={stats} />

          <ResetTrackerCards
            data={resetTrackersQuery.data}
            isLoading={resetTrackersQuery.isLoading}
          />

          <ModelCatalogCard
            data={modelsQuery.data}
            isLoading={modelsQuery.isLoading}
            isRefreshing={modelsQuery.isFetching}
            onRefresh={handleRefreshModels}
          />

          <section className="space-y-4">
            <div className="flex items-center gap-3">
              <h2 className="text-[13px] font-medium uppercase tracking-wider text-muted-foreground">HTTP Bridge</h2>
              <div className="h-px flex-1 bg-border" />
            </div>
            <BridgeRuntimePanel runtime={bridgeRuntimeQuery.data} isLoading={bridgeRuntimeQuery.isLoading} />
          </section>

          <section className="space-y-4">
            <div className="flex items-center gap-3">
              <h2 className="text-[13px] font-medium uppercase tracking-wider text-muted-foreground">Accounts</h2>
              <div className="h-px flex-1 bg-border" />
            </div>
            <AccountCards accounts={groupedAccounts} onAction={handleAccountAction} />
          </section>

          <section className="space-y-4">
            <div className="flex items-center gap-3">
              <h2 className="text-[13px] font-medium uppercase tracking-wider text-muted-foreground">Request Logs</h2>
              <div className="h-px flex-1 bg-border" />
            </div>
            <RequestFilters
              filters={filters}
              accountOptions={accountOptions}
              modelOptions={modelOptions}
              statusOptions={statusOptions}
              onSearchChange={(search) => updateFilters({ search, offset: 0 })}
              onTimeframeChange={(timeframe) => updateFilters({ timeframe, offset: 0 })}
              onAccountChange={(accountIds) => updateFilters({ accountIds, offset: 0 })}
              onModelChange={(modelOptionsSelected) =>
                updateFilters({ modelOptions: modelOptionsSelected, offset: 0 })
              }
              onStatusChange={(statuses) => updateFilters({ statuses, offset: 0 })}
              onReset={() =>
                updateFilters({
                  search: "",
                  timeframe: "all",
                  accountIds: [],
                  modelOptions: [],
                  statuses: [],
                  offset: 0,
                })
              }
            />
            <div className="transition-opacity duration-200">
              <RecentRequestsTable
                requests={logPage.requests}
                accounts={overview?.accounts ?? []}
                total={logPage.total}
                limit={filters.limit}
                offset={filters.offset}
                hasMore={logPage.hasMore}
                onLimitChange={(limit) => updateFilters({ limit, offset: 0 })}
                onOffsetChange={(offset) => updateFilters({ offset })}
              />
            </div>
          </section>
        </>
      )}

    </div>
  );
}
