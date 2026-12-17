import { useState } from "react";
import { Clock, Cpu, Zap } from "lucide-react";

import type { AccountSummary } from "@/features/accounts/schemas";

function formatDateTime(iso: string | null | undefined): string {
  if (!iso) {
    return "Not refreshed yet";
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

export function AccountModelsPanel({ account }: { account: AccountSummary }) {
  const [showHidden, setShowHidden] = useState(false);
  const models = account.availableModels ?? [];
  const listed = models.filter((m) => m.visibility === "list");
  const hidden = models.filter((m) => m.visibility !== "list");

  return (
    <div className="rounded-lg border bg-muted/20 p-3.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-xs font-medium">
          <Cpu className="h-3.5 w-3.5 text-muted-foreground" />
          <span>Available Models ({listed.length})</span>
        </div>
        <span className="inline-flex items-center gap-1 font-mono text-[11px] text-muted-foreground">
          <Clock className="h-3 w-3" />
          {account.providerKind === "api_key"
            ? "Provider catalog"
            : formatDateTime(account.modelsRefreshedAt)}
        </span>
      </div>

      {listed.length === 0 && hidden.length === 0 ? (
        <p className="mt-2 text-xs text-muted-foreground">
          {account.status === "active"
            ? "Waiting for dynamic upstream model refresh…"
            : "Inactive account — models will refresh automatically once active."}
        </p>
      ) : (
        <div className="mt-2.5 space-y-2">
          <div className="flex flex-wrap gap-1.5">
            {listed.map((model) => (
              <span
                key={model.slug}
                className="inline-flex items-center gap-1 rounded-md border bg-background px-2 py-0.5 font-mono text-[11px]"
              >
                <span>{model.slug}</span>
                {model.serviceTiers.includes("ultrafast") ? (
                  <span className="inline-flex items-center gap-0.5 rounded bg-violet-500/15 px-1 text-[10px] font-sans font-medium text-violet-600 dark:text-violet-300">
                    <Zap className="h-2.5 w-2.5" />
                    ultra
                  </span>
                ) : model.serviceTiers.includes("fast") ? (
                  <span className="rounded bg-amber-500/15 px-1 text-[10px] font-sans font-medium text-amber-700 dark:text-amber-300">
                    fast
                  </span>
                ) : null}
              </span>
            ))}
          </div>

          {hidden.length > 0 ? (
            <div>
              <button
                type="button"
                onClick={() => setShowHidden((prev) => !prev)}
                className="text-[11px] text-muted-foreground underline-offset-4 hover:text-foreground hover:underline"
              >
                {showHidden
                  ? `Hide ${hidden.length} hidden models`
                  : `+${hidden.length} hidden models`}
              </button>
              {showHidden ? (
                <div className="mt-1.5 flex flex-wrap gap-1.5">
                  {hidden.map((model) => (
                    <span
                      key={model.slug}
                      className="rounded-md border border-dashed bg-muted/40 px-2 py-0.5 font-mono text-[11px] text-muted-foreground"
                    >
                      {model.slug}
                    </span>
                  ))}
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      )}
    </div>
  );
}
