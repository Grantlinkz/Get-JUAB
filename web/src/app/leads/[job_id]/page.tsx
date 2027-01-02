"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  adjudicateGeoReview,
  approveLead,
  fetchLeadDiff,
  getLeadPdfUrl,
  reconcileLead,
  rejectLead,
  resolveNoChannelLeads,
  supplyLeadChannel,
  supplyScreeningAnswer,
} from "@/lib/api";
import type { LeadDiffResponse, TailoredBulletDiff } from "@/lib/types";

function verdictBadgeClass(verdict: TailoredBulletDiff["entailment_verdict"]): string {
  if (verdict === "ENTAILED") return "border-emerald-500/40 bg-emerald-500/15 text-emerald-300";
  if (verdict === "EXAGGERATED") return "border-amber-500/40 bg-amber-500/15 text-amber-300";
  return "border-rose-500/40 bg-rose-500/15 text-rose-300";
}

export default function LeadDetailPage() {
  const params = useParams<{ job_id: string }>();
  const jobId = params.job_id;

  const [data, setData] = useState<LeadDiffResponse | null>(null);
  const [editedBullets, setEditedBullets] = useState<Record<string, string>>({});
  const [approveSensitive, setApproveSensitive] = useState(false);
  const [rejectReason, setRejectReason] = useState("");
  const [geoNotes, setGeoNotes] = useState("");
  const [atsUrl, setAtsUrl] = useState("");
  const [recruiterEmail, setRecruiterEmail] = useState("");
  const [questionKey, setQuestionKey] = useState("");
  const [screeningAnswer, setScreeningAnswer] = useState("");
  const [persistToFacts, setPersistToFacts] = useState(false);
  const [confirmationId, setConfirmationId] = useState("");
  const [reconcileNotes, setReconcileNotes] = useState("");

  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [activeTab, setActiveTab] = useState<"diff" | "base" | "pdf">("diff");
  const [error, setError] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [dwellSeconds, setDwellSeconds] = useState(0);
  const openedAtRef = useRef<number>(Date.now());

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetchLeadDiff(jobId);
      setData(res);
      if (res.job.missing_question) {
        setQuestionKey(res.job.missing_question);
      }
      openedAtRef.current = Date.now();
      setDwellSeconds(0);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load lead diff");
    } finally {
      setLoading(false);
    }
  }, [jobId]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    const timer = setInterval(() => {
      setDwellSeconds(Math.round((Date.now() - openedAtRef.current) / 1000));
    }, 1000);
    return () => clearInterval(timer);
  }, []);

  if (loading) {
    return <div className="py-12 text-center text-slate-400">Loading lead diff...</div>;
  }

  if (!data) {
    return (
      <div className="space-y-4">
        <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 p-4 text-rose-300">
          {error ?? "Lead not found"}
        </div>
        <Link href="/" className="text-sm text-emerald-400 hover:underline">
          &larr; Back to Lead Queue
        </Link>
      </div>
    );
  }

  const {
    job,
    geo_evaluation,
    diffs,
    audits,
    pdf_page_count,
    ats_parse_accuracy,
    matched_profile_name,
    matched_keywords,
    matched_profile_snapshot,
    manual_apply_kit,
  } = data;

  const copyText = async (key: string, value: string) => {
    try {
      await navigator.clipboard.writeText(value);
      setCopiedKey(key);
      setTimeout(() => setCopiedKey((prev) => (prev === key ? null : prev)), 1500);
    } catch {
      setError(`Failed to copy "${key}" to clipboard`);
    }
  };
  const auditMap = new Map(audits.map((a) => [a.source_bullet_id, a]));

  const runAction = async (fn: () => Promise<string | void>, successText: string) => {
    setSubmitting(true);
    setError(null);
    setStatusMessage(null);
    try {
      const msg = await fn();
      setStatusMessage(msg ?? successText);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Action failed");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="mx-auto max-w-7xl space-y-6 px-4 py-8 sm:px-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <Link href="/" className="text-xs text-muted hover:text-accent">
            &larr; Back to Jobs
          </Link>
          <h1 className="mt-1 text-2xl font-semibold text-white">{job.role_title}</h1>
          <p className="text-sm text-slate-400">
            {job.company_name} ({job.employer_entity}) · State:{" "}
            <span className="font-semibold text-amber-300">{job.state}</span> · Dwell timer:{" "}
            <span className={dwellSeconds < 10 ? "text-amber-300" : "text-emerald-300"}>
              {dwellSeconds}s
            </span>
          </p>
        </div>

        <div className="flex flex-wrap gap-3 text-xs text-slate-300">
          {matched_profile_name && (
            <div className="rounded-lg border border-emerald-500/40 bg-emerald-500/10 px-3 py-2 text-emerald-200">
              Profile: <span className="font-semibold">{matched_profile_name}</span>
            </div>
          )}
          <div className="rounded-lg border border-slate-800 bg-slate-900 px-3 py-2">
            PDF Pages: <span className="font-semibold text-white">{pdf_page_count ?? "N/A"}</span>
          </div>
          <div className="rounded-lg border border-slate-800 bg-slate-900 px-3 py-2">
            ATS Parse:{" "}
            <span className="font-semibold text-white">
              {ats_parse_accuracy !== null ? `${(ats_parse_accuracy * 100).toFixed(1)}%` : "N/A"}
            </span>
          </div>
          <a
            href={job.canonical_url}
            target="_blank"
            rel="noreferrer"
            className="rounded-lg border border-slate-700 bg-slate-800 px-3 py-2 font-medium text-emerald-300 hover:bg-slate-700"
          >
            Open Posting &nearr;
          </a>
        </div>
      </div>

      {matched_keywords && matched_keywords.length > 0 && (
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="text-slate-400">Matched keywords:</span>
          {matched_keywords.map((kw) => (
            <span
              key={kw}
              className="rounded border border-emerald-500/30 bg-emerald-500/10 px-2 py-0.5 text-emerald-200"
            >
              {kw}
            </span>
          ))}
        </div>
      )}

      {error && (
        <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-sm text-rose-300">
          {error}
        </div>
      )}
      {statusMessage && (
        <div className="rounded-lg border border-emerald-500/40 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-300">
          {statusMessage}
        </div>
      )}

      {geo_evaluation && (
        <section className="rounded-xl border border-slate-800 bg-slate-900/50 p-4">
          <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-300">
            Calibrated Geo-Gate Evaluation
          </h2>
          <div className="mt-2 grid gap-3 text-sm sm:grid-cols-4">
            <div>
              Verdict:{" "}
              <span className="font-semibold text-white">{geo_evaluation.authorization_verdict}</span>
            </div>
            <div>
              Timezone Overlap:{" "}
              <span className="font-semibold text-white">
                {geo_evaluation.timezone_overlap_hours.toFixed(1)}h
              </span>
            </div>
            <div>
              Calibrated Score:{" "}
              <span className="font-semibold text-white">
                {(geo_evaluation.calibrated_score * 100).toFixed(1)}%
              </span>
            </div>
            <div>
              Method: <span className="text-slate-300">{geo_evaluation.confidence_method}</span>
            </div>
          </div>
          <p className="mt-2 rounded bg-slate-950/70 p-2 text-xs text-slate-300">
            Evidence: {geo_evaluation.evidence_span}
          </p>
        </section>
      )}

      {job.state === "GEO_REVIEW" && (
        <section className="rounded-xl border border-amber-500/40 bg-amber-500/10 p-4 space-y-3">
          <h2 className="text-sm font-semibold text-amber-200">GEO_REVIEW Adjudication</h2>
          <input
            type="text"
            value={geoNotes}
            onChange={(e) => setGeoNotes(e.target.value)}
            placeholder="Optional adjudication notes..."
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
          />
          <div className="flex gap-3">
            <button
              type="button"
              disabled={submitting}
              onClick={() =>
                void runAction(
                  () => adjudicateGeoReview(jobId, "GEO_APPROVED", geoNotes).then(() => undefined),
                  "Lead adjudicated as GEO_APPROVED",
                )
              }
              className="rounded-lg bg-emerald-600 px-4 py-2 text-sm font-medium text-white hover:bg-emerald-500"
            >
              Approve Geo (GEO_APPROVED)
            </button>
            <button
              type="button"
              disabled={submitting}
              onClick={() =>
                void runAction(
                  () => adjudicateGeoReview(jobId, "GEO_REJECTED", geoNotes).then(() => undefined),
                  "Lead adjudicated as GEO_REJECTED",
                )
              }
              className="rounded-lg bg-rose-600 px-4 py-2 text-sm font-medium text-white hover:bg-rose-500"
            >
              Reject Geo (GEO_REJECTED)
            </button>
          </div>
        </section>
      )}

      {job.state === "NO_CHANNEL" && (
        <section className="rounded-xl border border-amber-500/40 bg-amber-500/10 p-4 space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h2 className="text-sm font-semibold text-amber-200">
                Manual Application &amp; Channel Handoff
              </h2>
              <p className="text-xs text-slate-300">
                Apply externally with your tailored PDF, or supply an ATS URL / recruiter email for
                automated execution.
              </p>
            </div>
            <div className="flex flex-wrap gap-2">
              <a
                href={manual_apply_kit?.apply_url ?? job.canonical_url}
                target="_blank"
                rel="noopener noreferrer"
                className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-emerald-300 hover:bg-slate-800"
              >
                Open Career Page &nearr;
              </a>
              {pdf_page_count !== null && (
                <a
                  href={`${getLeadPdfUrl(jobId)}?download=1`}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="rounded-lg border border-emerald-500/40 bg-emerald-600/20 px-3 py-1.5 text-xs font-medium text-emerald-200 hover:bg-emerald-600/30"
                >
                  Download Tailored PDF
                </a>
              )}
            </div>
          </div>

          {manual_apply_kit && (
            <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3 space-y-3">
              <div className="flex items-center justify-between">
                <h3 className="text-xs font-semibold uppercase tracking-wider text-emerald-300">
                  Personalized Apply Kit (Copy &amp; Fill)
                </h3>
                {manual_apply_kit.notes && (
                  <span className="text-[11px] text-slate-400">{manual_apply_kit.notes}</span>
                )}
              </div>
              <div className="grid gap-2 sm:grid-cols-2">
                {Object.entries({
                  ...manual_apply_kit.profile_fields,
                  ...manual_apply_kit.sensitive_fields,
                  ...manual_apply_kit.custom_answers,
                }).map(([key, val]) => (
                  <div
                    key={key}
                    className="flex items-center justify-between gap-2 rounded border border-slate-800 bg-slate-900/70 px-2.5 py-1.5 text-xs"
                  >
                    <div className="min-w-0">
                      <div className="font-mono text-[11px] text-slate-400">{key}</div>
                      <div className="truncate text-slate-100">{val}</div>
                    </div>
                    <button
                      type="button"
                      onClick={() => copyText(key, val)}
                      className="shrink-0 rounded border border-slate-700 bg-slate-800 px-2 py-1 text-[11px] text-emerald-300 hover:bg-slate-700"
                    >
                      {copiedKey === key ? "Copied" : "Copy"}
                    </button>
                  </div>
                ))}
              </div>
            </div>
          )}

          <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3 space-y-2">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-300">
              Manual Apply Reconciliation
            </h3>
            <div className="grid gap-3 sm:grid-cols-2">
              <input
                type="text"
                value={confirmationId}
                onChange={(e) => setConfirmationId(e.target.value)}
                placeholder="Confirmation ID (optional)"
                className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              />
              <input
                type="text"
                value={reconcileNotes}
                onChange={(e) => setReconcileNotes(e.target.value)}
                placeholder="Notes (optional)"
                className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              />
            </div>
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                disabled={submitting}
                onClick={() =>
                  void runAction(
                    () =>
                      reconcileLead(jobId, {
                        target_state: "SUBMITTED",
                        confirmation_id: confirmationId.trim() || null,
                        notes: reconcileNotes.trim() || null,
                      }).then(() => undefined),
                    "Manual application recorded as SUBMITTED",
                  )
                }
                className="rounded-lg bg-emerald-600 px-4 py-2 text-sm font-medium text-white hover:bg-emerald-500 disabled:opacity-40"
              >
                I Applied Manually
              </button>
              <button
                type="button"
                disabled={submitting}
                onClick={() =>
                  void runAction(
                    async () => {
                      const res = await resolveNoChannelLeads({ job_id: jobId });
                      if (res.resolved_ats > 0 || res.resolved_email > 0) {
                        return "Channel resolved and moved to AWAITING_APPROVAL";
                      }
                      if (res.checked > 0 && res.still_no_channel === 0) {
                        return "Lead resolved as duplicate and moved to DUPLICATE_APPLIED";
                      }
                      throw new Error("No channel found on re-check");
                    },
                    "Channel resolved and moved to AWAITING_APPROVAL",
                  )
                }
                className="rounded-lg border border-slate-600 bg-slate-800 px-4 py-2 text-sm font-medium text-white hover:bg-slate-700 disabled:opacity-40"
              >
                Re-check Channel
              </button>
            </div>
          </div>

          <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3 space-y-2">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-300">
              Supply Execution Channel
            </h3>
            <div className="grid gap-3 sm:grid-cols-2">
              <input
                type="url"
                value={atsUrl}
                onChange={(e) => setAtsUrl(e.target.value)}
                placeholder="ATS URL (https://boards.greenhouse.io/...)"
                className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              />
              <input
                type="email"
                value={recruiterEmail}
                onChange={(e) => setRecruiterEmail(e.target.value)}
                placeholder="Or recruiter email (hiring@company.com)"
                className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              />
            </div>
            <button
              type="button"
              disabled={submitting || (!atsUrl.trim() && !recruiterEmail.trim())}
              onClick={() =>
                void runAction(
                  () =>
                    supplyLeadChannel(jobId, {
                      ats_url: atsUrl.trim() || null,
                      recruiter_email: recruiterEmail.trim() || null,
                    }).then(() => undefined),
                  "Channel supplied and moved to AWAITING_APPROVAL",
                )
              }
              className="rounded-lg border border-emerald-500/40 bg-emerald-600/20 px-4 py-2 text-sm font-medium text-emerald-200 hover:bg-emerald-600/30 disabled:opacity-40"
            >
              Save Channel &amp; Move to AWAITING_APPROVAL
            </button>
          </div>
        </section>
      )}

      {job.state === "PAUSED_QUESTION" && (
        <section className="rounded-xl border border-amber-500/40 bg-amber-500/10 p-4 space-y-3">
          <h2 className="text-sm font-semibold text-amber-200">Supply Missing Screening Answer</h2>
          {job.missing_question && (
            <p className="text-xs text-amber-100">
              Runner paused on required screening question:{" "}
              <code className="rounded bg-slate-900 px-1.5 py-0.5 font-mono text-amber-300">
                {job.missing_question}
              </code>
            </p>
          )}
          <div className="grid gap-3 sm:grid-cols-2">
            <input
              type="text"
              value={questionKey}
              readOnly={Boolean(job.missing_question)}
              onChange={(e) => setQuestionKey(e.target.value)}
              placeholder="Question key (e.g. years_rust)"
              className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white read-only:opacity-75"
            />
            <input
              type="text"
              value={screeningAnswer}
              onChange={(e) => setScreeningAnswer(e.target.value)}
              placeholder="Answer"
              className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
            />
          </div>
          <label className="flex items-center gap-2 text-xs text-slate-200">
            <input
              type="checkbox"
              checked={persistToFacts}
              onChange={(e) => setPersistToFacts(e.target.checked)}
            />
            Also persist to container-local candidate_facts.json (unchecked = job-only PostgreSQL)
          </label>
          <button
            type="button"
            disabled={submitting || !questionKey.trim() || !screeningAnswer.trim()}
            onClick={() =>
              void runAction(
                () =>
                  supplyScreeningAnswer(jobId, {
                    question_key: job.missing_question ? questionKey : questionKey.trim(),
                    answer: screeningAnswer.trim(),
                    persist_to_facts: persistToFacts,
                  }).then(() => undefined),
                "Screening answer saved and moved to AWAITING_APPROVAL",
              )
            }
            className="rounded-lg bg-emerald-600 px-4 py-2 text-sm font-medium text-white hover:bg-emerald-500 disabled:opacity-40"
          >
            Submit Answer
          </button>
        </section>
      )}

      {(job.state === "CAPTCHA_PAUSED" || job.state === "SUBMIT_UNKNOWN") && (
        <section className="rounded-xl border border-amber-500/40 bg-amber-500/10 p-4 space-y-3">
          <h2 className="text-sm font-semibold text-amber-200">
            Manual Handoff &amp; Reconciliation ({job.state})
          </h2>
          <div className="grid gap-3 sm:grid-cols-2">
            <input
              type="text"
              value={confirmationId}
              onChange={(e) => setConfirmationId(e.target.value)}
              placeholder="Confirmation ID (if submitted)"
              className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
            />
            <input
              type="text"
              value={reconcileNotes}
              onChange={(e) => setReconcileNotes(e.target.value)}
              placeholder="Reconciliation notes"
              className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
            />
          </div>
          <div className="flex flex-wrap gap-2">
            {(["SUBMITTED", "CONFIRMED", "FAILED"] as const).map((target) => (
              <button
                key={target}
                type="button"
                disabled={submitting}
                onClick={() =>
                  void runAction(
                    () =>
                      reconcileLead(jobId, {
                        target_state: target,
                        confirmation_id: confirmationId.trim() || null,
                        notes: reconcileNotes.trim() || null,
                      }).then(() => undefined),
                    `Lead reconciled to ${target}`,
                  )
                }
                className="rounded-lg border border-slate-600 bg-slate-800 px-3 py-1.5 text-xs font-medium text-white hover:bg-slate-700"
              >
                Reconcile &rarr; {target}
              </button>
            ))}
          </div>
        </section>
      )}

      <section className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800 pb-3">
          <div className="flex gap-2">
            <button
              type="button"
              onClick={() => setActiveTab("diff")}
              className={`rounded-lg px-3 py-1.5 text-sm font-medium ${
                activeTab === "diff"
                  ? "bg-emerald-600 text-white"
                  : "border border-slate-700 bg-slate-900 text-slate-300 hover:bg-slate-800"
              }`}
            >
              Per-Bullet Tailored Diff ({diffs.length})
            </button>
            <button
              type="button"
              onClick={() => setActiveTab("base")}
              className={`rounded-lg px-3 py-1.5 text-sm font-medium ${
                activeTab === "base"
                  ? "bg-emerald-600 text-white"
                  : "border border-slate-700 bg-slate-900 text-slate-300 hover:bg-slate-800"
              }`}
            >
              Base Resume Used
            </button>
            <button
              type="button"
              onClick={() => setActiveTab("pdf")}
              className={`rounded-lg px-3 py-1.5 text-sm font-medium ${
                activeTab === "pdf"
                  ? "bg-emerald-600 text-white"
                  : "border border-slate-700 bg-slate-900 text-slate-300 hover:bg-slate-800"
              }`}
            >
              Rendered Tailored PDF
            </button>
          </div>
          {pdf_page_count !== null && (
            <a
              href={getLeadPdfUrl(jobId)}
              target="_blank"
              rel="noreferrer"
              className="text-xs text-emerald-300 hover:underline"
            >
              Open PDF in New Tab &nearr;
            </a>
          )}
        </div>

        {activeTab === "base" && (
          <div className="rounded-xl border border-slate-800 bg-slate-900/50 p-4 space-y-4">
            {!matched_profile_snapshot ? (
              <p className="text-sm text-slate-400">
                No frozen profile snapshot recorded yet (using{" "}
                <code className="font-mono">seed/master_resume.json</code>).
              </p>
            ) : (
              <>
                <div>
                  <h3 className="text-base font-semibold text-white">
                    {matched_profile_snapshot.profile.full_name} —{" "}
                    {matched_profile_snapshot.profile.headline}
                  </h3>
                  <p className="text-xs text-slate-400">
                    Skills: {matched_profile_snapshot.skills.join(", ")}
                  </p>
                </div>
                <div className="space-y-3">
                  {matched_profile_snapshot.roles.map((role) => (
                    <div
                      key={role.role_id}
                      className="rounded-lg border border-slate-800 bg-slate-950/60 p-3 space-y-1.5"
                    >
                      <div className="text-sm font-semibold text-slate-200">
                        {role.title} @ {role.company}
                      </div>
                      <ul className="list-disc pl-5 text-xs text-slate-300 space-y-1">
                        {role.bullets.map((b) => (
                          <li key={b.bullet_id}>
                            <span className="font-mono text-slate-500 mr-1.5">[{b.bullet_id}]</span>
                            {b.text}
                          </li>
                        ))}
                      </ul>
                    </div>
                  ))}
                </div>
              </>
            )}
          </div>
        )}

        {activeTab === "pdf" && (
          <div className="rounded-xl border border-slate-800 bg-slate-900/50 p-4">
            {pdf_page_count === null ? (
              <p className="text-sm text-slate-400">No rendered PDF available for this lead yet.</p>
            ) : (
              <iframe
                title="Tailored Resume PDF Preview"
                src={getLeadPdfUrl(jobId)}
                className="h-[720px] w-full rounded-lg border border-slate-800 bg-slate-950"
              />
            )}
          </div>
        )}

        {activeTab === "diff" && (
          <>
            {diffs.length === 0 ? (
          <div className="rounded-xl border border-slate-800 bg-slate-900/40 p-6 text-sm text-slate-400">
            No tailored bullet diffs recorded for this lead yet.
          </div>
        ) : (
          diffs.map((diff) => {
            const audit = auditMap.get(diff.bullet_id);
            const currentText = editedBullets[diff.bullet_id] ?? diff.tailored_text;
            const isEdited =
              editedBullets[diff.bullet_id] !== undefined &&
              editedBullets[diff.bullet_id] !== diff.tailored_text;

            return (
              <div
                key={diff.bullet_id}
                className="rounded-xl border border-slate-800 bg-slate-900/50 p-4 space-y-3"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2 text-xs">
                    <span className="font-mono text-slate-300">{diff.bullet_id}</span>
                    <span
                      className={`rounded-full border px-2 py-0.5 font-medium ${verdictBadgeClass(
                        diff.entailment_verdict,
                      )}`}
                    >
                      {diff.entailment_verdict}
                    </span>
                    <span className="rounded border border-slate-700 bg-slate-950 px-2 py-0.5 text-slate-300">
                      Numeric: {audit?.numeric_check_passed ? "PASS" : "FAIL"}
                    </span>
                    <span className="text-slate-400">
                      Relevance: {(diff.relevance_score * 100).toFixed(0)}%
                    </span>
                  </div>
                  <div className="flex gap-2">
                    <button
                      type="button"
                      onClick={() =>
                        setEditedBullets((prev) => ({
                          ...prev,
                          [diff.bullet_id]: diff.original_text,
                        }))
                      }
                      className="rounded border border-slate-700 bg-slate-800 px-2.5 py-1 text-xs text-slate-300 hover:bg-slate-700"
                    >
                      Revert to Master
                    </button>
                    {isEdited && (
                      <button
                        type="button"
                        onClick={() =>
                          setEditedBullets((prev) => {
                            const next = { ...prev };
                            delete next[diff.bullet_id];
                            return next;
                          })
                        }
                        className="rounded border border-slate-700 bg-slate-950 px-2.5 py-1 text-xs text-slate-400 hover:text-white"
                      >
                        Reset Edit
                      </button>
                    )}
                  </div>
                </div>

                <div className="grid gap-4 md:grid-cols-2">
                  <div>
                    <div className="mb-1 text-xs font-medium uppercase tracking-wider text-slate-400">
                      Original Master Bullet
                    </div>
                    <div className="rounded-lg border border-slate-800 bg-slate-950 p-3 text-sm text-slate-300">
                      {diff.original_text}
                    </div>
                  </div>
                  <div>
                    <div className="mb-1 text-xs font-medium uppercase tracking-wider text-emerald-400">
                      Tailored / Editable Bullet
                    </div>
                    <textarea
                      rows={3}
                      value={currentText}
                      onChange={(e) =>
                        setEditedBullets((prev) => ({
                          ...prev,
                          [diff.bullet_id]: e.target.value,
                        }))
                      }
                      className="w-full rounded-lg border border-slate-700 bg-slate-950 p-3 text-sm text-white focus:border-emerald-500 focus:outline-none"
                    />
                  </div>
                </div>
              </div>
            );
          })
        )}
          </>
        )}
      </section>

      <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <label className="flex items-center gap-2 text-sm text-slate-200">
            <input
              type="checkbox"
              checked={approveSensitive}
              onChange={(e) => setApproveSensitive(e.target.checked)}
            />
            Approve sensitive fields (compensation, visa sponsorship, notice period, relocation)
          </label>
          {dwellSeconds < 10 && (
            <span className="text-xs text-amber-300">
              Review dwell time &lt; 10s (rubber-stamping check)
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-3">
          {job.state === "AWAITING_APPROVAL" && (
            <button
              type="button"
              disabled={submitting}
              onClick={() =>
                void runAction(
                  () =>
                    approveLead(jobId, {
                      edited_bullets:
                        Object.keys(editedBullets).length > 0 ? editedBullets : undefined,
                      approve_sensitive_fields: approveSensitive,
                      dwell_seconds: Math.max(1, dwellSeconds),
                    }).then(() => undefined),
                  "Lead approved and queued for execution",
                )
              }
              className="rounded-lg bg-emerald-600 px-5 py-2 text-sm font-semibold text-white hover:bg-emerald-500 disabled:opacity-40"
            >
              Approve &amp; Queue Execution
            </button>
          )}

          <div className="flex flex-1 items-center gap-2">
            <input
              type="text"
              value={rejectReason}
              onChange={(e) => setRejectReason(e.target.value)}
              placeholder="Rejection reason..."
              className="min-w-48 flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
            />
            <button
              type="button"
              disabled={submitting || !rejectReason.trim()}
              onClick={() =>
                void runAction(
                  () => rejectLead(jobId, rejectReason.trim()).then(() => undefined),
                  "Lead rejected",
                )
              }
              className="rounded-lg bg-rose-600 px-4 py-2 text-sm font-medium text-white hover:bg-rose-500 disabled:opacity-40"
            >
              Reject
            </button>
          </div>
        </div>
      </section>
    </div>
  );
}
