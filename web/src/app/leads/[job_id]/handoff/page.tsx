"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { fetchLeadDiff } from "@/lib/api";
import type { LeadDiffResponse } from "@/lib/types";

export default function LeadHandoffPage() {
  const params = useParams<{ job_id: string }>();
  const jobId = params.job_id;
  const [data, setData] = useState<LeadDiffResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      const res = await fetchLeadDiff(jobId);
      setData(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load lead details");
    }
  }, [jobId]);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <div className="mx-auto max-w-3xl space-y-6 px-4 py-8 text-foreground sm:px-6">
      <div className="flex items-center justify-between">
        <div>
          <p className="text-xs uppercase tracking-wider text-amber-400">
            Playwright Handoff &amp; Session Recovery
          </p>
          <h1 className="mt-1 text-2xl font-semibold">
            {data ? `${data.job.role_title} — ${data.job.company_name}` : `Lead ${jobId}`}
          </h1>
          {data && (
            <p className="mt-1 text-sm text-slate-400">
              Current state: <span className="font-mono text-amber-300">{data.job.state}</span>
            </p>
          )}
        </div>
        <Link
          href={`/leads/${jobId}`}
          className="rounded-md border border-slate-700 bg-slate-800 px-3 py-1.5 text-sm text-slate-200 hover:bg-slate-700"
        >
          Back to Lead Detail
        </Link>
      </div>

      {error && (
        <div className="rounded-md border border-rose-500/40 bg-rose-500/10 p-3 text-sm text-rose-300">
          {error}
        </div>
      )}

      <section className="space-y-3 rounded-lg border border-slate-800 bg-slate-900/70 p-5">
        <h2 className="text-base font-medium text-slate-100">
          1. Refresh Authenticated Browser Session (if CAPTCHA / Login Wall)
        </h2>
        <p className="text-sm text-slate-300">
          Run the local desktop helper to complete login, 2FA, or CAPTCHA manually and write an
          updated <code className="text-emerald-300">storage_state</code> file, then sync it to{" "}
          <code className="text-emerald-300">playwright_sessions/</code> on the VPS:
        </p>
        <pre className="overflow-x-auto rounded bg-slate-950 p-3 text-xs text-emerald-300">
{`python -m playwright_runner.auth_refresh --platform wellfound
python -m playwright_runner.auth_refresh --platform indeed`}
        </pre>
      </section>

      <section className="space-y-3 rounded-lg border border-slate-800 bg-slate-900/70 p-5">
        <h2 className="text-base font-medium text-slate-100">
          2. Complete or Reconcile the Application
        </h2>
        <p className="text-sm text-slate-300">
          If <code className="text-amber-300">AUTO_SUBMIT=False</code> paused at{" "}
          <code className="text-emerald-300">READY_TO_SUBMIT</code> or you completed the
          application manually, open the{" "}
          <Link href={`/leads/${jobId}`} className="text-emerald-400 underline">
            Lead Detail &amp; Reconciliation panel
          </Link>{" "}
          to record <code className="text-emerald-300">SUBMITTED</code>,{" "}
          <code className="text-emerald-300">CONFIRMED</code>, or{" "}
          <code className="text-rose-300">FAILED</code>.
        </p>
        {data?.job.canonical_url && (
          <a
            href={data.job.canonical_url}
            target="_blank"
            rel="noreferrer"
            className="inline-block rounded-md border border-emerald-500/40 bg-emerald-500/15 px-3 py-1.5 text-sm text-emerald-300 hover:bg-emerald-500/25"
          >
            Open Target Job URL
          </a>
        )}
      </section>
    </div>
  );
}
