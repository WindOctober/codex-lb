import { useMemo, useState } from "react";
import { Clock, Cpu, RefreshCw, Sparkles, Zap } from "lucide-react";

import type { DashboardDiscoveredModel, DashboardModelCatalogResponse } from "@/features/dashboard/schemas";

export type ModelCatalogCardProps = {
  data?: DashboardModelCatalogResponse;
  isLoading: boolean;
  isRefreshing: boolean;
  onRefresh: () => void;
};

function formatDateTime(iso: string | null | undefined): string {
  if (!iso) {
    return "Never";
  }
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) {
    return iso;
  }
  const y = parsed.getFullYear();
  const m = String(parsed.getMonth() + 1).padStart(2, "0");
  const d = String(parsed.getDate()).padStart(2, "0");
  const hh = String(parsed.getHours()).padStart(2, "0");
  const mm = String(parsed.getMinutes()).padStart(2, "0");
  const ss = String(parsed.getSeconds()).padStart(2, "0");
  return `${y}-${m}-${d} ${hh}:${mm}:${ss}`;
}

function formatInterval(seconds: number): string {
  if (seconds < 60) {
    return `${seconds}s`;
  }
  const mins = Math.round(seconds / 60);
  return `${mins}m`;
}

function ModelTierBadges({ tiers }: { tiers: string[] }) {
  if (tiers.length === 0) {
    return null;
  }
  return (
    <span className="inline-flex items-center gap-1">
      {tiers.includes("ultrafast") ? (
        <span className="inline-flex items-center gap-0.5 rounded bg-violet-500/15 px-1.5 py-0.5 text-[10px] font-medium text-violet-600 dark:text-violet-300">
          <Zap className="h-2.5 w-2.5" />
          ultrafast
        </span>
      ) : null}
      {tiers.includes("fast") ? (
        <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300">
          fast
        </span>
      ) : null}
    </span>
  );
}

function ModelTile({ model }: { model: DashboardDiscoveredModel }) {
  const accountCount = model.accountIds.length;
  return (
    <div
      className={`flex flex-col justify-between gap-1.5 rounded-lg border px-3 py-2 text-xs transition-colors ${
        model.isNew
          ? "border-emerald-500/40 bg-emerald-500/5"
          : "border-border/70 bg-muted/20"
      }`}
      title={
        model.firstSeenAt
          ? `First seen: ${formatDateTime(model.firstSeenAt)} | Last seen: ${formatDateTime(model.lastSeenAt)}`
          : model.slug
      }
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex items-center gap-1.5">
            {model.isNew ? (
              <span className="inline-flex items-center gap-0.5 rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-emerald-700 dark:text-emerald-300">
                <Sparkles className="h-2.5 w-2.5" />
                NEW
              </span>
            ) : null}
            <span className="truncate font-mono text-[12px] font-medium text-foreground">
              {model.slug}
            </span>
          </div>
          {model.displayName && model.displayName.toLowerCase() !== model.slug.toLowerCase() ? (
            <p className="mt-0.5 truncate text-[11px] text-muted-foreground">{model.displayName}</p>
          ) : null}
        </div>
        <ModelTierBadges tiers={model.serviceTiers} />
      </div>
      <div className="flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
        <span>
          {accountCount > 0 ? `${accountCount} acct${accountCount === 1 ? "" : "s"}` : "catalog"}
          {model.minimalClientVersion ? ` · >=${model.minimalClientVersion}` : ""}
        </span>
        {model.isNew && model.firstSeenAt ? (
          <span className="font-mono text-[10px] text-emerald-700 dark:text-emerald-300">
            {formatDateTime(model.firstSeenAt)}
          </span>
        ) : null}
      </div>
    </div>
  );
}

export function ModelCatalogCard({
  data,
  isLoading,
  isRefreshing,
  onRefresh,
}: ModelCatalogCardProps) {
  const [showHidden, setShowHidden] = useState(false);

  const { newModels, listedModels, hiddenModels } = useMemo(() => {
    const all = data?.models ?? [];
    return {
      newModels: all.filter((m) => m.isNew),
      listedModels: all.filter((m) => m.visibility === "list"),
      hiddenModels: all.filter((m) => m.visibility !== "list"),
    };
  }, [data?.models]);

  return (
    <section className="space-y-4">
      <div className="flex items-center gap-3">
        <h2 className="text-[13px] font-medium uppercase tracking-wider text-muted-foreground">
          Upstream Models
        </h2>
        <div className="h-px flex-1 bg-border" />
      </div>

      <div className="rounded-xl border bg-card p-5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <span className="inline-flex items-center gap-1.5 text-sm font-medium">
              <Cpu className="h-4 w-4 text-muted-foreground" />
              Dynamic Model Catalog
            </span>
            {data?.autoRefreshEnabled ? (
              <span className="rounded-full bg-emerald-500/10 px-2 py-0.5 text-[11px] font-medium text-emerald-700 dark:text-emerald-300">
                Auto {formatInterval(data.refreshIntervalSeconds)}
              </span>
            ) : (
              <span className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground">
                Auto off
              </span>
            )}
            {data?.clientVersion ? (
              <span className="rounded-full bg-muted px-2 py-0.5 font-mono text-[11px] text-muted-foreground">
                client v{data.clientVersion}
              </span>
            ) : null}
            {newModels.length > 0 ? (
              <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/15 px-2 py-0.5 text-[11px] font-semibold text-emerald-700 dark:text-emerald-300">
                <Sparkles className="h-3 w-3" />
                {newModels.length} newly launched
              </span>
            ) : null}
          </div>

          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <span className="inline-flex items-center gap-1 font-mono text-[11px]">
              <Clock className="h-3.5 w-3.5" />
              Refreshed: {formatDateTime(data?.refreshedAt)}
            </span>
            <button
              type="button"
              onClick={onRefresh}
              disabled={isRefreshing}
              className="inline-flex h-7 items-center gap-1 rounded-md border px-2 text-[11px] font-medium text-foreground transition-colors hover:bg-accent disabled:pointer-events-none disabled:opacity-50"
              title="Refresh upstream models now"
            >
              <RefreshCw className={`h-3 w-3${isRefreshing ? " animate-spin" : ""}`} />
              Refresh
            </button>
          </div>
        </div>

        {isLoading && !data ? (
          <p className="mt-4 text-xs text-muted-foreground">Loading upstream models…</p>
        ) : listedModels.length === 0 && hiddenModels.length === 0 ? (
          <p className="mt-4 text-xs text-muted-foreground">
            No upstream models discovered yet. Click Refresh once an active OAuth account is connected.
          </p>
        ) : (
          <div className="mt-4 space-y-3">
            {newModels.length > 0 ? (
              <div className="rounded-lg border border-emerald-500/30 bg-emerald-500/5 px-3 py-2 text-xs">
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                  <span className="font-medium text-emerald-700 dark:text-emerald-300">
                    Latest newly launched:
                  </span>
                  {newModels.map((model) => (
                    <span key={model.slug} className="inline-flex items-center gap-1.5">
                      <span className="font-mono font-semibold text-foreground">{model.slug}</span>
                      <span className="font-mono text-[11px] text-muted-foreground">
                        ({formatDateTime(model.firstSeenAt)})
                      </span>
                    </span>
                  ))}
                </div>
              </div>
            ) : null}

            <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
              {listedModels.map((model) => (
                <ModelTile key={model.slug} model={model} />
              ))}
            </div>

            {hiddenModels.length > 0 ? (
              <div className="pt-1">
                <button
                  type="button"
                  onClick={() => setShowHidden((prev) => !prev)}
                  className="text-[11px] font-medium text-muted-foreground underline-offset-4 hover:text-foreground hover:underline"
                >
                  {showHidden
                    ? `Hide ${hiddenModels.length} hidden/internal models`
                    : `Show ${hiddenModels.length} hidden/internal models`}
                </button>
                {showHidden ? (
                  <div className="mt-2 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
                    {hiddenModels.map((model) => (
                      <ModelTile key={model.slug} model={model} />
                    ))}
                  </div>
                ) : null}
              </div>
            ) : null}
          </div>
        )}
      </div>
    </section>
  );
}
