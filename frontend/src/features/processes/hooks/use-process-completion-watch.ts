import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import type { ProcessActivity } from "@/features/processes/schemas";

export const PROCESS_COMPLETION_WATCH_STORAGE_KEY = "codex-lb-process-completion-watch:v2";
export const LEGACY_PROCESS_COMPLETION_WATCH_STORAGE_KEY = "codex-lb-process-completion-watch:v1";

type ActivityLifecycleSnapshot = Pick<ProcessActivity, "activityStatus" | "lifecycleStatus">;

function loadWatchedActivityIds(): Set<string> {
  if (typeof window === "undefined") {
    return new Set();
  }
  try {
    const raw = window.localStorage.getItem(PROCESS_COMPLETION_WATCH_STORAGE_KEY);
    if (!raw) {
      return new Set();
    }
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) {
      return new Set();
    }
    return new Set(parsed.filter((value): value is string => typeof value === "string" && value.length > 0));
  } catch {
    return new Set();
  }
}

function saveWatchedActivityIds(activityIds: Set<string>): boolean {
  if (typeof window === "undefined") {
    return false;
  }
  try {
    window.localStorage.setItem(
      PROCESS_COMPLETION_WATCH_STORAGE_KEY,
      JSON.stringify([...activityIds].sort()),
    );
    return true;
  } catch {
    // localStorage may be unavailable in private browsing or restricted contexts.
    return false;
  }
}

export function migrateLegacyWatchedPids(
  activities: ProcessActivity[],
  currentActivityIds: Set<string>,
): Set<string> {
  if (typeof window === "undefined") {
    return currentActivityIds;
  }
  let parsed: unknown;
  try {
    const raw = window.localStorage.getItem(LEGACY_PROCESS_COMPLETION_WATCH_STORAGE_KEY);
    if (!raw) {
      return currentActivityIds;
    }
    parsed = JSON.parse(raw);
  } catch {
    return currentActivityIds;
  }
  if (!Array.isArray(parsed)) {
    return currentActivityIds;
  }

  const activityIdByPid = new Map<number, string>();
  for (const activity of activities) {
    if (activity.processTree) {
      activityIdByPid.set(activity.processTree.pid, activity.activityId);
    }
  }
  const next = new Set(currentActivityIds);
  const unmatchedPids: number[] = [];
  for (const value of parsed) {
    if (!Number.isInteger(value)) {
      continue;
    }
    const activityId = activityIdByPid.get(value as number);
    if (activityId) {
      next.add(activityId);
    } else {
      unmatchedPids.push(value as number);
    }
  }
  if (!saveWatchedActivityIds(next)) {
    return next;
  }
  try {
    if (unmatchedPids.length > 0) {
      window.localStorage.setItem(
        LEGACY_PROCESS_COMPLETION_WATCH_STORAGE_KEY,
        JSON.stringify([...new Set(unmatchedPids)].sort((left, right) => left - right)),
      );
    } else {
      window.localStorage.removeItem(LEGACY_PROCESS_COMPLETION_WATCH_STORAGE_KEY);
    }
  } catch {
    // Keep the in-memory migration when storage is unavailable.
  }
  return next;
}

function browserNotificationsSupported(): boolean {
  return typeof window !== "undefined" && "Notification" in window;
}

export async function requestProcessCompletionNotificationPermission(): Promise<boolean> {
  if (!browserNotificationsSupported()) {
    toast.warning("Browser notifications are not supported");
    return false;
  }
  if (Notification.permission === "granted") {
    return true;
  }
  if (Notification.permission === "denied") {
    toast.warning("Browser notification permission is blocked");
    return false;
  }
  const permission = await Notification.requestPermission();
  if (permission !== "granted") {
    toast.warning("Browser notification permission was not granted");
    return false;
  }
  return true;
}

export function showProcessCompletionNotification(activity: ProcessActivity): void {
  const body = activity.displayLabel;
  if (browserNotificationsSupported() && Notification.permission === "granted") {
    try {
      const notification = new Notification("Codex activity completed", {
        body,
        tag: `codex-lb-activity-${activity.activityId}`,
      });
      notification.onclick = () => {
        window.focus();
        notification.close();
      };
    } catch {
      // Keep the in-app fallback below.
    }
  }
  toast.success(`Activity completed: ${activity.displayLabel}`);
}

function activityCompleted(
  previous: ActivityLifecycleSnapshot | undefined,
  current: ProcessActivity,
): boolean {
  if (!previous) {
    return false;
  }
  if (previous.lifecycleStatus === "running" && current.lifecycleStatus === "ended") {
    return true;
  }
  return previous.activityStatus === "inference_active" && current.activityStatus === "recently_seen";
}

export function detectCompletedWatchedActivities(
  activities: ProcessActivity[],
  previousLifecycleById: Map<string, ActivityLifecycleSnapshot>,
  watchedActivityIds: Set<string>,
): {
  completedActivities: ProcessActivity[];
  nextLifecycleById: Map<string, ActivityLifecycleSnapshot>;
} {
  const nextLifecycleById = new Map<string, ActivityLifecycleSnapshot>();
  const completedActivities: ProcessActivity[] = [];

  for (const activity of activities) {
    const snapshot: ActivityLifecycleSnapshot = {
      activityStatus: activity.activityStatus,
      lifecycleStatus: activity.lifecycleStatus,
    };
    nextLifecycleById.set(activity.activityId, snapshot);
    if (
      watchedActivityIds.has(activity.activityId)
      && activityCompleted(previousLifecycleById.get(activity.activityId), activity)
    ) {
      completedActivities.push(activity);
    }
  }

  return { completedActivities, nextLifecycleById };
}

export function canWatchProcessActivity(activity: ProcessActivity): boolean {
  if (activity.lifecycleStatus === "ended") {
    return false;
  }
  return activity.activityKind === "process_tree" || activity.activityStatus === "inference_active";
}

export function useProcessCompletionWatch(activities: ProcessActivity[]) {
  const [watchedActivityIds, setWatchedActivityIds] = useState<Set<string>>(() => loadWatchedActivityIds());
  const watchedActivityIdsRef = useRef(watchedActivityIds);
  const previousLifecycleByIdRef = useRef<Map<string, ActivityLifecycleSnapshot>>(new Map());

  useEffect(() => {
    watchedActivityIdsRef.current = watchedActivityIds;
    saveWatchedActivityIds(watchedActivityIds);
  }, [watchedActivityIds]);

  useEffect(() => {
    if (activities.length === 0) {
      return;
    }
    const migrated = migrateLegacyWatchedPids(activities, watchedActivityIdsRef.current);
    if (migrated.size !== watchedActivityIdsRef.current.size) {
      setWatchedActivityIds(migrated);
    }
  }, [activities]);

  useEffect(() => {
    const { completedActivities, nextLifecycleById } = detectCompletedWatchedActivities(
      activities,
      previousLifecycleByIdRef.current,
      watchedActivityIdsRef.current,
    );
    previousLifecycleByIdRef.current = nextLifecycleById;
    if (completedActivities.length === 0) {
      return;
    }

    queueMicrotask(() => setWatchedActivityIds((current) => {
      const next = new Set(current);
      for (const activity of completedActivities) {
        next.delete(activity.activityId);
      }
      return next;
    }));

    for (const activity of completedActivities) {
      showProcessCompletionNotification(activity);
    }
  }, [activities]);

  const toggleWatch = useCallback(async (activity: ProcessActivity) => {
    if (watchedActivityIdsRef.current.has(activity.activityId)) {
      setWatchedActivityIds((current) => {
        const next = new Set(current);
        next.delete(activity.activityId);
        return next;
      });
      toast.success("Activity watch removed");
      return;
    }
    if (!canWatchProcessActivity(activity)) {
      toast.warning("No active work is available to watch");
      return;
    }
    const allowed = await requestProcessCompletionNotificationPermission();
    if (!allowed) {
      return;
    }
    setWatchedActivityIds((current) => {
      const next = new Set(current);
      next.add(activity.activityId);
      return next;
    });
    toast.success(`Watching activity: ${activity.displayLabel}`);
  }, []);

  const isWatched = useCallback(
    (activityId: string) => watchedActivityIds.has(activityId),
    [watchedActivityIds],
  );

  return {
    isWatched,
    toggleWatch,
    watchedCount: watchedActivityIds.size,
  };
}
