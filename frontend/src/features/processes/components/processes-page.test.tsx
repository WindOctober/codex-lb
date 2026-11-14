import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ProcessesPage } from "@/features/processes/components/processes-page";
import type { ProcessActivitiesResponse, ProcessActivity } from "@/features/processes/schemas";

const mocks = vi.hoisted(() => ({
  useProcessActivities: vi.fn(),
  toggleWatch: vi.fn(),
  isWatched: vi.fn(() => false),
  markProcessActivityRead: vi.fn().mockResolvedValue(undefined),
  clearActivities: vi.fn().mockResolvedValue({ clearedCount: 0 }),
}));

vi.mock("@/features/processes/hooks/use-process-trees", () => ({
  PROCESS_ACTIVITIES_QUERY_KEY: ["processes", "activities"],
  useProcessActivities: mocks.useProcessActivities,
}));

vi.mock("@/features/processes/hooks/use-process-completion-watch", () => ({
  canWatchProcessActivity: () => true,
  useProcessCompletionWatch: () => ({
    isWatched: mocks.isWatched,
    toggleWatch: mocks.toggleWatch,
    watchedCount: 0,
  }),
}));

vi.mock("@/features/processes/api", () => ({
  markProcessActivityRead: mocks.markProcessActivityRead,
  markUnreadProcessActivitiesReadAndClear: mocks.clearActivities,
}));

function createSession(overrides: Partial<ProcessActivity>): ProcessActivity {
  return {
    activityId: "session_default",
    activityKind: "codex_session",
    surface: "vscode",
    displayLabel: "Workspace · default",
    workspaceLabel: "Workspace",
    activityStatus: "recently_seen",
    statusObservedAt: "2026-07-19T10:00:00Z",
    lastSeenAt: "2026-07-19T10:00:00Z",
    lifecycleStatus: "running",
    startedAt: "2026-07-19T09:00:00Z",
    endedAt: null,
    readAt: null,
    kycRouting: "unknown",
    riskStatus: "unknown",
    newSessionRequired: false,
    policyUpdatedAt: null,
    threads: [],
    processTree: null,
    ...overrides,
  };
}

function createResponse(activities: ProcessActivity[]): ProcessActivitiesResponse {
  return {
    collectedAt: "2026-07-19T10:00:00Z",
    pollIntervalSeconds: 10,
    totalActivities: activities.length,
    totalProcesses: 0,
    logicalSessions: activities.length,
    execActivities: 0,
    activities,
    diagnostics: {
      appServersObserved: 1,
      appServersInspectable: 1,
      appServersUninspectable: 0,
      logicalSessionsResolved: activities.length,
    },
  };
}

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <ProcessesPage />
    </QueryClientProvider>,
  );
}

describe("ProcessesPage logical sessions", () => {
  beforeEach(() => {
    mocks.toggleWatch.mockReset();
    mocks.isWatched.mockReturnValue(false);
    mocks.markProcessActivityRead.mockClear();
    mocks.clearActivities.mockClear();
  });

  it("renders multiple VS Code sessions as equal primary rows without an app-server row", () => {
    const first = createSession({
      activityId: "session_alpha",
      displayLabel: "Alpha · 11111111",
      workspaceLabel: "Alpha",
      activityStatus: "inference_active",
      kycRouting: "required",
      riskStatus: "risky",
    });
    const second = createSession({
      activityId: "session_beta",
      displayLabel: "Beta · 22222222",
      workspaceLabel: "Beta",
      kycRouting: "non_kyc_preferred",
      riskStatus: "ordinary",
    });
    mocks.useProcessActivities.mockReturnValue({
      data: createResponse([first, second]),
      error: null,
      isFetching: false,
    });

    renderPage();

    expect(screen.getByTitle("Alpha · 11111111")).toBeInTheDocument();
    expect(screen.getByTitle("Beta · 22222222")).toBeInTheDocument();
    expect(screen.queryByText("Vscode Codex APP")).not.toBeInTheDocument();
    expect(screen.getAllByText("KYC required").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Risk sensitive").length).toBeGreaterThan(0);

    fireEvent.click(screen.getByTitle("Beta · 22222222"));

    expect(screen.getAllByText("Non-KYC preferred").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Risk ordinary").length).toBeGreaterThan(0);
  });

  it("does not promote recently seen activity to inference active", () => {
    const session = createSession({
      activityId: "session_recent",
      displayLabel: "Recent · 33333333",
      activityStatus: "recently_seen",
    });
    mocks.useProcessActivities.mockReturnValue({
      data: createResponse([session]),
      error: null,
      isFetching: false,
    });

    renderPage();

    expect(screen.getAllByText("Recently seen").length).toBeGreaterThan(0);
    const inferenceLabels = screen.getAllByText("Inference active");
    expect(inferenceLabels).toHaveLength(1);
    expect(inferenceLabels[0].parentElement).toHaveTextContent(/Inference active\s*0/);
  });

  it("renders reactive non-KYC separately from ordinary preference", () => {
    const session = createSession({
      activityId: "session_reactive",
      displayLabel: "Reactive · 44444444",
      activityStatus: "inference_active",
      kycRouting: "reactive_non_kyc",
      riskStatus: "ordinary",
    });
    mocks.useProcessActivities.mockReturnValue({
      data: createResponse([session]),
      error: null,
      isFetching: false,
    });

    renderPage();

    expect(screen.getAllByText("Non-KYC until warning").length).toBeGreaterThan(0);
    expect(screen.queryByText("Non-KYC preferred")).not.toBeInTheDocument();
  });

  it("uses a green card treatment only for directly active inference", () => {
    const active = createSession({
      activityId: "session_active",
      displayLabel: "Active · 44444444",
      activityStatus: "inference_active",
    });
    const recent = createSession({
      activityId: "session_recent",
      displayLabel: "Recent · 55555555",
      activityStatus: "recently_seen",
    });
    const ended = createSession({
      activityId: "session_ended",
      displayLabel: "Ended · 66666666",
      activityStatus: "inference_active",
      lifecycleStatus: "ended",
      endedAt: "2026-07-19T10:00:00Z",
      readAt: "2026-07-19T10:01:00Z",
    });
    mocks.useProcessActivities.mockReturnValue({
      data: createResponse([active, recent, ended]),
      error: null,
      isFetching: false,
    });

    renderPage();

    const activeButton = screen.getByTitle("Active · 44444444");
    const recentButton = screen.getByTitle("Recent · 55555555");
    const endedButton = screen.getByTitle("Ended · 66666666");
    expect(activeButton).toHaveClass("border-emerald-400/70", "bg-emerald-500/20");
    expect(recentButton.className).not.toContain("emerald");
    expect(endedButton.className).not.toContain("emerald");

    fireEvent.click(recentButton);

    expect(activeButton).toHaveClass("border-emerald-500/45", "bg-emerald-500/15");
    expect(recentButton.className).not.toContain("emerald");
  });
});
