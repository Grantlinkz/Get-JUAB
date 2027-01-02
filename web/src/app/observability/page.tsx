"use client";

import { motion } from "framer-motion";
import { RefreshCw } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { PageTransition } from "@/components/ui/motion";
import { Skeleton } from "@/components/ui/skeleton";
import { fetchObservabilitySummary } from "@/lib/api";
import type { ObservabilitySummary } from "@/lib/types";
import { cn } from "@/lib/utils";

export default function HistoryPage() {
  const [summary, setSummary] = useState<ObservabilitySummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setSummary(await fetchObservabilitySummary());
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load history");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  if (loading && !summary) {
    return (
      <div className="mx-auto max-w-7xl space-y-6 px-4 py-8 sm:px-6">
        <Skeleton className="h-10 w-64" />
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
          {[0, 1, 2, 3].map((i) => (
            <Skeleton key={i} className="h-28 w-full rounded-xl" />
          ))}
        </div>
        <Skeleton className="h-56 w-full rounded-xl" />
      </div>
    );
  }

  if (!summary) {
    return (
      <div className="mx-auto max-w-7xl px-4 py-8 sm:px-6">
        <div className="rounded-xl border border-danger-border bg-danger-soft p-4 text-sm text-danger">
          {error ?? "History summary unavailable"}
        </div>
      </div>
    );
  }

  const budgetPct = Math.min(100, (summary.monthly_spend_usd / 50.0) * 100);
  const budgetBarColor =
    budgetPct >= 90 ? "bg-danger" : budgetPct >= 75 ? "bg-warning" : "bg-accent";
  const rubberStamping =
    summary.median_dwell_seconds !== null && summary.median_dwell_seconds < 10.0;

  return (
    <PageTransition className="mx-auto max-w-7xl space-y-6 px-4 py-8 sm:px-6">
      <div className="flex items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-foreground">History</h1>
          <p className="mt-1 text-sm text-muted">
            Your application activity, monthly spending, and source health
          </p>
        </div>
        <Button
          type="button"
          variant="secondary"
          size="icon"
          aria-label="Refresh"
          title="Refresh history"
          disabled={loading}
          onClick={() => void load()}
        >
          <RefreshCw className={cn("h-4 w-4", loading && "animate-spin")} />
        </Button>
      </div>

      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <Card className="p-4">
          <div className="text-xs font-medium text-muted">Monthly spend</div>
          <div className="mt-1.5 font-mono text-2xl font-semibold text-foreground">
            ${summary.monthly_spend_usd.toFixed(2)}{" "}
            <span className="text-sm font-normal text-subtle">/ $50.00</span>
          </div>
          <div className="mt-3 h-2 overflow-hidden rounded-full bg-surface-elevated">
            <motion.div
              initial={{ width: 0 }}
              animate={{ width: `${budgetPct}%` }}
              transition={{ duration: 0.5, ease: [0.22, 1, 0.36, 1] }}
              className={cn("h-full rounded-full", budgetBarColor)}
            />
          </div>
        </Card>

        <Card className="p-4">
          <div className="text-xs font-medium text-muted">Today&apos;s spend</div>
          <div className="mt-1.5 font-mono text-2xl font-semibold text-foreground">
            ${summary.daily_spend_usd.toFixed(4)}
          </div>
          <div className="mt-2 flex items-center gap-2 text-xs text-muted">
            <span>Search:</span>
            <Badge variant={summary.daily_tier_b_throttled ? "warning" : "success"}>
              {summary.daily_tier_b_throttled ? "Paused" : "Active"}
            </Badge>
          </div>
        </Card>

        <Card className="p-4">
          <div className="text-xs font-medium text-muted">Quality checks</div>
          <div className="mt-1.5 font-mono text-lg font-semibold text-foreground">
            Flagged: {(summary.nli_false_rejection_rate * 100).toFixed(1)}%
          </div>
          <div className="mt-1 text-xs text-muted">
            Kept original: {(summary.fallback_to_master_rate * 100).toFixed(1)}%
          </div>
        </Card>

        <Card className="p-4">
          <div className="text-xs font-medium text-muted">Average review time</div>
          <div className="mt-1.5 font-mono text-2xl font-semibold text-foreground">
            {summary.median_dwell_seconds !== null ? `${summary.median_dwell_seconds}s` : "N/A"}
          </div>
          {rubberStamping && (
            <div className="mt-1 text-xs font-medium text-warning">
              Tip: take a moment to check each change
            </div>
          )}
          <div className="mt-1 text-xs text-muted">
            Cost / application:{" "}
            {summary.cost_per_confirmed_app_usd !== null
              ? `$${summary.cost_per_confirmed_app_usd.toFixed(2)}`
              : "N/A"}
          </div>
        </Card>
      </div>

      <Card className="p-5">
        <h2 className="mb-4 text-sm font-semibold text-foreground">Progress by status</h2>
        <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4 lg:grid-cols-7">
          {Object.entries(summary.funnel_counts).map(([state, count]) => (
            <div
              key={state}
              className="rounded-lg border border-border bg-background p-3 transition-colors hover:border-border-strong"
            >
              <div className="truncate text-[11px] font-medium text-muted">
                {state
                  .toLowerCase()
                  .split("_")
                  .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
                  .join(" ")}
              </div>
              <div className="mt-1 font-mono text-lg font-semibold text-foreground">{count}</div>
            </div>
          ))}
        </div>
      </Card>

      <Card className="overflow-hidden p-5">
        <h2 className="mb-4 text-sm font-semibold text-foreground">Job source activity</h2>
        {Object.keys(summary.connector_health).length === 0 ? (
          <p className="text-sm text-muted">No activity recorded yet.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="min-w-full divide-y divide-border text-left text-sm">
              <thead className="text-xs font-medium text-muted">
                <tr>
                  <th className="py-2 pr-4">Source</th>
                  <th className="py-2 pr-4">Total jobs</th>
                  <th className="py-2 pr-4">Sent</th>
                  <th className="py-2 pr-4">Confirmed</th>
                  <th className="py-2 pr-4">Failed</th>
                  <th className="py-2">Expired</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border/70">
                {Object.entries(summary.connector_health).map(([connector, stats]) => (
                  <tr key={connector} className="hover:bg-surface-elevated/40">
                    <td className="py-2.5 pr-4 font-medium text-foreground">{connector}</td>
                    <td className="py-2.5 pr-4 font-mono text-muted">{stats.total_leads ?? 0}</td>
                    <td className="py-2.5 pr-4 font-mono text-accent">{stats.submitted ?? 0}</td>
                    <td className="py-2.5 pr-4 font-mono text-accent">{stats.confirmed ?? 0}</td>
                    <td className="py-2.5 pr-4 font-mono text-danger">{stats.failed ?? 0}</td>
                    <td className="py-2.5 font-mono text-muted">{stats.expired ?? 0}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </PageTransition>
  );
}
