import { z } from "zod";

export type ProcessTreeNode = {
  pid: number;
  ppid: number;
  pgid: number;
  sid: number;
  state: string;
  statusLabel: string;
  startedAt: string | null;
  elapsedSeconds: number | null;
  commandName: string;
  commandKind: string;
  displayCommand: string;
  role: string;
  taskLabel: string | null;
  lifecycleStatus: "running" | "ended";
  endedAt: string | null;
  readAt: string | null;
  cwd: string | null;
  repoPath: string | null;
  children: ProcessTreeNode[];
};

export const ProcessTreeNodeSchema: z.ZodType<ProcessTreeNode> = z.lazy(() =>
  z.object({
    pid: z.number(),
    ppid: z.number(),
    pgid: z.number(),
    sid: z.number(),
    state: z.string(),
    statusLabel: z.string(),
    startedAt: z.string().nullable(),
    elapsedSeconds: z.number().nullable(),
    commandName: z.string(),
    commandKind: z.string(),
    displayCommand: z.string(),
    role: z.string(),
    taskLabel: z.string().nullable(),
    lifecycleStatus: z.enum(["running", "ended"]).default("running"),
    endedAt: z.string().nullable().default(null),
    readAt: z.string().nullable().default(null),
    cwd: z.string().nullable(),
    repoPath: z.string().nullable(),
    children: z.array(ProcessTreeNodeSchema),
  }),
);

export const ProcessTreesResponseSchema = z.object({
  collectedAt: z.string(),
  pollIntervalSeconds: z.number(),
  totalTrees: z.number(),
  totalProcesses: z.number(),
  trees: z.array(ProcessTreeNodeSchema),
});

export type ProcessTreesResponse = z.infer<typeof ProcessTreesResponseSchema>;

export const ProcessActivityStatusSchema = z.enum([
  "inference_active",
  "recently_seen",
  "unknown",
]);

export type ProcessActivityStatus = z.infer<typeof ProcessActivityStatusSchema>;

export const LogicalSessionThreadActivitySchema = z.object({
  activityId: z.string().min(1),
  parentActivityId: z.string().nullable(),
  displayLabel: z.string(),
  activityStatus: ProcessActivityStatusSchema,
  statusObservedAt: z.string().nullable(),
  lastSeenAt: z.string(),
});

export type LogicalSessionThreadActivity = z.infer<typeof LogicalSessionThreadActivitySchema>;

export const ProcessActivitySchema = z.object({
  activityId: z.string().min(1),
  activityKind: z.enum(["codex_session", "process_tree"]),
  surface: z.enum(["vscode", "exec"]),
  displayLabel: z.string(),
  workspaceLabel: z.string().nullable(),
  activityStatus: ProcessActivityStatusSchema,
  statusObservedAt: z.string().nullable(),
  lastSeenAt: z.string(),
  lifecycleStatus: z.enum(["running", "ended"]),
  startedAt: z.string().nullable(),
  endedAt: z.string().nullable(),
  readAt: z.string().nullable(),
  kycRouting: z.enum(["required", "non_kyc_preferred", "reactive_non_kyc", "unknown"]),
  riskStatus: z.enum(["ordinary", "risky", "indeterminate", "pending", "failed", "unknown"]),
  newSessionRequired: z.boolean(),
  policyUpdatedAt: z.string().nullable(),
  threads: z.array(LogicalSessionThreadActivitySchema),
  processTree: ProcessTreeNodeSchema.nullable(),
});

export type ProcessActivity = z.infer<typeof ProcessActivitySchema>;

export const ProcessActivitiesResponseSchema = z.object({
  collectedAt: z.string(),
  pollIntervalSeconds: z.number(),
  totalActivities: z.number(),
  totalProcesses: z.number(),
  logicalSessions: z.number(),
  execActivities: z.number(),
  activities: z.array(ProcessActivitySchema),
  diagnostics: z.object({
    appServersObserved: z.number().int().nonnegative(),
    appServersInspectable: z.number().int().nonnegative(),
    appServersUninspectable: z.number().int().nonnegative(),
    logicalSessionsResolved: z.number().int().nonnegative(),
  }),
});

export type ProcessActivitiesResponse = z.infer<typeof ProcessActivitiesResponseSchema>;

export const ProcessTreesClearUnreadResponseSchema = z.object({
  clearedCount: z.number().int().nonnegative(),
});

export type ProcessTreesClearUnreadResponse = z.infer<typeof ProcessTreesClearUnreadResponseSchema>;
