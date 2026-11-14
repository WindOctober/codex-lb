// @vitest-environment jsdom

import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";

import {
  detectCompletedWatchedActivities,
  LEGACY_PROCESS_COMPLETION_WATCH_STORAGE_KEY,
  migrateLegacyWatchedPids,
  PROCESS_COMPLETION_WATCH_STORAGE_KEY,
  requestProcessCompletionNotificationPermission,
  showProcessCompletionNotification,
  useProcessCompletionWatch,
} from "@/features/processes/hooks/use-process-completion-watch";
import type { ProcessActivity, ProcessTreeNode } from "@/features/processes/schemas";

const toastMocks = vi.hoisted(() => ({
  success: vi.fn(),
  warning: vi.fn(),
}));

vi.mock("sonner", () => ({
  toast: toastMocks,
}));

function createTree(overrides: Partial<ProcessTreeNode> = {}): ProcessTreeNode {
  return {
    pid: 123,
    ppid: 1,
    pgid: 123,
    sid: 123,
    state: "S",
    statusLabel: "Running",
    startedAt: "2026-06-16T10:00:00Z",
    elapsedSeconds: 10,
    commandName: "codex",
    commandKind: "codex_exec",
    displayCommand: "codex exec",
    role: "Codex exec",
    taskLabel: "Workspace job",
    lifecycleStatus: "running",
    endedAt: null,
    readAt: null,
    cwd: "/workspace",
    repoPath: "/workspace",
    children: [],
    ...overrides,
  };
}

function createActivity(overrides: Partial<ProcessActivity> = {}): ProcessActivity {
  return {
    activityId: "process_opaque",
    activityKind: "process_tree",
    surface: "exec",
    displayLabel: "Workspace job",
    workspaceLabel: "workspace",
    activityStatus: "recently_seen",
    statusObservedAt: "2026-06-16T10:00:10Z",
    lastSeenAt: "2026-06-16T10:00:10Z",
    lifecycleStatus: "running",
    startedAt: "2026-06-16T10:00:00Z",
    endedAt: null,
    readAt: null,
    kycRouting: "unknown",
    riskStatus: "unknown",
    newSessionRequired: false,
    policyUpdatedAt: null,
    threads: [],
    processTree: createTree(),
    ...overrides,
  };
}

function installNotificationMock(permission: NotificationPermission) {
  type NotificationInstance = {
    title: string;
    options?: NotificationOptions;
    close: ReturnType<typeof vi.fn>;
    onclick: ((event: Event) => void) | null;
  };
  const instances: NotificationInstance[] = [];
  const requestPermission = vi.fn().mockResolvedValue(permission);
  const focus = vi.spyOn(window, "focus").mockImplementation(() => undefined);
  class NotificationMock implements NotificationInstance {
    static requestPermission = requestPermission;

    static get permission() {
      return permission;
    }

    close = vi.fn();
    onclick: ((event: Event) => void) | null = null;
    title: string;
    options?: NotificationOptions;

    constructor(title: string, options?: NotificationOptions) {
      this.title = title;
      this.options = options;
      instances.push(this);
    }
  }
  vi.stubGlobal("Notification", NotificationMock);
  return { instances, requestPermission, focus };
}

describe("process completion watch helpers", () => {
  beforeEach(() => {
    toastMocks.success.mockReset();
    toastMocks.warning.mockReset();
    window.localStorage.clear();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("detects a watched process activity transition from running to ended", () => {
    const endedActivity = createActivity({
      lifecycleStatus: "ended",
      endedAt: "2026-06-16T10:01:00Z",
      processTree: createTree({ lifecycleStatus: "ended" }),
    });
    const result = detectCompletedWatchedActivities(
      [endedActivity],
      new Map([[endedActivity.activityId, { activityStatus: "recently_seen", lifecycleStatus: "running" }]]),
      new Set([endedActivity.activityId]),
    );

    expect(result.completedActivities).toEqual([endedActivity]);
    expect(result.nextLifecycleById.get(endedActivity.activityId)?.lifecycleStatus).toBe("ended");

    const repeated = detectCompletedWatchedActivities(
      [endedActivity],
      result.nextLifecycleById,
      new Set([endedActivity.activityId]),
    );

    expect(repeated.completedActivities).toEqual([]);
  });

  it("detects a watched VS Code inference transition to recently seen", () => {
    const session = createActivity({
      activityId: "session_opaque",
      activityKind: "codex_session",
      surface: "vscode",
      activityStatus: "recently_seen",
      processTree: null,
    });
    const result = detectCompletedWatchedActivities(
      [session],
      new Map([[session.activityId, { activityStatus: "inference_active", lifecycleStatus: "running" }]]),
      new Set([session.activityId]),
    );

    expect(result.completedActivities).toEqual([session]);
  });

  it("keeps a watched VS Code inference armed when activity evidence becomes unknown", () => {
    const session = createActivity({
      activityId: "session_opaque",
      activityKind: "codex_session",
      surface: "vscode",
      activityStatus: "unknown",
      processTree: null,
    });
    const result = detectCompletedWatchedActivities(
      [session],
      new Map([[session.activityId, { activityStatus: "inference_active", lifecycleStatus: "running" }]]),
      new Set([session.activityId]),
    );

    expect(result.completedActivities).toEqual([]);
    expect(result.nextLifecycleById.get(session.activityId)?.activityStatus).toBe("unknown");
  });

  it("does not report already-ended watched activities on first observation", () => {
    const endedActivity = createActivity({ lifecycleStatus: "ended" });
    const result = detectCompletedWatchedActivities(
      [endedActivity],
      new Map(),
      new Set([endedActivity.activityId]),
    );

    expect(result.completedActivities).toEqual([]);
  });

  it("migrates legacy watched PIDs to opaque activity IDs", () => {
    const activity = createActivity();
    window.localStorage.setItem(LEGACY_PROCESS_COMPLETION_WATCH_STORAGE_KEY, JSON.stringify([123, 999]));

    const migrated = migrateLegacyWatchedPids([activity], new Set());

    expect([...migrated]).toEqual([activity.activityId]);
    expect(window.localStorage.getItem(LEGACY_PROCESS_COMPLETION_WATCH_STORAGE_KEY)).toBe(
      JSON.stringify([999]),
    );
    expect(window.localStorage.getItem(PROCESS_COMPLETION_WATCH_STORAGE_KEY)).toBe(
      JSON.stringify([activity.activityId]),
    );
  });

  it("keeps unmatched legacy PIDs and retries migration on a later poll", async () => {
    window.localStorage.setItem(LEGACY_PROCESS_COMPLETION_WATCH_STORAGE_KEY, JSON.stringify([123, 999]));
    const initialActivity = createActivity();
    const laterActivity = createActivity({
      activityId: "process_later",
      processTree: createTree({ pid: 999 }),
    });
    const { result, rerender } = renderHook(
      ({ activities }) => useProcessCompletionWatch(activities),
      { initialProps: { activities: [initialActivity] } },
    );

    await waitFor(() => {
      expect(result.current.isWatched(initialActivity.activityId)).toBe(true);
      expect(window.localStorage.getItem(LEGACY_PROCESS_COMPLETION_WATCH_STORAGE_KEY)).toBe(
        JSON.stringify([999]),
      );
    });
    expect(result.current.isWatched(laterActivity.activityId)).toBe(false);

    rerender({ activities: [laterActivity] });

    await waitFor(() => {
      expect(result.current.isWatched(laterActivity.activityId)).toBe(true);
    });
    expect(window.localStorage.getItem(LEGACY_PROCESS_COMPLETION_WATCH_STORAGE_KEY)).toBeNull();
    expect(window.localStorage.getItem(PROCESS_COMPLETION_WATCH_STORAGE_KEY)).toBe(
      JSON.stringify([initialActivity.activityId, laterActivity.activityId].sort()),
    );
  });

  it("shows a prompt-safe browser notification and in-app fallback", () => {
    const notification = installNotificationMock("granted");
    const activity = createActivity();

    showProcessCompletionNotification(activity);

    expect(notification.instances).toHaveLength(1);
    expect(notification.instances[0].title).toBe("Codex activity completed");
    expect(notification.instances[0].options?.body).toBe("Workspace job");
    expect(toastMocks.success).toHaveBeenCalledWith("Activity completed: Workspace job");
  });

  it("returns false when browser notification permission is blocked", async () => {
    const notification = installNotificationMock("denied");

    await expect(requestProcessCompletionNotificationPermission()).resolves.toBe(false);

    expect(notification.requestPermission).not.toHaveBeenCalled();
    expect(toastMocks.warning).toHaveBeenCalledWith("Browser notification permission is blocked");
  });
});
