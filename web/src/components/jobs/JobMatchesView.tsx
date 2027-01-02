"use client";

import { motion } from "framer-motion";
import { ArrowRight, Briefcase, CheckCircle2, Clock, RefreshCw, XCircle } from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { PageTransition } from "@/components/ui/motion";
import { Skeleton } from "@/components/ui/skeleton";
import { fetchLeads, fetchResumes } from "@/lib/api";
import {
  ALL_JOB_STATES,
  HITL_ATTENTION_STATES,
  type JobSpec,
  type JobState,
} from "@/lib/types";
import { cn } from "@/lib/utils";

const PAGE_SIZE = 25;

function stateBadgeVariant(state: JobState): "warning" | "success" | "danger" | "neutral" {
  if (HITL_ATTENTION_STATES.has(state)) return "warning";
  if (state === "CONFIRMED" || state === "SUBMITTED") return "success";
  if (state === "FAILED" || state === "GEO_REJECTED" || state === "EXPIRED") return "danger";
  return "neutral";
}

function formatStateLabel(state: string): string {
  return state
    .toLowerCase()
    .split("_")
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ");
}

function formatApplicationMethod(item: JobSpec): string {
  if (item.ats_platform) return item.ats_platform;
  if (item.recipient_email) return "Email";
  return item.connector;
}

export function JobMatchesView() {
  const [items, setItems] = useState<JobSpec[]>([]);
  const [total, setTotal] = useState(0);
  const [stateFilter, setStateFilter] = useState<string>("");
  const [channelFilter, setChannelFilter] = useState<string>("");
  const [archetypeFilter, setArchetypeFilter] = useState<string>("");
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [unconfirmedProfiles, setUnconfirmedProfiles] = useState(0);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [data, resumes] = await Promise.all([
        fetchLeads({
          state: stateFilter || undefined,
          channel: channelFilter || undefined,
          archetype: archetypeFilter || undefined,
          limit: PAGE_SIZE,
          offset,
        }),
        fetchResumes().catch(() => null),
      ]);
      setItems(data.items);
      setTotal(data.total);
      if (resumes) {
        setUnconfirmedProfiles(resumes.items.filter((p) => !p.is_confirmed).length);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load jobs");
    } finally {
      setLoading(false);
    }
  }, [stateFilter, channelFilter, archetypeFilter, offset]);

  useEffect(() => {
    void load();
  }, [load]);

  const attentionCount = items.filter((item) => HITL_ATTENTION_STATES.has(item.state)).length;
  const confirmedCount = items.filter(
    (item) => item.state === "CONFIRMED" || item.state === "SUBMITTED",
  ).length;
  const failedCount = items.filter(
    (item) =>
      item.state === "FAILED" || item.state === "GEO_REJECTED" || item.state === "EXPIRED",
  ).length;

  return (
    <PageTransition className="mx-auto max-w-7xl space-y-6 px-4 py-8 sm:px-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-foreground">
            Job Matches
          </h1>
          <p className="mt-1 text-sm text-muted">
            Showing {items.length} of {total} jobs · {attentionCount} waiting for your review
          </p>
        </div>
        <Button
          type="button"
          variant="secondary"
          size="icon"
          aria-label="Refresh"
          title="Refresh jobs"
          disabled={loading}
          onClick={() => void load()}
        >
          <RefreshCw className={cn("h-4 w-4", loading && "animate-spin")} />
        </Button>
      </div>

      {/* Summary strip */}
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <Card className="flex items-center justify-between p-4">
          <div>
            <p className="text-xs font-medium text-muted">Total jobs</p>
            <p className="mt-1 font-mono text-2xl font-semibold text-foreground">{total}</p>
          </div>
          <span className="inline-flex h-9 w-9 items-center justify-center rounded-lg bg-surface-elevated text-muted">
            <Briefcase className="h-4 w-4" />
          </span>
        </Card>
        <Card className="flex items-center justify-between p-4">
          <div>
            <p className="text-xs font-medium text-muted">Waiting for review</p>
            <p className="mt-1 font-mono text-2xl font-semibold text-warning">{attentionCount}</p>
          </div>
          <span className="inline-flex h-9 w-9 items-center justify-center rounded-lg bg-warning-soft text-warning">
            <Clock className="h-4 w-4" />
          </span>
        </Card>
        <Card className="flex items-center justify-between p-4">
          <div>
            <p className="text-xs font-medium text-muted">Submitted</p>
            <p className="mt-1 font-mono text-2xl font-semibold text-accent">{confirmedCount}</p>
          </div>
          <span className="inline-flex h-9 w-9 items-center justify-center rounded-lg bg-accent-soft text-accent">
            <CheckCircle2 className="h-4 w-4" />
          </span>
        </Card>
        <Card className="flex items-center justify-between p-4">
          <div>
            <p className="text-xs font-medium text-muted">Skipped / failed</p>
            <p className="mt-1 font-mono text-2xl font-semibold text-danger">{failedCount}</p>
          </div>
          <span className="inline-flex h-9 w-9 items-center justify-center rounded-lg bg-danger-soft text-danger">
            <XCircle className="h-4 w-4" />
          </span>
        </Card>
      </div>

      {unconfirmedProfiles > 0 && (
        <div className="rounded-xl border border-warning-border bg-warning-soft px-4 py-3 text-sm text-warning">
          {unconfirmedProfiles} resume profile(s) awaiting confirmation.{" "}
          <Link href="/resumes" className="font-semibold underline hover:opacity-80">
            Review in Resumes
          </Link>
          .
        </div>
      )}

      {/* Filters */}
      <Card className="grid gap-3 p-4 sm:grid-cols-3">
        <div>
          <label className="mb-1.5 block text-xs font-medium text-muted">
            Status
          </label>
          <select
            value={stateFilter}
            onChange={(e) => {
              setOffset(0);
              setStateFilter(e.target.value);
            }}
            className="h-10 w-full rounded-lg border border-border-strong bg-background px-3 text-sm text-foreground focus-visible:border-accent focus-visible:outline-none"
          >
            <option value="">All statuses</option>
            {ALL_JOB_STATES.map((s) => (
              <option key={s} value={s}>
                {formatStateLabel(s)}
              </option>
            ))}
          </select>
        </div>

        <div>
          <label className="mb-1.5 block text-xs font-medium text-muted">
            Application method
          </label>
          <select
            value={channelFilter}
            onChange={(e) => {
              setOffset(0);
              setChannelFilter(e.target.value);
            }}
            className="h-10 w-full rounded-lg border border-border-strong bg-background px-3 text-sm text-foreground focus-visible:border-accent focus-visible:outline-none"
          >
            <option value="">All methods</option>
            <option value="ats_playwright">Job site form</option>
            <option value="email">Email</option>
            <option value="none">Manual</option>
          </select>
        </div>

        <div>
          <label className="mb-1.5 block text-xs font-medium text-muted">
            Role type
          </label>
          <input
            type="text"
            placeholder="e.g. backend, platform"
            value={archetypeFilter}
            onChange={(e) => {
              setOffset(0);
              setArchetypeFilter(e.target.value);
            }}
            className="h-10 w-full rounded-lg border border-border-strong bg-background px-3 text-sm text-foreground placeholder:text-subtle focus-visible:border-accent focus-visible:outline-none"
          />
        </div>
      </Card>

      {error && (
        <div className="rounded-xl border border-danger-border bg-danger-soft px-4 py-3 text-sm text-danger">
          {error}
        </div>
      )}

      {/* Table */}
      <Card className="overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full text-left text-sm">
            <thead className="border-b border-border bg-surface-elevated/60 text-xs font-medium text-muted">
              <tr>
                <th className="px-4 py-3">Role</th>
                <th className="px-4 py-3">Company</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3">Method</th>
                <th className="px-4 py-3">Added</th>
                <th className="px-4 py-3 text-right">Action</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {loading && (
                <>
                  {[0, 1, 2, 3].map((row) => (
                    <tr key={row}>
                      <td colSpan={6} className="px-4 py-3">
                        <Skeleton className="h-6 w-full" />
                      </td>
                    </tr>
                  ))}
                </>
              )}

              {!loading && items.length === 0 && (
                <tr>
                  <td colSpan={6} className="px-4 py-14 text-center">
                    <Briefcase className="mx-auto h-8 w-8 text-subtle" />
                    <p className="mt-3 text-sm font-medium text-foreground">No jobs yet</p>
                    <p className="mt-1 text-xs text-muted">
                      New matches will show up here as soon as they arrive.
                    </p>
                  </td>
                </tr>
              )}

              {!loading &&
                items.map((item, idx) => (
                  <motion.tr
                    key={item.job_id}
                    initial={{ opacity: 0, y: 6 }}
                    animate={{ opacity: 1, y: 0 }}
                    transition={{ duration: 0.18, delay: Math.min(idx * 0.02, 0.2) }}
                    className="transition-colors hover:bg-surface-elevated/50"
                  >
                    <td className="px-4 py-3.5 font-medium text-foreground">
                      <Link
                        href={`/leads/${item.job_id}`}
                        className="hover:text-accent hover:underline"
                      >
                        {item.role_title}
                      </Link>
                    </td>
                    <td className="px-4 py-3.5 text-muted">{item.company_name}</td>
                    <td className="px-4 py-3.5">
                      <Badge variant={stateBadgeVariant(item.state)}>
                        {formatStateLabel(item.state)}
                      </Badge>
                    </td>
                    <td className="px-4 py-3.5 font-mono text-xs text-muted">
                      {formatApplicationMethod(item)}
                    </td>
                    <td className="px-4 py-3.5 font-mono text-xs text-muted">
                      {new Date(item.discovered_at).toLocaleDateString()}
                    </td>
                    <td className="px-4 py-3.5 text-right">
                      <Button asChild variant="ghost" size="sm">
                        <Link href={`/leads/${item.job_id}`}>
                          Review
                          <ArrowRight className="h-3.5 w-3.5" />
                        </Link>
                      </Button>
                    </td>
                  </motion.tr>
                ))}
            </tbody>
          </table>
        </div>

        {/* Pagination */}
        {total > PAGE_SIZE && (
          <div className="flex items-center justify-between border-t border-border px-4 py-3 text-xs text-muted">
            <span>
              Page {Math.floor(offset / PAGE_SIZE) + 1} of {Math.ceil(total / PAGE_SIZE)}
            </span>
            <div className="flex gap-2">
              <Button
                type="button"
                variant="secondary"
                size="sm"
                disabled={offset === 0}
                onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
              >
                Previous
              </Button>
              <Button
                type="button"
                variant="secondary"
                size="sm"
                disabled={offset + PAGE_SIZE >= total}
                onClick={() => setOffset(offset + PAGE_SIZE)}
              >
                Next
              </Button>
            </div>
          </div>
        )}
      </Card>
    </PageTransition>
  );
}
