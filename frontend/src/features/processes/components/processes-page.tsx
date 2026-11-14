import { useEffect, useMemo, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Activity,
  Bell,
  BellOff,
  CheckCheck,
  Clock3,
  FolderGit2,
  GitBranch,
  Play,
  RefreshCw,
  ServerCog,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  UsersRound,
} from "lucide-react";
import { toast } from "sonner";

import { AlertMessage } from "@/components/alert-message";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  markProcessActivityRead,
  markUnreadProcessActivitiesReadAndClear,
} from "@/features/processes/api";
import {
  canWatchProcessActivity,
  useProcessCompletionWatch,
} from "@/features/processes/hooks/use-process-completion-watch";
import {
  PROCESS_ACTIVITIES_QUERY_KEY,
  useProcessActivities,
} from "@/features/processes/hooks/use-process-trees";
import type {
  LogicalSessionThreadActivity,
  ProcessActivitiesResponse,
  ProcessActivity,
  ProcessTreeNode,
} from "@/features/processes/schemas";
import { cn } from "@/lib/utils";
import { getErrorMessageOrNull } from "@/utils/errors";

type StatTileProps = {
  label: string;
  value: string;
  tone: "cyan" | "green" | "amber" | "violet";
};

const TONE_CLASSES: Record<StatTileProps["tone"], string> = {
  cyan: "border-cyan-500/20 bg-cyan-500/10 text-cyan-600 dark:text-cyan-300",
  green: "border-emerald-500/20 bg-emerald-500/10 text-emerald-600 dark:text-emerald-300",
  amber: "border-amber-500/20 bg-amber-500/10 text-amber-600 dark:text-amber-300",
  violet: "border-violet-500/20 bg-violet-500/10 text-violet-600 dark:text-violet-300",
};

const RISK_LABELS: Record<ProcessActivity["riskStatus"], string> = {
  ordinary: "Risk ordinary",
  risky: "Risk sensitive",
  indeterminate: "Risk indeterminate",
  pending: "Risk pending",
  failed: "Risk unavailable",
  unknown: "Risk unknown",
};

function formatElapsed(seconds: number | null): string {
  if (seconds === null) return "unknown";
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const remainingSeconds = seconds % 60;
  if (hours > 0) return `${hours}h ${minutes}m`;
  if (minutes > 0) return `${minutes}m ${remainingSeconds}s`;
  return `${remainingSeconds}s`;
}

function formatDateTime(value: string | null): string {
  if (!value) return "unknown";
  return new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).format(new Date(value));
}

function countTreeProcesses(node: ProcessTreeNode): number {
  return 1 + node.children.reduce((total, child) => total + countTreeProcesses(child), 0);
}

function isUnreadEndedActivity(activity: ProcessActivity): boolean {
  return activity.lifecycleStatus === "ended" && activity.readAt === null;
}

function activityStatusLabel(activity: ProcessActivity): string {
  if (isUnreadEndedActivity(activity)) return "Unread ended";
  if (activity.lifecycleStatus === "ended") return "Ended";
  if (activity.activityStatus === "inference_active") return "Inference active";
  if (activity.activityStatus === "recently_seen") return "Recently seen";
  return "Activity unknown";
}

function threadStatusLabel(thread: LogicalSessionThreadActivity): string {
  if (thread.activityStatus === "inference_active") return "Inference active";
  if (thread.activityStatus === "recently_seen") return "Recently seen";
  return "Activity unknown";
}

function activityStatusClass(activity: ProcessActivity): string {
  if (isUnreadEndedActivity(activity)) return "bg-amber-400";
  if (activity.lifecycleStatus === "ended") return "bg-zinc-500";
  if (activity.activityStatus === "inference_active") {
    return "bg-emerald-400 shadow-[0_0_10px_rgba(52,211,153,0.45)]";
  }
  if (activity.activityStatus === "recently_seen") return "bg-cyan-400";
  return "bg-zinc-400";
}

function activityButtonClass(activity: ProcessActivity, selected: boolean): string {
  if (activity.lifecycleStatus === "ended") {
    if (isUnreadEndedActivity(activity)) {
      return selected
        ? "border-amber-400/75 bg-amber-500/20 text-foreground"
        : "border-amber-400/45 bg-amber-500/10 text-foreground hover:bg-amber-500/15";
    }
    return selected
      ? "border-zinc-500/50 bg-zinc-500/15 text-foreground"
      : "border-zinc-500/25 bg-zinc-500/5 text-muted-foreground hover:bg-zinc-500/10";
  }
  if (activity.activityStatus === "inference_active") {
    return selected
      ? "border-emerald-400/70 bg-emerald-500/20 text-foreground shadow-[0_0_0_1px_rgba(52,211,153,0.18)] hover:bg-emerald-500/25"
      : "border-emerald-500/45 bg-emerald-500/15 text-foreground hover:border-emerald-400/60 hover:bg-emerald-500/20";
  }
  if (selected) return "border-primary/60 bg-primary/10 text-foreground shadow-[var(--shadow-xs)]";
  return "border-border bg-background/70 text-muted-foreground hover:border-primary/30 hover:bg-accent/60 hover:text-foreground";
}

function activitySortKey(activity: ProcessActivity): string {
  const lifecycle = activity.lifecycleStatus === "ended" ? "2" : "0";
  const status = activity.activityStatus === "inference_active"
    ? "0"
    : activity.activityStatus === "recently_seen" ? "1" : "2";
  return `${lifecycle}:${status}:${activity.displayLabel}:${activity.activityId}`;
}

function StatTile({ label, value, tone }: StatTileProps) {
  return (
    <div className={cn("rounded-lg border px-4 py-3", TONE_CLASSES[tone])}>
      <div className="text-[11px] font-medium uppercase tracking-wider opacity-80">{label}</div>
      <div className="mt-1 text-2xl font-semibold tracking-tight text-foreground">{value}</div>
    </div>
  );
}

function ProcessIcon({ kind }: { kind: string }) {
  if (kind === "codex_exec") return <Terminal className="h-4 w-4" aria-hidden="true" />;
  if (kind === "mcp_server") return <GitBranch className="h-4 w-4" aria-hidden="true" />;
  return <Activity className="h-4 w-4" aria-hidden="true" />;
}

function PolicyBadges({ activity }: { activity: ProcessActivity }) {
  const routingLabel = activity.kycRouting === "required"
    ? "KYC required"
    : activity.kycRouting === "non_kyc_preferred"
      ? "Non-KYC preferred"
      : activity.kycRouting === "reactive_non_kyc"
        ? "Non-KYC until warning"
        : "KYC unknown";
  return (
    <span className="flex flex-wrap items-center gap-1.5">
      <Badge
        variant="outline"
        className={cn(
          "rounded-md text-[10px]",
          activity.kycRouting === "required" && "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300",
          activity.kycRouting === "non_kyc_preferred" && "border-cyan-500/40 bg-cyan-500/10 text-cyan-700 dark:text-cyan-300",
          activity.kycRouting === "reactive_non_kyc" && "border-sky-500/40 bg-sky-500/10 text-sky-700 dark:text-sky-300",
        )}
      >
        {activity.kycRouting === "non_kyc_preferred" || activity.kycRouting === "reactive_non_kyc"
          ? <ShieldCheck className="mr-1 h-3 w-3" />
          : <ShieldAlert className="mr-1 h-3 w-3" />}
        {routingLabel}
      </Badge>
      <Badge variant="outline" className="rounded-md text-[10px]">
        {RISK_LABELS[activity.riskStatus]}
      </Badge>
      {activity.newSessionRequired ? (
        <Badge className="rounded-md bg-rose-600 text-[10px] text-white hover:bg-rose-600">
          New session required
        </Badge>
      ) : null}
    </span>
  );
}

function ProcessNode({ node, depth = 0 }: { node: ProcessTreeNode; depth?: number }) {
  const path = node.repoPath ?? node.cwd;
  return (
    <div className="relative">
      <div
        className={cn(
          "grid min-h-16 grid-cols-[minmax(0,1fr)_auto] items-start gap-3 border-b border-border/60 px-4 py-3 last:border-b-0",
          depth > 0 && "bg-muted/20",
        )}
        style={{ paddingLeft: `${16 + depth * 24}px` }}
      >
        <div className="min-w-0">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <span className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-md border border-border bg-background text-muted-foreground">
              <ProcessIcon kind={node.commandKind} />
            </span>
            <span className="min-w-0 truncate text-sm font-semibold">{node.taskLabel ?? node.role}</span>
            <Badge variant="secondary" className="rounded-md px-1.5 py-0 text-[10px]">PID {node.pid}</Badge>
            <span className="text-xs text-muted-foreground">{node.statusLabel}</span>
          </div>
          <div className="mt-2 grid gap-1 text-xs text-muted-foreground">
            <div className="min-w-0 truncate font-mono text-[11px] text-foreground/80">{node.displayCommand}</div>
            {path ? (
              <div className="flex min-w-0 items-center gap-1.5">
                <FolderGit2 className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span className="truncate font-mono text-[11px]">{path}</span>
              </div>
            ) : null}
          </div>
        </div>
        <div className="grid min-w-24 justify-items-end gap-1 text-right text-xs text-muted-foreground">
          <span className="inline-flex items-center gap-1">
            <Clock3 className="h-3.5 w-3.5" aria-hidden="true" />
            {formatElapsed(node.elapsedSeconds)}
          </span>
          <span>PPID {node.ppid}</span>
        </div>
      </div>
      {node.children.map((child) => (
        <ProcessNode key={child.pid} node={child} depth={depth + 1} />
      ))}
    </div>
  );
}

type WatchButtonProps = {
  activity: ProcessActivity;
  watched: boolean;
  onToggleWatch: (activity: ProcessActivity) => void;
};

function WatchButton({ activity, watched, onToggleWatch }: WatchButtonProps) {
  return (
    <Button
      type="button"
      size="sm"
      variant={watched ? "secondary" : "outline"}
      className="h-8 gap-1.5 px-2.5 text-xs"
      disabled={!canWatchProcessActivity(activity)}
      onClick={() => onToggleWatch(activity)}
      title={watched ? "Stop watching activity completion" : "Watch activity completion"}
    >
      {watched ? <BellOff className="h-3.5 w-3.5" /> : <Bell className="h-3.5 w-3.5" />}
      {watched ? "Unwatch" : "Watch"}
    </Button>
  );
}

function ProcessTreePanel(props: WatchButtonProps & { tree: ProcessTreeNode }) {
  const { activity, tree, watched, onToggleWatch } = props;
  return (
    <section className="overflow-hidden rounded-lg border border-border bg-card shadow-[var(--shadow-xs)]">
      <div className="flex flex-col gap-3 border-b border-border bg-muted/30 px-4 py-4 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <Play className="h-4 w-4 text-primary" aria-hidden="true" />
            <h2 className="truncate text-base font-semibold tracking-tight">{activity.displayLabel}</h2>
            <span className="inline-flex items-center gap-1 text-xs text-muted-foreground">
              <span className={cn("h-1.5 w-1.5 rounded-full", activityStatusClass(activity))} />
              {activityStatusLabel(activity)}
            </span>
          </div>
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
            <span>{activity.workspaceLabel ?? "Workspace unavailable"}</span>
            <span>Started {formatDateTime(activity.startedAt)}</span>
            <span>{countTreeProcesses(tree)} processes</span>
          </div>
        </div>
        <WatchButton activity={activity} watched={watched} onToggleWatch={onToggleWatch} />
      </div>
      <ProcessNode node={tree} />
    </section>
  );
}

function SessionActivityPanel(props: WatchButtonProps) {
  const { activity, watched, onToggleWatch } = props;
  return (
    <section className="overflow-hidden rounded-lg border border-border bg-card shadow-[var(--shadow-xs)]">
      <div className="flex flex-col gap-3 border-b border-border bg-muted/30 px-4 py-4 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <UsersRound className="h-4 w-4 text-primary" aria-hidden="true" />
            <h2 className="truncate text-base font-semibold tracking-tight">{activity.displayLabel}</h2>
            <span className="inline-flex items-center gap-1 text-xs text-muted-foreground">
              <span className={cn("h-1.5 w-1.5 rounded-full", activityStatusClass(activity))} />
              {activityStatusLabel(activity)}
            </span>
          </div>
          <div className="mt-2"><PolicyBadges activity={activity} /></div>
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
            <span>{activity.surface === "vscode" ? "VS Code session" : "Codex session"}</span>
            <span>{activity.workspaceLabel ?? "Workspace unavailable"}</span>
            <span>Last seen {formatDateTime(activity.lastSeenAt)}</span>
          </div>
        </div>
        <WatchButton activity={activity} watched={watched} onToggleWatch={onToggleWatch} />
      </div>
      <div className="p-4">
        <h3 className="text-[11px] font-medium uppercase tracking-wider text-muted-foreground">
          Child agents · {activity.threads.length}
        </h3>
        {activity.threads.length === 0 ? (
          <p className="mt-3 text-sm text-muted-foreground">No child agents are currently observable.</p>
        ) : (
          <div className="mt-3 grid gap-2">
            {activity.threads.map((thread) => (
              <div key={thread.activityId} className="flex items-center justify-between gap-3 rounded-md border border-border bg-background px-3 py-2.5">
                <div className="min-w-0">
                  <div className="truncate text-sm font-medium">{thread.displayLabel}</div>
                  <div className="mt-1 text-xs text-muted-foreground">Last seen {formatDateTime(thread.lastSeenAt)}</div>
                </div>
                <Badge variant="outline" className="shrink-0 rounded-md text-[10px]">
                  {threadStatusLabel(thread)}
                </Badge>
              </div>
            ))}
          </div>
        )}
      </div>
    </section>
  );
}

function ActivityButton({
  activity,
  selected,
  onSelect,
}: {
  activity: ProcessActivity;
  selected: boolean;
  onSelect: (activityId: string) => void;
}) {
  return (
    <button
      type="button"
      title={activity.displayLabel}
      onClick={() => onSelect(activity.activityId)}
      className={cn(
        "grid min-h-20 w-64 shrink-0 grid-cols-[auto_minmax(0,1fr)] gap-3 rounded-md border px-3 py-3 text-left transition-colors lg:w-full",
        activityButtonClass(activity, selected),
      )}
      aria-pressed={selected}
    >
      <span className="mt-0.5 inline-flex h-8 w-8 items-center justify-center rounded-md border border-border bg-muted/40">
        {activity.activityKind === "codex_session"
          ? <UsersRound className="h-4 w-4" aria-hidden="true" />
          : <Terminal className="h-4 w-4" aria-hidden="true" />}
      </span>
      <span className="min-w-0">
        <span className="block truncate text-sm font-semibold">{activity.displayLabel}</span>
        <span className="mt-1 block truncate text-xs">
          {activity.activityKind === "codex_session"
            ? activity.surface === "vscode" ? "VS Code session" : "Codex session"
            : activity.workspaceLabel ?? "Codex process"}
        </span>
        <span className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px]">
          <span className="inline-flex items-center gap-1">
            <span className={cn("h-1.5 w-1.5 rounded-full", activityStatusClass(activity))} />
            {activityStatusLabel(activity)}
          </span>
          {activity.activityKind === "codex_session" ? <span>{activity.threads.length} agents</span> : null}
        </span>
        {activity.activityKind === "codex_session" ? (
          <span className="mt-2 block"><PolicyBadges activity={activity} /></span>
        ) : null}
      </span>
    </button>
  );
}

function ActivitySelector({
  selectedActivityId,
  activities,
  onSelect,
}: {
  selectedActivityId: string | null;
  activities: ProcessActivity[];
  onSelect: (activityId: string) => void;
}) {
  return (
    <section className="rounded-lg border border-border bg-card p-2 shadow-[var(--shadow-xs)]">
      <div className="mb-2 flex items-center justify-between px-2 pt-1">
        <h2 className="text-[11px] font-medium uppercase tracking-wider text-muted-foreground">Activities</h2>
        <Badge variant="outline" className="rounded-md px-1.5 py-0 text-[10px]">{activities.length}</Badge>
      </div>
      <div className="flex gap-2 overflow-x-auto pb-1 lg:max-h-[calc(100vh-19rem)] lg:flex-col lg:overflow-y-auto lg:overflow-x-hidden lg:pb-0">
        {activities.map((activity) => (
          <ActivityButton
            key={activity.activityId}
            activity={activity}
            selected={activity.activityId === selectedActivityId}
            onSelect={onSelect}
          />
        ))}
      </div>
    </section>
  );
}

function RuntimeDiagnostics({ data }: { data: ProcessActivitiesResponse }) {
  return (
    <details className="rounded-lg border border-border bg-card px-4 py-3 text-sm shadow-[var(--shadow-xs)]">
      <summary className="cursor-pointer select-none font-medium text-muted-foreground">
        <span className="ml-2 inline-flex items-center gap-2">
          <ServerCog className="h-4 w-4" aria-hidden="true" />
          Runtime diagnostics
        </span>
      </summary>
      <div className="mt-3 grid gap-2 text-xs text-muted-foreground sm:grid-cols-4">
        <span>App servers observed: {data.diagnostics.appServersObserved}</span>
        <span>Inspectable: {data.diagnostics.appServersInspectable}</span>
        <span>Uninspectable: {data.diagnostics.appServersUninspectable}</span>
        <span>Sessions resolved: {data.diagnostics.logicalSessionsResolved}</span>
      </div>
    </details>
  );
}

function ProcessesSkeleton() {
  return (
    <div className="space-y-4">
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        {Array.from({ length: 4 }).map((_, index) => <Skeleton key={index} className="h-24 rounded-lg" />)}
      </div>
      <Skeleton className="h-80 rounded-lg" />
    </div>
  );
}

function SummaryTiles({ data }: { data: ProcessActivitiesResponse }) {
  const inferenceActive = data.activities.filter((activity) => activity.activityStatus === "inference_active").length;
  return (
    <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
      <StatTile label="Activities" value={String(data.totalActivities)} tone="cyan" />
      <StatTile label="Inference active" value={String(inferenceActive)} tone="green" />
      <StatTile label="Logical sessions" value={String(data.logicalSessions)} tone="violet" />
      <StatTile label="Process jobs" value={String(data.execActivities)} tone="amber" />
    </div>
  );
}

export function ProcessesPage() {
  const queryClient = useQueryClient();
  const activitiesQuery = useProcessActivities();
  const data = activitiesQuery.data;
  const sortedActivities = useMemo(
    () => [...(data?.activities ?? [])].sort((left, right) => activitySortKey(left).localeCompare(activitySortKey(right))),
    [data?.activities],
  );
  const unreadEndedCount = sortedActivities.filter(isUnreadEndedActivity).length;
  const [selectedActivityId, setSelectedActivityId] = useState<string | null>(null);
  const selectedActivity = sortedActivities.find((activity) => activity.activityId === selectedActivityId)
    ?? sortedActivities[0]
    ?? null;
  const { isWatched, toggleWatch, watchedCount } = useProcessCompletionWatch(sortedActivities);
  const clearUnreadMutation = useMutation({
    mutationFn: markUnreadProcessActivitiesReadAndClear,
    onSuccess: async (response) => {
      if (response.clearedCount > 0) {
        toast.success(`Cleared ${response.clearedCount} unread ${response.clearedCount === 1 ? "activity" : "activities"}`);
      }
      if (selectedActivity && isUnreadEndedActivity(selectedActivity)) {
        setSelectedActivityId(null);
      }
      await queryClient.invalidateQueries({ queryKey: PROCESS_ACTIVITIES_QUERY_KEY });
    },
    onError: (error) => {
      toast.error(error instanceof Error ? error.message : "Failed to clear unread activities");
    },
  });
  const errorMessage = getErrorMessageOrNull(activitiesQuery.error) || getErrorMessageOrNull(clearUnreadMutation.error);

  useEffect(() => {
    if (selectedActivity?.lifecycleStatus !== "ended" || selectedActivity.readAt !== null) {
      return;
    }
    void markProcessActivityRead(selectedActivity.activityId).then(() => {
      void queryClient.invalidateQueries({ queryKey: PROCESS_ACTIVITIES_QUERY_KEY });
    }).catch(() => undefined);
  }, [queryClient, selectedActivity?.activityId, selectedActivity?.lifecycleStatus, selectedActivity?.readAt]);

  return (
    <div className="animate-fade-in-up space-y-6">
      <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Processes</h1>
          <div className="mt-1 flex flex-wrap items-center gap-x-4 gap-y-1 text-sm text-muted-foreground">
            <span>Poll {data?.pollIntervalSeconds ?? 10}s</span>
            <span>Updated {data ? formatDateTime(data.collectedAt) : "pending"}</span>
            {watchedCount > 0 ? <span>{watchedCount} watched</span> : null}
          </div>
        </div>
        <div className="flex items-center gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="h-8 gap-1.5 px-2.5 text-xs"
            disabled={unreadEndedCount === 0 || clearUnreadMutation.isPending}
            onClick={() => void clearUnreadMutation.mutateAsync()}
            title="Mark unread ended activities read and clear them"
          >
            <CheckCheck className="h-3.5 w-3.5" aria-hidden="true" />
            Read + clear
            {unreadEndedCount > 0 ? <Badge variant="secondary" className="ml-0.5 rounded-md px-1.5 py-0 text-[10px]">{unreadEndedCount}</Badge> : null}
          </Button>
          <button
            type="button"
            onClick={() => void queryClient.invalidateQueries({ queryKey: PROCESS_ACTIVITIES_QUERY_KEY })}
            disabled={activitiesQuery.isFetching}
            className="inline-flex h-8 w-8 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground disabled:pointer-events-none disabled:opacity-50"
            title="Refresh activities"
          >
            <RefreshCw className={cn("h-4 w-4", activitiesQuery.isFetching && "animate-spin")} />
          </button>
        </div>
      </div>

      {errorMessage ? <AlertMessage variant="error">{errorMessage}</AlertMessage> : null}

      {!data ? (
        <ProcessesSkeleton />
      ) : (
        <>
          <SummaryTiles data={data} />
          {sortedActivities.length === 0 ? (
            <section className="rounded-lg border border-dashed border-border bg-muted/20 px-6 py-12 text-center">
              <Terminal className="mx-auto h-8 w-8 text-muted-foreground" aria-hidden="true" />
              <h2 className="mt-3 text-sm font-semibold">No active Codex sessions or jobs</h2>
            </section>
          ) : (
            <div className="grid gap-4 lg:grid-cols-[20rem_minmax(0,1fr)]">
              <ActivitySelector
                selectedActivityId={selectedActivity?.activityId ?? null}
                activities={sortedActivities}
                onSelect={setSelectedActivityId}
              />
              {selectedActivity?.processTree ? (
                <ProcessTreePanel
                  key={selectedActivity.activityId}
                  activity={selectedActivity}
                  tree={selectedActivity.processTree}
                  watched={isWatched(selectedActivity.activityId)}
                  onToggleWatch={(activity) => void toggleWatch(activity)}
                />
              ) : selectedActivity ? (
                <SessionActivityPanel
                  key={selectedActivity.activityId}
                  activity={selectedActivity}
                  watched={isWatched(selectedActivity.activityId)}
                  onToggleWatch={(activity) => void toggleWatch(activity)}
                />
              ) : null}
            </div>
          )}
          <RuntimeDiagnostics data={data} />
        </>
      )}
    </div>
  );
}
