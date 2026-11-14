import { Crown, ShieldCheck } from "lucide-react";

type Props = { planType: string; providerKind?: string; kycEnabled?: boolean };

export function AccountProMaxBanner({
  planType,
  providerKind,
  kycEnabled,
}: Props) {
  if (providerKind === "api_key" || planType.trim().toLowerCase() !== "promax")
    return null;

  return (
    <section
      aria-label="Pro Max membership"
      className="relative isolate overflow-hidden rounded-xl border border-amber-400/40 bg-gradient-to-br from-amber-50 via-yellow-50/60 to-card p-4 shadow-sm dark:border-amber-200/25 dark:from-[#292114] dark:via-[#1b1915] dark:to-card"
    >
      <div
        aria-hidden="true"
        className="pointer-events-none absolute -right-10 -top-12 h-40 w-40 rounded-full bg-amber-300/20 blur-3xl dark:bg-amber-200/10"
      />
      <div className="relative flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-3">
          <span className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl border border-amber-400/40 bg-gradient-to-br from-amber-100 to-yellow-200/60 text-amber-800 shadow-sm dark:from-amber-200/20 dark:to-amber-500/5 dark:text-amber-200">
            <Crown className="h-5 w-5" aria-hidden="true" />
          </span>
          <div>
            <p className="text-[10px] font-semibold uppercase tracking-[0.22em] text-amber-800/80 dark:text-amber-200/70">
              OpenAI · Pro family
            </p>
            <h3 className="mt-0.5 text-2xl font-semibold tracking-tight text-amber-950 dark:text-amber-50">
              Pro Max
            </h3>
          </div>
        </div>
        <span className="inline-flex items-center gap-1.5 rounded-full border border-amber-500/30 bg-background/50 px-2.5 py-1 text-xs font-medium text-amber-900 dark:border-amber-200/25 dark:text-amber-100">
          {kycEnabled ? (
            <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" />
          ) : null}
          {kycEnabled ? "Pro + KYC groups" : "Pro group"}
        </span>
      </div>
      <div className="relative mt-3 flex flex-wrap items-center justify-between gap-1 border-t border-amber-700/10 pt-2.5 text-xs text-amber-900/75 dark:border-amber-200/10 dark:text-amber-100/65">
        <span>
          Upstream plan{" "}
          <code className="ml-1 font-medium text-amber-950 dark:text-amber-100">
            promax
          </code>
        </span>
        <span>Usage follows upstream limits</span>
      </div>
    </section>
  );
}
