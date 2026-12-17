import { cn } from "@/lib/utils";
import type {
  AccountQuality,
  AccountSummary,
} from "@/features/accounts/schemas";
import { formatDateTimeInline } from "@/utils/formatters";

const qualityStyles = {
  unknown: [
    "待检测",
    "border-slate-400/40 bg-slate-400/10 text-slate-600 dark:text-slate-300",
  ],
  smart: [
    "正常",
    "border-emerald-500/40 bg-emerald-500/15 text-emerald-800 dark:text-emerald-300",
  ],
  degraded: [
    "降智",
    "border-rose-500/40 bg-rose-500/15 text-rose-800 dark:text-rose-300",
  ],
} as const;

function candyFailed(observation?: AccountQuality["last"]) {
  return Boolean(observation?.error && observation.candyAnswer == null);
}

function candyVerdict(observation?: AccountQuality["last"]) {
  const answer = observation?.candyAnswer;
  return answer === 21
    ? "smart"
    : answer === 29 || answer === "invalid"
      ? "degraded"
      : "unknown";
}

function groupHistory(history: AccountQuality["history"]) {
  const groups: AccountQuality["history"][] = [];
  const ordered = [...history].sort(
    (left, right) => Date.parse(left.checkedAt) - Date.parse(right.checkedAt),
  );
  for (const entry of ordered) {
    const group = groups.at(-1);
    if (
      entry.candyAnswer != null &&
      group &&
      candyVerdict(group[0]) === candyVerdict(entry)
    ) {
      group.push(entry);
    } else {
      groups.push([entry]);
    }
  }
  return groups.reverse();
}

export function AccountQualityBadge({
  quality,
}: {
  quality?: AccountQuality | null;
}) {
  // Derive the verdict from Candy, including observations saved before the
  // switch-only fingerprint policy. Fingerprint failures are not Candy failures.
  const [label, style] = qualityStyles[candyVerdict(quality?.last)];
  const status =
    quality && !quality.eligible
      ? "不参与监测"
      : quality && !quality.enabled
        ? "监测未启用"
        : candyFailed(quality?.last)
          ? "检测异常"
          : label;
  const inactive =
    quality &&
    (!quality.enabled || !quality.eligible || candyFailed(quality.last));
  return (
    <span
      className={cn(
        "inline-flex shrink-0 items-center gap-1.5 rounded-full border px-2 py-0.5 text-[11px] font-semibold",
        inactive ? qualityStyles.unknown[1] : style,
      )}
    >
      <span aria-hidden="true" className="size-1.5 rounded-full bg-current" />
      {status}
    </span>
  );
}

export function AccountQualityPanel({ account }: { account: AccountSummary }) {
  const quality = account.quality;
  const last = quality?.last;
  const historyGroups = groupHistory(quality?.history ?? []);
  const recovering =
    account.status === "paused" &&
    quality?.recoveryStartedAt != null &&
    quality.enabled &&
    quality.eligible;
  const hasFingerprint =
    last?.fingerprint != null ||
    (last?.candyAnswer != null && Boolean(last.error));
  const cadence = recovering
    ? "每 10 分钟复检"
    : account.status === "paused"
      ? "每 30 分钟检测"
      : "每小时检测";
  return (
    <section
      aria-label="账号质量监测"
      className="overflow-hidden rounded-xl border bg-gradient-to-br from-emerald-500/5 via-background to-sky-500/5"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b px-4 py-3">
        <AccountQualityBadge quality={quality} />
        <span className="text-xs text-muted-foreground">
          {quality?.checking ? "正在检测…" : cadence}
        </span>
      </div>
      {!quality?.enabled || !quality.eligible ? (
        <p className="p-4 text-sm text-muted-foreground">
          {quality && !quality.eligible
            ? "仅监测 active / paused 的非 Free OpenAI 账号。"
            : "监测尚未启用。启用后定期检测 Candy，仅在准备切换账号状态时检测指纹。"}
        </p>
      ) : (
        <div className="space-y-4 p-4">
          <div
            className={cn(
              "grid gap-3",
              hasFingerprint ? "grid-cols-2" : "grid-cols-1",
            )}
          >
            <div className="rounded-lg border bg-background/70 p-3">
              <p className="text-[11px] uppercase tracking-wider text-muted-foreground">
                Candy
              </p>
              <p
                className={cn(
                  "mt-1 text-3xl font-semibold tabular-nums",
                  candyVerdict(last) === "smart"
                    ? "text-emerald-600 dark:text-emerald-400"
                    : candyVerdict(last) === "degraded"
                      ? "text-rose-600 dark:text-rose-400"
                      : "text-muted-foreground",
                )}
              >
                {last?.candyAnswer === "invalid"
                  ? "降智"
                  : (last?.candyAnswer ?? "—")}
              </p>
              <p className="mt-1 text-xs text-muted-foreground">
                21 正常 · 29 或未按格式输出均为降智
              </p>
              {last?.candyAnswer === "invalid" ? (
                <p className="mt-1 text-xs text-rose-600 dark:text-rose-400">
                  未按要求在最后一行输出 21 或 29。
                </p>
              ) : null}
            </div>
            {hasFingerprint ? (
              <div className="min-w-0 rounded-lg border bg-background/70 p-3">
                <p className="text-[11px] uppercase tracking-wider text-muted-foreground">
                  切换确认指纹
                </p>
                <p className="mt-2 break-words text-sm font-semibold">
                  {last?.fingerprint?.model ?? "未确认"}
                </p>
                <p className="mt-2 text-xs text-muted-foreground">
                  {last?.fingerprint?.confidence != null
                    ? `${(last.fingerprint.confidence * 100).toFixed(1)}% 置信度 · ${last.fingerprint.validSamples}/3 样本`
                    : "未取得切换依据，保持当前账号状态"}
                </p>
              </div>
            ) : null}
          </div>
          {recovering ? (
            <div className="rounded-lg border border-sky-500/25 bg-sky-500/5 p-3">
              <div className="mb-2 flex justify-between text-xs font-medium">
                <span>30 分钟恢复观察</span>
                <span>{quality.recoveryPasses}/3 次复检</span>
              </div>
              <div className="grid grid-cols-3 gap-2" aria-hidden="true">
                {[1, 2, 3].map((step) => (
                  <div
                    key={step}
                    className={cn(
                      "h-1.5 rounded-full",
                      quality.recoveryPasses >= step
                        ? "bg-sky-500"
                        : "bg-sky-500/15",
                    )}
                  />
                ))}
              </div>
              <p className="mt-2 text-xs text-muted-foreground">
                连续三次 21，最后一次确认 Astra 后才恢复 active。
              </p>
            </div>
          ) : null}
          {candyFailed(last) ? (
            <p
              role="status"
              className="rounded-lg border border-amber-500/30 bg-amber-500/5 p-3 text-xs text-amber-800 dark:text-amber-200"
            >
              {last?.error} · 不据此切换账号状态
            </p>
          ) : null}
          <dl className="grid gap-1 text-xs text-muted-foreground">
            <div className="flex flex-wrap justify-between gap-2">
              <dt>最近检测</dt>
              <dd>
                {last ? formatDateTimeInline(last.checkedAt) : "等待首次检测"}
              </dd>
            </div>
            <div className="flex flex-wrap justify-between gap-2">
              <dt>下次检测</dt>
              <dd>
                {quality.checking
                  ? "正在执行"
                  : quality.nextCheckAt
                    ? formatDateTimeInline(quality.nextCheckAt)
                    : "等待调度"}
              </dd>
            </div>
          </dl>
          {quality.history.length > 0 ? (
            <div className="border-t pt-3">
              <h4 className="text-xs font-medium text-muted-foreground">
                最近检测记录
              </h4>
              <p className="mb-3 mt-1 text-[11px] text-muted-foreground">
                连续相同结果合并显示，时间范围仅覆盖已有检测记录。
              </p>
              <ol
                aria-label="检测时间段"
                className="max-h-80 space-y-2 overflow-y-auto"
              >
                {historyGroups.map((entries, index) => {
                  const first = entries[0];
                  const last = entries[entries.length - 1];
                  const verdict = candyVerdict(first);
                  const invalidCount = entries.filter(
                    (entry) => entry.candyAnswer === "invalid",
                  ).length;
                  const answer = invalidCount > 0 ? null : first.candyAnswer;
                  const evidence = entries.filter(
                    (entry) =>
                      entry.fingerprint != null ||
                      entry.action != null ||
                      (entry.candyAnswer != null && entry.error != null),
                  );
                  return (
                    <li
                      key={`${first.checkedAt}-${index}`}
                      className={cn(
                        "min-w-0 rounded-lg border border-l-4 bg-background/60 p-3 text-xs",
                        verdict === "smart"
                          ? "border-l-emerald-500"
                          : verdict === "degraded"
                            ? "border-l-rose-500"
                            : "border-l-amber-500",
                      )}
                    >
                      <div className="flex flex-wrap items-center gap-2">
                        {invalidCount === 0 ? (
                          <span
                            className={cn(
                              "font-semibold tabular-nums",
                              verdict === "smart"
                                ? "text-emerald-600 dark:text-emerald-400"
                                : verdict === "degraded"
                                  ? "text-rose-600 dark:text-rose-400"
                                  : "text-amber-600 dark:text-amber-400",
                            )}
                          >
                            {answer ?? "!"}
                          </span>
                        ) : null}
                        <span className="font-medium">
                          {verdict === "smart"
                            ? "正常"
                            : verdict === "degraded"
                              ? "降智"
                              : candyFailed(first)
                                ? "检测异常"
                                : "未判定"}
                        </span>
                        <span className="ml-auto rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground">
                          {entries.length} 次检测
                        </span>
                      </div>
                      {invalidCount > 0 ? (
                        <p className="mt-2 text-rose-600 dark:text-rose-400">
                          含 {invalidCount} 次未按格式输出，均计为降智。
                        </p>
                      ) : null}
                      <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-muted-foreground">
                        <time dateTime={first.checkedAt}>
                          {formatDateTimeInline(first.checkedAt)}
                        </time>
                        {entries.length > 1 ? (
                          <>
                            <span aria-label="至">—</span>
                            <time dateTime={last.checkedAt}>
                              {formatDateTimeInline(last.checkedAt)}
                            </time>
                          </>
                        ) : null}
                      </div>
                      {evidence.length > 0 ? (
                        <details className="mt-2 border-t pt-2 text-muted-foreground">
                          <summary className="cursor-pointer text-[11px]">
                            指纹 / 状态切换记录
                          </summary>
                          <div className="mt-2 space-y-2">
                            {evidence.map((entry, evidenceIndex) => (
                              <div
                                key={`${entry.checkedAt}-${evidenceIndex}`}
                                className="flex flex-wrap gap-x-3 gap-y-1"
                              >
                                <time dateTime={entry.checkedAt}>
                                  {formatDateTimeInline(entry.checkedAt)}
                                </time>
                                {entry.fingerprint != null ||
                                entry.error != null ? (
                                  <span className="break-all">
                                    {entry.fingerprint?.model ?? "指纹未确认"}
                                  </span>
                                ) : null}
                                {entry.action ? (
                                  <span className="font-medium text-foreground">
                                    {entry.action === "paused"
                                      ? "自动暂停"
                                      : "自动恢复"}
                                  </span>
                                ) : null}
                              </div>
                            ))}
                          </div>
                        </details>
                      ) : null}
                    </li>
                  );
                })}
              </ol>
            </div>
          ) : null}
        </div>
      )}
    </section>
  );
}
