import { useQuery } from "@tanstack/react-query";

import {
  getBridgeRuntime,
  getDashboardModels,
  getDashboardOverview,
  getResetTrackers,
} from "@/features/dashboard/api";
import {
  DEFAULT_OVERVIEW_TIMEFRAME,
  type OverviewTimeframe,
} from "@/features/dashboard/schemas";

export function useDashboard(timeframe: OverviewTimeframe = DEFAULT_OVERVIEW_TIMEFRAME) {
  return useQuery({
    queryKey: ["dashboard", "overview", timeframe],
    queryFn: () => getDashboardOverview({ timeframe }),
    refetchInterval: 30_000,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
  });
}

export function useBridgeRuntime() {
  return useQuery({
    queryKey: ["dashboard", "bridgeRuntime"],
    queryFn: () => getBridgeRuntime(100),
    refetchInterval: 60_000,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
  });
}

export function useResetTrackers() {
  return useQuery({
    queryKey: ["dashboard", "resetTrackers"],
    queryFn: () => getResetTrackers(false),
    refetchInterval: 120_000,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
  });
}

export function useDashboardModels() {
  return useQuery({
    queryKey: ["dashboard", "models"],
    queryFn: () => getDashboardModels(false),
    refetchInterval: 60_000,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
  });
}
