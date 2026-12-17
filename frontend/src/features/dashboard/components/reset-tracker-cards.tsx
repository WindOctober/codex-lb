import {
  AlertTriangle,
  CalendarCheck2,
  Clock,
  ExternalLink,
  History,
  Orbit,
  Radar,
  Sparkles,
  Timer,
  Zap,
} from "lucide-react";
import { useEffect, useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import type {
  ResetTrackerItem,
  ResetTrackersResponse,
  ResetUpcomingEstimate,
} from "@/features/dashboard/schemas";
import { cn } from "@/lib/utils";

export type ResetTrackerCardsProps = {
  data: ResetTrackersResponse | undefined;
  isLoading?: boolean;
};

function useNowMs(intervalMs = 1_000): number {
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => {
      setNowMs(Date.now());
    }, intervalMs);
    return () => window.clearInterval(id);
  }, [intervalMs]);
  return nowMs;
}

function pad2(n: number): string {
  return String(Math.max(0, Math.floor(n))).padStart(2, "0");
}

function formatDurationClock(diffMs: number): string {
  const totalSec = Math.max(0, Math.floor(Math.abs(diffMs) / 1_000));
  const days = Math.floor(totalSec / 86_400);
  const hours = Math.floor((totalSec % 86_400) / 3_600);
  const minutes = Math.floor((totalSec % 3_600) / 60);
  const seconds = totalSec % 60;
  if (days > 0) {
    return `${days}d ${pad2(hours)}:${pad2(minutes)}:${pad2(seconds)}`;
  }
  return `${pad2(hours)}:${pad2(minutes)}:${pad2(seconds)}`;
}

function formatHumanDuration(diffMs: number, suffix: "前" | "后"): string {
  const totalMin = Math.max(0, Math.floor(Math.abs(diffMs) / 60_000));
  const days = Math.floor(totalMin / 1_440);
  const hours = Math.floor((totalMin % 1_440) / 60);
  const minutes = totalMin % 60;
  if (days > 0) {
    return hours > 0 ? `${days}天 ${hours}小时${suffix}` : `${days}天${suffix}`;
  }
  if (hours > 0) {
    return minutes > 0 ? `${hours}小时 ${minutes}分${suffix}` : `${hours}小时${suffix}`;
  }
  if (minutes > 0) {
    return `${minutes}分钟${suffix}`;
  }
  return suffix === "前" ? "刚刚" : "即将到来";
}

function formatLocalDateTime(iso: string | null | undefined): string {
  if (!iso) {
    return "时间待定";
  }
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) {
    return iso;
  }
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(new Date(ms));
}

function formatShortLocalTime(iso: string | null | undefined): string {
  if (!iso) {
    return "待定";
  }
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) {
    return iso;
  }
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(new Date(ms));
}

function formatUtcShort(iso: string | null | undefined): string {
  if (!iso) {
    return "";
  }
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) {
    return "";
  }
  const formatted = new Intl.DateTimeFormat("en-GB", {
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
    timeZone: "UTC",
  }).format(new Date(ms));
  return `${formatted} UTC`;
}

function headerStatusBadge(item: ResetTrackerItem, nowMs: number) {
  if (item.status === "error" && !item.lastReset) {
    return {
      label: "抓取失败",
      className: "border-destructive/40 bg-destructive/10 text-destructive",
      dotClass: "bg-destructive",
      pulse: false,
    };
  }
  if (item.upcoming?.kind === "scheduled") {
    return {
      label: "官方已排期",
      className: "border-emerald-500/35 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400",
      dotClass: "bg-emerald-500",
      pulse: true,
    };
  }
  if (item.upcoming?.kind === "watch") {
    const isStrong = item.upcoming.signalLevel === "strong";
    return {
      label: isStrong ? "强烈重置信号" : "重置预警信号",
      className: "border-amber-500/35 bg-amber-500/10 text-amber-600 dark:text-amber-400",
      dotClass: "bg-amber-500",
      pulse: true,
    };
  }
  const lastMs = item.lastReset ? Date.parse(item.lastReset.at) : Number.NaN;
  if (Number.isFinite(lastMs) && nowMs - lastMs >= 0 && nowMs - lastMs < 86_400_000) {
    return {
      label: "24h 内已重置",
      className: "border-emerald-500/35 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400",
      dotClass: "bg-emerald-500",
      pulse: true,
    };
  }
  return {
    label: item.status === "stale" ? "缓存快照" : "实时监控中",
    className: "border-border bg-muted/50 text-muted-foreground",
    dotClass: "bg-sky-500",
    pulse: false,
  };
}

function UpcomingPanel({
  upcoming,
  lastResetAt,
  avgIntervalDays,
  nowMs,
}: {
  upcoming: ResetUpcomingEstimate | null | undefined;
  lastResetAt: string | null | undefined;
  avgIntervalDays: number | null | undefined;
  nowMs: number;
}) {
  if (!upcoming) {
    return (
      <div className="flex flex-col justify-between rounded-lg border border-dashed bg-muted/15 p-3.5">
        <div className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
          <Sparkles className="h-3.5 w-3.5" />
          <span>预计下一轮重置</span>
        </div>
        <p className="mt-3 text-sm font-medium text-muted-foreground">暂无预计重置时间</p>
      </div>
    );
  }

  const targetMs = upcoming.targetAt ? Date.parse(upcoming.targetAt) : Number.NaN;
  const hasTarget = Number.isFinite(targetMs);
  const diffMs = hasTarget ? targetMs - nowMs : Number.NaN;

  if (upcoming.kind === "scheduled") {
    const isDue = hasTarget && diffMs <= 0;
    return (
      <div
        className="flex flex-col justify-between rounded-lg border border-emerald-500/35 bg-emerald-500/[0.06] p-3.5 dark:bg-emerald-500/[0.08]"
        data-testid="upcoming-scheduled-panel"
      >
        <div>
          <div className="flex flex-wrap items-center justify-between gap-1.5">
            <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-emerald-700 dark:text-emerald-300">
              <CalendarCheck2 className="h-3.5 w-3.5 shrink-0" />
              {upcoming.label}
            </span>
            <Badge
              variant="outline"
              className="h-5 border-emerald-500/30 bg-emerald-500/10 px-1.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
            >
              {upcoming.resetType === "banked" ? "备用额度" : "全量重置"}
            </Badge>
          </div>

          <div className="mt-2.5">
            {hasTarget ? (
              isDue ? (
                <p className="text-lg font-semibold tracking-tight text-emerald-700 dark:text-emerald-300">
                  已到排期点 · 待确认
                </p>
              ) : (
                <div className="flex items-baseline justify-between gap-2">
                  <p className="text-lg font-semibold tracking-tight text-foreground">
                    {formatHumanDuration(diffMs, "后")}
                  </p>
                  <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 font-mono text-[11px] font-semibold tabular-nums text-emerald-700 dark:text-emerald-300">
                    -{formatDurationClock(diffMs)}
                  </span>
                </div>
              )
            ) : (
              <p className="text-base font-semibold text-foreground">官方已预告 · 时间待定</p>
            )}
          </div>
        </div>

        <div className="mt-2.5 space-y-1 border-t border-emerald-500/20 pt-2 text-[11px] text-muted-foreground">
          {hasTarget ? (
            <p className="tabular-nums">
              最晚 <span className="font-medium text-foreground">{formatLocalDateTime(upcoming.targetAt)}</span>
              <span className="ml-1 opacity-75">({formatUtcShort(upcoming.targetAt)})</span>
            </p>
          ) : upcoming.windowNote ? (
            <p>{upcoming.windowNote}</p>
          ) : null}
          {upcoming.sourceUrl ? (
            <a
              href={upcoming.sourceUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 font-medium text-emerald-700 hover:underline dark:text-emerald-300"
            >
              查看排期公告
              <ExternalLink className="h-3 w-3" />
            </a>
          ) : null}
        </div>
      </div>
    );
  }

  if (upcoming.kind === "watch") {
    const isExpired = hasTarget && diffMs <= 0;
    return (
      <div
        className="flex flex-col justify-between rounded-lg border border-amber-500/35 bg-amber-500/[0.06] p-3.5 dark:bg-amber-500/[0.08]"
        data-testid="upcoming-watch-panel"
      >
        <div>
          <div className="flex flex-wrap items-center justify-between gap-1.5">
            <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-amber-700 dark:text-amber-300">
              <Radar className="h-3.5 w-3.5 shrink-0" />
              {upcoming.label}
            </span>
            <Badge
              variant="outline"
              className="h-5 border-amber-500/30 bg-amber-500/10 px-1.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
            >
              社区/推文线索
            </Badge>
          </div>

          <div className="mt-2.5">
            {hasTarget && !isExpired ? (
              <div className="flex items-baseline justify-between gap-2">
                <p className="text-lg font-semibold tracking-tight text-foreground">
                  预计 {formatHumanDuration(diffMs, "后")}内
                </p>
                <span className="rounded bg-amber-500/15 px-1.5 py-0.5 font-mono text-[11px] font-semibold tabular-nums text-amber-700 dark:text-amber-300">
                  -{formatDurationClock(diffMs)}
                </span>
              </div>
            ) : (
              <p className="text-base font-semibold text-foreground">近期可能触发重置</p>
            )}
          </div>
        </div>

        <div className="mt-2.5 space-y-1 border-t border-amber-500/20 pt-2 text-[11px] text-muted-foreground">
          {hasTarget ? (
            <p className="tabular-nums">
              窗口截止 <span className="font-medium text-foreground">{formatShortLocalTime(upcoming.targetAt)}</span>
              <span className="ml-1 opacity-75">({formatUtcShort(upcoming.targetAt)})</span>
            </p>
          ) : upcoming.windowNote ? (
            <p>{upcoming.windowNote}</p>
          ) : null}
          {upcoming.sourceUrl ? (
            <a
              href={upcoming.sourceUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 font-medium text-amber-700 hover:underline dark:text-amber-300"
            >
              查看线索来源
              <ExternalLink className="h-3 w-3" />
            </a>
          ) : null}
        </div>
      </div>
    );
  }

  // Historical cadence reference (non-authoritative)
  const lastMs = lastResetAt ? Date.parse(lastResetAt) : Number.NaN;
  const elapsedDays = Number.isFinite(lastMs) ? Math.max(0, (nowMs - lastMs) / 86_400_000) : null;
  const cycleProgress =
    elapsedDays !== null && avgIntervalDays && avgIntervalDays > 0
      ? Math.min(100, Math.round((elapsedDays / avgIntervalDays) * 100))
      : null;
  const isPastAvg = hasTarget && diffMs <= 0;

  return (
    <div
      className="flex flex-col justify-between rounded-lg border bg-muted/20 p-3.5"
      data-testid="upcoming-cadence-panel"
    >
      <div>
        <div className="flex flex-wrap items-center justify-between gap-1.5">
          <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
            <Sparkles className="h-3.5 w-3.5 shrink-0 text-sky-500" />
            预计重置参考
          </span>
          <Badge variant="outline" className="h-5 px-1.5 text-[10px] font-normal text-muted-foreground">
            均值推算 · 非承诺
          </Badge>
        </div>

        <div className="mt-2.5">
          {hasTarget ? (
            isPastAvg ? (
              <p className="text-base font-semibold tracking-tight text-amber-600 dark:text-amber-400">
                已超历史均值 {formatHumanDuration(Math.abs(diffMs), "前").replace(/前$/, "")}
              </p>
            ) : (
              <p className="text-lg font-semibold tracking-tight tabular-nums text-foreground">
                约 {formatShortLocalTime(upcoming.targetAt)}
              </p>
            )
          ) : (
            <p className="text-base font-semibold text-muted-foreground">官方无固定排期</p>
          )}
          {upcoming.windowNote ? (
            <p className="mt-0.5 text-[11px] text-muted-foreground">{upcoming.windowNote}</p>
          ) : null}
        </div>
      </div>

      <div className="mt-2.5 space-y-1.5 border-t pt-2">
        {cycleProgress !== null && avgIntervalDays ? (
          <div className="space-y-1">
            <div className="flex items-center justify-between text-[10px] tabular-nums text-muted-foreground">
              <span>距上次已过 {elapsedDays?.toFixed(1)} 天</span>
              <span>均值 {avgIntervalDays.toFixed(1)} 天 ({cycleProgress}%)</span>
            </div>
            <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted">
              <div
                className={cn(
                  "h-full rounded-full transition-all",
                  cycleProgress >= 100 ? "bg-amber-500" : "bg-sky-500/80",
                )}
                style={{ width: `${cycleProgress}%` }}
              />
            </div>
          </div>
        ) : (
          <p className="text-[11px] text-muted-foreground">不定期由官方在 X 发布公告触发</p>
        )}
      </div>
    </div>
  );
}

function TrackerCard({ item, nowMs }: { item: ResetTrackerItem; nowMs: number }) {
  const isCodex = item.provider === "codex";
  const status = headerStatusBadge(item, nowMs);
  const lastMs = item.lastReset ? Date.parse(item.lastReset.at) : Number.NaN;
  const elapsedMs = Number.isFinite(lastMs) ? Math.max(0, nowMs - lastMs) : null;

  const secondaryMs = item.secondaryClock ? Date.parse(item.secondaryClock.nextResetAt) : Number.NaN;
  const secondaryDiffMs = Number.isFinite(secondaryMs) ? Math.max(0, secondaryMs - nowMs) : null;

  const activeQuote =
    item.upcoming?.kind === "scheduled" || item.upcoming?.kind === "watch"
      ? item.upcoming.summary || item.lastReset?.summary
      : item.lastReset?.summary || item.upcoming?.summary;
  const activeQuoteUrl =
    item.upcoming?.kind === "scheduled" || item.upcoming?.kind === "watch"
      ? item.upcoming.sourceUrl || item.lastReset?.sourceUrl
      : item.lastReset?.sourceUrl;
  const activeAuthor = isCodex ? "@thsottiaux" : item.lastReset?.author || "@_mohansolo";

  return (
    <article
      className="relative flex flex-col justify-between overflow-hidden rounded-xl border bg-card p-5 shadow-2xs"
      data-testid={`reset-tracker-card-${item.provider}`}
    >
      <div
        aria-hidden="true"
        className={cn(
          "pointer-events-none absolute inset-x-0 top-0 h-0.5 bg-gradient-to-r",
          isCodex
            ? "from-amber-500/70 via-orange-500/35 to-transparent"
            : "from-sky-500/70 via-emerald-500/40 to-transparent",
        )}
      />

      <div>
        {/* Card Header */}
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="flex items-center gap-2.5">
            <div
              className={cn(
                "flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border",
                isCodex
                  ? "border-amber-500/25 bg-amber-500/10 text-amber-600 dark:text-amber-400"
                  : "border-sky-500/25 bg-sky-500/10 text-sky-600 dark:text-sky-400",
              )}
            >
              {isCodex ? <Zap className="h-4 w-4" /> : <Orbit className="h-4 w-4" />}
            </div>
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <h3 className="text-sm font-semibold tracking-tight">
                  {isCodex ? "OpenAI Codex 额度重置" : "Gemini / Antigravity 额度重置"}
                </h3>
                <span
                  className={cn(
                    "inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[11px] font-medium",
                    status.className,
                  )}
                >
                  <span
                    className={cn(
                      "h-1.5 w-1.5 rounded-full",
                      status.dotClass,
                      status.pulse ? "animate-pulse" : "",
                    )}
                  />
                  {status.label}
                </span>
              </div>
              <p className="mt-0.5 text-xs text-muted-foreground">
                {isCodex
                  ? "追踪 @thsottiaux 全球常规重置与预存重置公告"
                  : "追踪 Google Antigravity 全量重置与 AI Studio 每日配额"}
              </p>
            </div>
          </div>

          <a
            href={item.siteUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1 rounded-md border bg-muted/30 px-2 py-1 text-[11px] font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground"
          >
            {isCodex ? "codex-resets.com" : "resetgemini.com"}
            <ExternalLink className="h-3 w-3" />
          </a>
        </div>

        {item.error && !item.lastReset ? (
          <div className="mt-4 flex items-center gap-2 rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-xs text-destructive">
            <AlertTriangle className="h-4 w-4 shrink-0" />
            <span>暂时无法连接数据源：{item.error}</span>
          </div>
        ) : (
          <>
            {/* Two-column core metrics: Last Reset & Estimated/Scheduled Next Reset */}
            <div className="mt-4 grid gap-3 sm:grid-cols-2">
              {/* Left sub-card: Last Reset */}
              <div
                className="flex flex-col justify-between rounded-lg border bg-muted/20 p-3.5"
                data-testid={`last-reset-panel-${item.provider}`}
              >
                <div>
                  <div className="flex flex-wrap items-center justify-between gap-1.5">
                    <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                      <Clock className="h-3.5 w-3.5 shrink-0" />
                      上一轮重置
                    </span>
                    {item.lastReset ? (
                      <Badge
                        variant="outline"
                        className={cn(
                          "h-5 px-1.5 text-[10px] font-medium",
                          item.lastReset.resetType === "banked"
                            ? "border-violet-500/30 bg-violet-500/10 text-violet-700 dark:text-violet-300"
                            : "border-sky-500/30 bg-sky-500/10 text-sky-700 dark:text-sky-300",
                        )}
                      >
                        {item.lastReset.label}
                      </Badge>
                    ) : null}
                  </div>

                  {item.lastReset && elapsedMs !== null ? (
                    <div className="mt-2.5">
                      <div className="flex items-baseline justify-between gap-2">
                        <p className="text-lg font-semibold tracking-tight text-foreground">
                          {formatHumanDuration(elapsedMs, "前")}
                        </p>
                        <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
                          +{formatDurationClock(elapsedMs)}
                        </span>
                      </div>
                    </div>
                  ) : (
                    <p className="mt-2.5 text-sm text-muted-foreground">暂无记录</p>
                  )}
                </div>

                {item.lastReset ? (
                  <div className="mt-2.5 space-y-1 border-t pt-2 text-[11px] text-muted-foreground">
                    <p className="tabular-nums">
                      <span className="font-medium text-foreground">
                        {formatLocalDateTime(item.lastReset.at)}
                      </span>
                      <span className="ml-1 opacity-75">({formatUtcShort(item.lastReset.at)})</span>
                    </p>
                    {item.lastReset.lastRegularAt ? (
                      <p className="tabular-nums text-[10px]">
                        上次常规全量重置：{formatLocalDateTime(item.lastReset.lastRegularAt)}
                      </p>
                    ) : null}
                  </div>
                ) : null}
              </div>

              {/* Right sub-card: Upcoming / Estimated Reset */}
              <UpcomingPanel
                upcoming={item.upcoming}
                lastResetAt={item.lastReset?.at}
                avgIntervalDays={item.stats.avgIntervalDays}
                nowMs={nowMs}
              />
            </div>

            {/* Optional Deterministic Secondary Clock (e.g., Gemini API / AI Studio 00:00 PT daily reset) */}
            {item.secondaryClock && secondaryDiffMs !== null ? (
              <div
                className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-sky-500/20 bg-sky-500/[0.04] px-3 py-2 text-xs"
                data-testid={`secondary-clock-${item.provider}`}
              >
                <div className="flex items-center gap-2">
                  <Timer className="h-3.5 w-3.5 shrink-0 text-sky-500" />
                  <span className="font-medium text-foreground">{item.secondaryClock.label}</span>
                  <span className="hidden text-[11px] text-muted-foreground sm:inline">
                    · {item.secondaryClock.scheduleRule}
                  </span>
                </div>
                <div className="flex items-center gap-2 tabular-nums">
                  <span className="text-[11px] text-muted-foreground">
                    下次 {formatShortLocalTime(item.secondaryClock.nextResetAt)}
                  </span>
                  <span className="rounded bg-sky-500/15 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-sky-700 dark:text-sky-300">
                    -{formatDurationClock(secondaryDiffMs)}
                  </span>
                </div>
              </div>
            ) : null}

            {/* Latest Official Announcement Quote */}
            {activeQuote ? (
              <div className="mt-3 flex items-start justify-between gap-3 rounded-lg border bg-muted/15 px-3 py-2 text-xs">
                <p className="line-clamp-2 leading-relaxed text-muted-foreground">
                  <span className="mr-1.5 font-semibold text-foreground">{activeAuthor}</span>
                  {activeQuote}
                </p>
                {activeQuoteUrl ? (
                  <a
                    href={activeQuoteUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex shrink-0 items-center gap-0.5 text-[11px] font-medium text-primary hover:underline"
                  >
                    原帖
                    <ExternalLink className="h-3 w-3" />
                  </a>
                ) : null}
              </div>
            ) : null}
          </>
        )}
      </div>

      {/* Footer Historical Cadence Stats */}
      <div className="mt-3.5 flex flex-wrap items-center justify-between gap-x-4 gap-y-1 border-t pt-2.5 text-[11px] tabular-nums text-muted-foreground">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <span className="inline-flex items-center gap-1">
            <History className="h-3 w-3" />
            累计记录{" "}
            <strong className="font-medium text-foreground">{item.stats.totalResets ?? "—"}</strong> 次
          </span>
          {item.stats.avgIntervalDays !== null && item.stats.avgIntervalDays !== undefined ? (
            <span>
              平均间隔{" "}
              <strong className="font-medium text-foreground">
                {item.stats.avgIntervalDays.toFixed(1)} 天
              </strong>
            </span>
          ) : null}
          {item.stats.longestWaitDays !== null && item.stats.longestWaitDays !== undefined ? (
            <span>
              最长等待{" "}
              <strong className="font-medium text-foreground">
                {item.stats.longestWaitDays.toFixed(1)} 天
              </strong>
            </span>
          ) : null}
          {item.stats.pacePerMonth !== null && item.stats.pacePerMonth !== undefined ? (
            <span>
              频率{" "}
              <strong className="font-medium text-foreground">
                {item.stats.pacePerMonth.toFixed(1)} 次/月
              </strong>
            </span>
          ) : null}
        </div>
        <span>同步于 {formatShortLocalTime(item.fetchedAt)}</span>
      </div>
    </article>
  );
}

export function ResetTrackerCardsSkeleton() {
  return (
    <div className="grid gap-4 lg:grid-cols-2" data-testid="reset-tracker-cards-skeleton">
      {Array.from({ length: 2 }).map((_, i) => (
        <div key={i} className="rounded-xl border bg-card p-5">
          <div className="flex items-start justify-between gap-3">
            <div className="flex items-center gap-2.5">
              <Skeleton className="h-9 w-9 rounded-lg" />
              <div className="space-y-1.5">
                <Skeleton className="h-4 w-44" />
                <Skeleton className="h-3 w-56" />
              </div>
            </div>
            <Skeleton className="h-6 w-28 rounded-md" />
          </div>
          <div className="mt-4 grid gap-3 sm:grid-cols-2">
            <Skeleton className="h-28 rounded-lg" />
            <Skeleton className="h-28 rounded-lg" />
          </div>
          <Skeleton className="mt-3 h-9 w-full rounded-lg" />
          <div className="mt-3.5 flex items-center justify-between border-t pt-2.5">
            <Skeleton className="h-3 w-48" />
            <Skeleton className="h-3 w-24" />
          </div>
        </div>
      ))}
    </div>
  );
}

export function ResetTrackerCards({ data, isLoading = false }: ResetTrackerCardsProps) {
  const nowMs = useNowMs(1_000);

  if (isLoading && !data) {
    return <ResetTrackerCardsSkeleton />;
  }

  if (!data) {
    return null;
  }

  return (
    <div className="grid gap-4 lg:grid-cols-2" data-testid="reset-tracker-cards">
      <TrackerCard item={data.codex} nowMs={nowMs} />
      <TrackerCard item={data.gemini} nowMs={nowMs} />
    </div>
  );
}
