import { CalendarClock, Clock3, Pencil } from "lucide-react";
import { useEffect, useId, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { cn } from "@/lib/utils";

const DAY_MS = 86_400_000;

function dateOnly(value: string | null | undefined): string {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toISOString().slice(0, 10);
}

function dateIso(value: string): string | null {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
  const date = new Date(`${value}T00:00:00.000Z`);
  if (Number.isNaN(date.getTime()) || dateOnly(date.toISOString()) !== value)
    return null;
  return date.toISOString();
}

type Props = {
  value: string | null | undefined;
  busy: boolean;
  onSave: (value: string | null) => Promise<void>;
};

export function AccountSubscriptionPanel({ value, busy, onSave }: Props) {
  const inputId = useId();
  const savedDate = dateOnly(value);
  const [now, setNow] = useState(() => new Date());
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState(savedDate);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const disabled = busy || saving;
  const iso = dateIso(draft);

  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 60_000);
    return () => window.clearInterval(timer);
  }, []);

  // The stored UTC midnight is a date-only value, not a precise expiry instant.
  const today = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
  const days = savedDate
    ? Math.round((Date.parse(`${savedDate}T00:00:00Z`) - today) / DAY_MS)
    : null;
  const tone =
    days === null
      ? "border-border bg-muted/20 text-muted-foreground"
      : days <= 0
        ? "border-rose-500/30 from-rose-500/10 text-rose-700 dark:text-rose-300"
        : days <= 7
          ? "border-amber-500/30 from-amber-500/10 text-amber-700 dark:text-amber-300"
          : "border-emerald-500/30 from-emerald-500/10 text-emerald-700 dark:text-emerald-300";
  const countdown =
    days === null
      ? "Date needed"
      : days === 0
        ? "Today"
        : days > 0
          ? `${days} ${days === 1 ? "day" : "days"} left`
          : `${Math.abs(days)} ${days === -1 ? "day" : "days"} past`;

  function changeOpen(next: boolean) {
    if (disabled) return;
    if (next) {
      setDraft(savedDate);
      setError(null);
    }
    setOpen(next);
  }

  async function save(next: string | null) {
    if (disabled) return;
    setSaving(true);
    setError(null);
    try {
      await onSave(next);
      setOpen(false);
    } catch {
      setError(
        "Could not update the date. Your changes have not been saved. Please try again.",
      );
    } finally {
      setSaving(false);
    }
  }

  return (
    <section
      aria-label="Subscription expiry"
      className={cn(
        "rounded-xl border bg-gradient-to-br to-card p-4 shadow-sm",
        tone,
      )}
    >
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <CalendarClock className="h-4 w-4" aria-hidden="true" />
          <h3 className="text-xs font-semibold uppercase tracking-wider">
            Subscription expiry
          </h3>
        </div>
        <Dialog open={open} onOpenChange={changeOpen}>
          <DialogTrigger asChild>
            <Button
              variant="outline"
              size="sm"
              disabled={disabled}
              className="h-8 gap-1.5 bg-background/70 text-foreground"
            >
              <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
              Update
            </Button>
          </DialogTrigger>
          <DialogContent className="sm:max-w-md" showCloseButton={!disabled}>
            <DialogHeader>
              <DialogTitle>Update subscription date</DialogTitle>
              <DialogDescription>
                Record the end of the current billing period. This only changes
                the dashboard date, not your OpenAI subscription.
              </DialogDescription>
            </DialogHeader>
            <form
              onSubmit={(event) => {
                event.preventDefault();
                if (iso && draft !== savedDate) void save(iso);
              }}
              className="space-y-4"
            >
              <div className="space-y-2">
                <Label htmlFor={inputId}>Subscription date</Label>
                <Input
                  id={inputId}
                  type="date"
                  value={draft}
                  disabled={disabled}
                  onChange={(event) => setDraft(event.target.value)}
                />
                <p className="text-xs text-muted-foreground">
                  Confirm against billing details; a payment date plus one month
                  is only an estimate.
                </p>
              </div>
              {error ? (
                <p role="alert" className="text-sm text-destructive">
                  {error}
                </p>
              ) : null}
              <DialogFooter>
                <Button
                  type="button"
                  variant="ghost"
                  className="sm:mr-auto"
                  disabled={disabled || !value}
                  onClick={() => void save(null)}
                >
                  Clear date
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  disabled={disabled}
                  onClick={() => changeOpen(false)}
                >
                  Cancel
                </Button>
                <Button
                  type="submit"
                  disabled={disabled || !iso || draft === savedDate}
                >
                  {saving ? "Saving…" : "Save"}
                </Button>
              </DialogFooter>
            </form>
          </DialogContent>
        </Dialog>
      </div>
      <div className="mt-3 flex flex-wrap items-end justify-between gap-3">
        {savedDate ? (
          <time
            dateTime={savedDate}
            className="text-3xl font-semibold tracking-tight tabular-nums text-foreground"
          >
            {savedDate}
          </time>
        ) : (
          <p className="text-2xl font-semibold text-foreground">Not set</p>
        )}
        <span className="inline-flex items-center gap-1.5 rounded-full border border-current/20 bg-background/60 px-3 py-1 text-sm font-semibold tabular-nums">
          <Clock3 className="h-3.5 w-3.5" aria-hidden="true" />
          {countdown}
        </span>
      </div>
      <p className="mt-2 text-xs text-muted-foreground">
        Manually recorded · confirm with billing
        {days !== null && days <= 0 ? " · Check for renewal" : ""}
      </p>
    </section>
  );
}
