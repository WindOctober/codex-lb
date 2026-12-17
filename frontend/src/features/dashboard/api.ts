import { get } from "@/lib/api-client";

import {
  BridgeRuntimeSchema,
  DEFAULT_OVERVIEW_TIMEFRAME,
  DashboardModelCatalogResponseSchema,
  DashboardOverviewSchema,
  RequestLogFilterOptionsSchema,
  RequestLogsResponseSchema,
  ResetTrackersResponseSchema,
  type OverviewTimeframe,
} from "@/features/dashboard/schemas";

const DASHBOARD_PATH = "/api/dashboard";
const REQUEST_LOGS_PATH = "/api/request-logs";

export type RequestLogsListFilters = {
  limit?: number;
  offset?: number;
  search?: string;
  accountIds?: string[];
  statuses?: string[];
  modelOptions?: string[];
  since?: string;
  until?: string;
};

export type RequestLogFacetFilters = {
  since?: string;
  until?: string;
  accountIds?: string[];
  modelOptions?: string[];
};

export type DashboardOverviewParams = {
  timeframe?: OverviewTimeframe;
};

function appendMany(params: URLSearchParams, key: string, values?: string[]): void {
  if (!values || values.length === 0) {
    return;
  }
  for (const value of values) {
    if (value) {
      params.append(key, value);
    }
  }
}

export function getDashboardOverview(params: DashboardOverviewParams = {}) {
  const query = new URLSearchParams();
  query.set("timeframe", params.timeframe ?? DEFAULT_OVERVIEW_TIMEFRAME);
  return get(`${DASHBOARD_PATH}/overview?${query.toString()}`, DashboardOverviewSchema);
}

export function getBridgeRuntime(limit = 100) {
  const query = new URLSearchParams();
  query.set("limit", String(limit));
  return get(`${DASHBOARD_PATH}/bridge-runtime?${query.toString()}`, BridgeRuntimeSchema);
}

export function getResetTrackers(refresh = false) {
  const suffix = refresh ? "?refresh=true" : "";
  return get(`${DASHBOARD_PATH}/reset-trackers${suffix}`, ResetTrackersResponseSchema);
}

export function getDashboardModels(refresh = false) {
  const suffix = refresh ? "?refresh=true" : "";
  return get(`${DASHBOARD_PATH}/models${suffix}`, DashboardModelCatalogResponseSchema);
}

export function getRequestLogs(params: RequestLogsListFilters = {}) {
  const query = new URLSearchParams();
  if (typeof params.limit === "number") {
    query.set("limit", String(params.limit));
  }
  if (typeof params.offset === "number") {
    query.set("offset", String(params.offset));
  }
  if (params.search) {
    query.set("search", params.search);
  }
  appendMany(query, "accountId", params.accountIds);
  appendMany(query, "status", params.statuses);
  appendMany(query, "modelOption", params.modelOptions);
  if (params.since) {
    query.set("since", params.since);
  }
  if (params.until) {
    query.set("until", params.until);
  }
  const suffix = query.size > 0 ? `?${query.toString()}` : "";
  return get(`${REQUEST_LOGS_PATH}${suffix}`, RequestLogsResponseSchema);
}

export function getRequestLogOptions(params: RequestLogFacetFilters = {}) {
  const query = new URLSearchParams();
  if (params.since) {
    query.set("since", params.since);
  }
  if (params.until) {
    query.set("until", params.until);
  }
  appendMany(query, "accountId", params.accountIds);
  appendMany(query, "modelOption", params.modelOptions);
  const suffix = query.size > 0 ? `?${query.toString()}` : "";
  return get(`${REQUEST_LOGS_PATH}/options${suffix}`, RequestLogFilterOptionsSchema);
}
