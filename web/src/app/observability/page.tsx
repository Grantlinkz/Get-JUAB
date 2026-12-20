"use client";

import { useCallback, useEffect, useState } from "react";
import { fetchObservabilitySummary } from "@/lib/api";
import type { ObservabilitySummary } from "@/lib/types";

export default function ObservabilityPage() {
  const [summary, setSummary] = useState<ObservabilitySummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setSummary(await fetchObservabilitySummary());
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load observability summary");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  if (loading) {
    return <div className="py-12 text-center text-slate-400">Loading observability metrics...</div>;
  }

  if (!summary) {
    return (
      <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 p-4 text-rose-300">
        {error ?? "Observability summary unavailable"}
      </div>
    );
  }

  const budgetPct = Math.min(100, (summary.monthly_spend_usd / 50.0) * 100);
  const rubberStamping =
    summary.median_dwell_seconds !== null && summary.median_dwell_seconds < 10.0;

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-white">Unit Economics &amp; Quality</h1>
          <p className="text-sm text-slate-400">
            Budget Governor (&le; $50/mo), Dual Gatekeeper rates, dwell latency, and connector health
          </p>
        </div>
        <button
          type="button"
          onClick={() => void load()}
          className="rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-sm font-medium text-slate-200 hover:bg-slate-700"
        >
          Refresh
        </button>
      </div>

      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
          <div className="text-xs uppercase tracking-wider text-slate-400">Monthly Spend</div>
          <div className="mt-1 text-2xl font-semibold text-white">
            ${summary.monthly_spend_usd.toFixed(2)}{" "}
            <span className="text-sm font-normal text-slate-400">/ $50.00</span>
          </div>
          <div className="mt-2 h-2 overflow-hidden rounded-full bg-slate-800">
            <div className="h-full bg-emerald-500" style={{ width: `${budgetPct}%` }} />
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
          <div className="text-xs uppercase tracking-wider text-slate-400">Daily Variable Spend</div>
          <div className="mt-1 text-2xl font-semibold text-white">
            ${summary.daily_spend_usd.toFixed(4)}
          </div>
          <div className="mt-1 text-xs text-slate-400">
            Tier B Search:{" "}
            <span className={summary.daily_tier_b_throttled ? "text-amber-300" : "text-emerald-300"}>
              {summary.daily_tier_b_throttled ? "THROTTLED" : "ACTIVE"}
            </span>
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
          <div className="text-xs uppercase tracking-wider text-slate-400">NLI / Fallback Rates</div>
          <div className="mt-1 text-lg font-semibold text-white">
            False Rej: {(summary.nli_false_rejection_rate * 100).toFixed(1)}%
          </div>
          <div className="text-sm text-slate-300">
            Fallback to Master: {(summary.fallback_to_master_rate * 100).toFixed(1)}%
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
          <div className="text-xs uppercase tracking-wider text-slate-400">Median Dwell Time</div>
          <div className="mt-1 text-2xl font-semibold text-white">
            {summary.median_dwell_seconds !== null ? `${summary.median_dwell_seconds}s` : "N/A"}
          </div>
          {rubberStamping && (
            <div className="mt-1 text-xs font-medium text-amber-300">
              Warning: &lt; 10s rubber-stamping risk
            </div>
          )}
          <div className="mt-1 text-xs text-slate-400">
            Cost / Confirmed:{" "}
            {summary.cost_per_confirmed_app_usd !== null
              ? `$${summary.cost_per_confirmed_app_usd.toFixed(2)}`
              : "N/A"}
          </div>
        </div>
      </div>

      <section className="rounded-xl border border-slate-800 bg-slate-900/50 p-4">
        <h2 className="mb-3 text-sm font-semibold uppercase tracking-wider text-slate-300">
          21-State Pipeline Funnel
        </h2>
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4 lg:grid-cols-7">
          {Object.entries(summary.funnel_counts).map(([state, count]) => (
            <div key={state} className="rounded-lg border border-slate-800 bg-slate-950 p-2.5">
              <div className="truncate text-[11px] font-medium text-slate-400">{state}</div>
              <div className="mt-0.5 text-lg font-semibold text-white">{count}</div>
            </div>
          ))}
        </div>
      </section>

      <section className="rounded-xl border border-slate-800 bg-slate-900/50 p-4">
        <h2 className="mb-3 text-sm font-semibold uppercase tracking-wider text-slate-300">
          Connector Health
        </h2>
        {Object.keys(summary.connector_health).length === 0 ? (
          <p className="text-sm text-slate-400">No connector activity recorded yet.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="min-w-full divide-y divide-slate-800 text-left text-sm">
              <thead className="text-xs uppercase text-slate-400">
                <tr>
                  <th className="py-2 pr-4">Connector</th>
                  <th className="py-2 pr-4">Total Leads</th>
                  <th className="py-2 pr-4">Submitted</th>
                  <th className="py-2 pr-4">Confirmed</th>
                  <th className="py-2 pr-4">Failed</th>
                  <th className="py-2">Expired</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/70">
                {Object.entries(summary.connector_health).map(([connector, stats]) => (
                  <tr key={connector}>
                    <td className="py-2 pr-4 font-medium text-white">{connector}</td>
                    <td className="py-2 pr-4">{stats.total_leads ?? 0}</td>
                    <td className="py-2 pr-4 text-emerald-300">{stats.submitted ?? 0}</td>
                    <td className="py-2 pr-4 text-emerald-400">{stats.confirmed ?? 0}</td>
                    <td className="py-2 pr-4 text-rose-300">{stats.failed ?? 0}</td>
                    <td className="py-2 text-slate-400">{stats.expired ?? 0}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
