"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { fetchLeads, fetchResumes } from "@/lib/api";
import {
  ALL_JOB_STATES,
  HITL_ATTENTION_STATES,
  type JobSpec,
  type JobState,
} from "@/lib/types";

const PAGE_SIZE = 25;

function stateBadgeClass(state: JobState): string {
  if (HITL_ATTENTION_STATES.has(state)) {
    return "border-amber-500/40 bg-amber-500/15 text-amber-300";
  }
  if (state === "CONFIRMED" || state === "SUBMITTED") {
    return "border-emerald-500/40 bg-emerald-500/15 text-emerald-300";
  }
  if (state === "FAILED" || state === "GEO_REJECTED" || state === "EXPIRED") {
    return "border-rose-500/40 bg-rose-500/15 text-rose-300";
  }
  return "border-slate-700 bg-slate-800 text-slate-300";
}

export default function LeadQueuePage() {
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
      setError(err instanceof Error ? err.message : "Failed to load leads");
    } finally {
      setLoading(false);
    }
  }, [stateFilter, channelFilter, archetypeFilter, offset]);

  useEffect(() => {
    void load();
  }, [load]);

  const attentionCount = items.filter((item) => HITL_ATTENTION_STATES.has(item.state)).length;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold text-white">Lead Queue &amp; HITL Triage</h1>
          <p className="text-sm text-slate-400">
            Showing {items.length} of {total} leads ({attentionCount} needing triage on this page)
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

      {unconfirmedProfiles > 0 && (
        <div className="rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-sm text-amber-200">
          {unconfirmedProfiles} resume profile(s) awaiting confirmation.{" "}
          <code className="font-mono">seed/master_resume.json</code> fallback remains active for
          unconfirmed profiles —{" "}
          <Link href="/resumes" className="font-semibold underline hover:text-white">
            Review in /resumes
          </Link>
          .
        </div>
      )}

      <div className="grid gap-3 rounded-xl border border-slate-800 bg-slate-900/60 p-4 sm:grid-cols-3">
        <div>
          <label className="mb-1 block text-xs font-medium uppercase tracking-wider text-slate-400">
            State
          </label>
          <select
            value={stateFilter}
            onChange={(e) => {
              setOffset(0);
              setStateFilter(e.target.value);
            }}
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100"
          >
            <option value="">All States</option>
            {ALL_JOB_STATES.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        </div>

        <div>
          <label className="mb-1 block text-xs font-medium uppercase tracking-wider text-slate-400">
            Channel
          </label>
          <select
            value={channelFilter}
            onChange={(e) => {
              setOffset(0);
              setChannelFilter(e.target.value);
            }}
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100"
          >
            <option value="">All Channels</option>
            <option value="playwright_ats">playwright_ats</option>
            <option value="resend_email">resend_email</option>
          </select>
        </div>

        <div>
          <label className="mb-1 block text-xs font-medium uppercase tracking-wider text-slate-400">
            Archetype
          </label>
          <input
            type="text"
            value={archetypeFilter}
            placeholder="e.g. backend_platform"
            onChange={(e) => {
              setOffset(0);
              setArchetypeFilter(e.target.value);
            }}
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100 placeholder:text-slate-600"
          />
        </div>
      </div>

      <div className="flex flex-wrap gap-2">
        {(
          [
            "AWAITING_APPROVAL",
            "GEO_REVIEW",
            "NO_CHANNEL",
            "PAUSED_QUESTION",
            "CAPTCHA_PAUSED",
            "SUBMIT_UNKNOWN",
          ] as const
        ).map((quickState) => (
          <button
            key={quickState}
            type="button"
            onClick={() => {
              setOffset(0);
              setStateFilter(stateFilter === quickState ? "" : quickState);
            }}
            className={`rounded-full border px-3 py-1 text-xs font-medium transition ${
              stateFilter === quickState
                ? "border-amber-400 bg-amber-500/20 text-amber-200"
                : "border-slate-700 bg-slate-900 text-slate-300 hover:border-slate-500"
            }`}
          >
            {quickState}
          </button>
        ))}
      </div>

      {error && (
        <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-sm text-rose-300">
          {error}
        </div>
      )}

      <div className="overflow-hidden rounded-xl border border-slate-800 bg-slate-900/40">
        <table className="min-w-full divide-y divide-slate-800 text-left text-sm">
          <thead className="bg-slate-900/90 text-xs uppercase tracking-wider text-slate-400">
            <tr>
              <th className="px-4 py-3">Role &amp; Company</th>
              <th className="px-4 py-3">State</th>
              <th className="px-4 py-3">Connector</th>
              <th className="px-4 py-3">Discovered</th>
              <th className="px-4 py-3 text-right">Action</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/80">
            {loading ? (
              <tr>
                <td colSpan={5} className="px-4 py-8 text-center text-slate-400">
                  Loading leads...
                </td>
              </tr>
            ) : items.length === 0 ? (
              <tr>
                <td colSpan={5} className="px-4 py-8 text-center text-slate-400">
                  No leads match the current filters.
                </td>
              </tr>
            ) : (
              items.map((lead) => (
                <tr key={lead.job_id} className="hover:bg-slate-800/40">
                  <td className="px-4 py-3">
                    <div className="font-medium text-white">{lead.role_title}</div>
                    <div className="text-xs text-slate-400">
                      {lead.company_name} · {lead.employer_entity}
                    </div>
                  </td>
                  <td className="px-4 py-3">
                    <span
                      className={`inline-flex rounded-full border px-2.5 py-0.5 text-xs font-medium ${stateBadgeClass(
                        lead.state,
                      )}`}
                    >
                      {lead.state}
                    </span>
                  </td>
                  <td className="px-4 py-3 text-xs text-slate-300">
                    {lead.connector} ({lead.source_tier})
                  </td>
                  <td className="px-4 py-3 text-xs text-slate-400">
                    {new Date(lead.discovered_at).toLocaleString()}
                  </td>
                  <td className="px-4 py-3 text-right">
                    <Link
                      href={`/leads/${lead.job_id}`}
                      className="inline-flex rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-emerald-500"
                    >
                      Inspect &amp; Triage
                    </Link>
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>

      <div className="flex items-center justify-between">
        <button
          type="button"
          disabled={offset === 0}
          onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
          className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-sm text-slate-200 disabled:opacity-40"
        >
          Previous
        </button>
        <span className="text-xs text-slate-400">
          Page {Math.floor(offset / PAGE_SIZE) + 1} of {Math.max(1, Math.ceil(total / PAGE_SIZE))}
        </span>
        <button
          type="button"
          disabled={offset + PAGE_SIZE >= total}
          onClick={() => setOffset(offset + PAGE_SIZE)}
          className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-sm text-slate-200 disabled:opacity-40"
        >
          Next
        </button>
      </div>
    </div>
  );
}
