"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  deleteResume,
  fetchResumeDetail,
  fetchResumes,
  regenerateResumeKeywords,
  replaceResume,
  updateResume,
  uploadResume,
} from "@/lib/api";
import type { MasterResume, ResumeProfileDetail, ResumeProfileSummary } from "@/lib/types";

export default function ResumesPage() {
  const [profiles, setProfiles] = useState<ResumeProfileSummary[]>([]);
  const [maxProfiles, setMaxProfiles] = useState(5);
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  // Upload form state
  const [uploadName, setUploadName] = useState("");
  const [uploadFile, setUploadFile] = useState<File | null>(null);
  const uploadFileInputRef = useRef<HTMLInputElement | null>(null);
  const [uploadKeywords, setUploadKeywords] = useState("");
  const [autoGenerateKeywords, setAutoGenerateKeywords] = useState(true);

  // Per-profile keyword input
  const [keywordDrafts, setKeywordDrafts] = useState<Record<string, string>>({});

  // Expanded bullet editor
  const [editingDetail, setEditingDetail] = useState<ResumeProfileDetail | null>(null);
  const [bulletDrafts, setBulletDrafts] = useState<Record<string, string>>({});

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetchResumes();
      setProfiles(res.items);
      setMaxProfiles(res.max_profiles);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load resume profiles");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const unconfirmedCount = profiles.filter((p) => !p.is_confirmed).length;
  const slotsFull = profiles.length >= maxProfiles;

  async function handleUpload(e: React.FormEvent) {
    e.preventDefault();
    if (!uploadFile) {
      uploadFileInputRef.current?.click();
      return;
    }
    if (!uploadName.trim()) return;
    setSubmitting(true);
    setError(null);
    setStatusMessage(null);
    try {
      const fd = new FormData();
      fd.append("file", uploadFile);
      fd.append("name", uploadName.trim());
      fd.append("keywords", uploadKeywords);
      fd.append("auto_generate_keywords", String(autoGenerateKeywords));
      const detail = await uploadResume(fd);
      setUploadName("");
      setUploadFile(null);
      if (uploadFileInputRef.current) {
        uploadFileInputRef.current.value = "";
      }
      setUploadKeywords("");
      setStatusMessage(`Uploaded '${detail.profile.name}' (v${detail.profile.version}).`);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Upload failed");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleReplace(profileId: string, file: File | null) {
    if (submitting || !file) return;
    setSubmitting(true);
    setError(null);
    setStatusMessage(null);
    try {
      const fd = new FormData();
      fd.append("file", file);
      fd.append("auto_generate_keywords", "true");
      const detail = await replaceResume(profileId, fd);
      setStatusMessage(
        `Replaced '${detail.profile.name}' in-place (now v${detail.profile.version}).`,
      );
      if (editingDetail?.profile.profile_id === profileId) {
        setEditingDetail(detail);
        const drafts: Record<string, string> = {};
        for (const role of detail.profile.resume_json.roles) {
          for (const bullet of role.bullets) {
            drafts[bullet.bullet_id] = bullet.text;
          }
        }
        setBulletDrafts(drafts);
      }
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Replace failed");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleAddKeyword(profile: ResumeProfileSummary) {
    const raw = (keywordDrafts[profile.profile_id] ?? "").trim().toLowerCase();
    if (!raw) return;
    const next = Array.from(new Set([...profile.keywords, raw]));
    setSubmitting(true);
    setError(null);
    try {
      await updateResume(profile.profile_id, { keywords: next });
      setKeywordDrafts((prev) => ({ ...prev, [profile.profile_id]: "" }));
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to add keyword");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleRemoveKeyword(profile: ResumeProfileSummary, kw: string) {
    if (submitting) return;
    const next = profile.keywords.filter((item) => item !== kw);
    setSubmitting(true);
    setError(null);
    try {
      await updateResume(profile.profile_id, { keywords: next });
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to remove keyword");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleRegenerateKeywords(profileId: string) {
    setSubmitting(true);
    setError(null);
    setStatusMessage(null);
    try {
      const updated = await regenerateResumeKeywords(profileId, { auto_generate: true });
      setStatusMessage(`Regenerated ${updated.keywords.length} entailed keywords.`);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Keyword regeneration failed");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleToggleConfirm(profile: ResumeProfileSummary, confirm: boolean) {
    setSubmitting(true);
    setError(null);
    try {
      await updateResume(profile.profile_id, { is_confirmed: confirm });
      setStatusMessage(
        confirm ? `Confirmed '${profile.name}' as ground truth.` : `Unconfirmed '${profile.name}'.`,
      );
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update confirmation");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleToggleActive(profile: ResumeProfileSummary) {
    setSubmitting(true);
    setError(null);
    try {
      await updateResume(profile.profile_id, { is_active: !profile.is_active });
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to toggle active state");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleDelete(profile: ResumeProfileSummary) {
    setSubmitting(true);
    setError(null);
    setStatusMessage(null);
    try {
      const res = await deleteResume(profile.profile_id);
      setStatusMessage(
        `Profile '${profile.name}' ${res.action === "archived" ? "archived (referenced by jobs)" : "deleted"}.`,
      );
      if (editingDetail?.profile.profile_id === profile.profile_id) {
        setEditingDetail(null);
      }
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Delete failed");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleOpenEditor(profileId: string) {
    setSubmitting(true);
    setError(null);
    try {
      const detail = await fetchResumeDetail(profileId);
      setEditingDetail(detail);
      const drafts: Record<string, string> = {};
      for (const role of detail.profile.resume_json.roles) {
        for (const bullet of role.bullets) {
          drafts[bullet.bullet_id] = bullet.text;
        }
      }
      setBulletDrafts(drafts);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load profile bullets");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleSaveBullets() {
    if (!editingDetail) return;
    const base = editingDetail.profile.resume_json;
    const updatedResume: MasterResume = {
      ...base,
      roles: base.roles.map((role) => ({
        ...role,
        bullets: role.bullets.map((b) => ({
          ...b,
          text: (bulletDrafts[b.bullet_id] ?? b.text).trim() || b.text,
        })),
      })),
    };
    setSubmitting(true);
    setError(null);
    setStatusMessage(null);
    try {
      const saved = await updateResume(editingDetail.profile.profile_id, {
        resume_json: updatedResume,
      });
      setEditingDetail(saved);
      setStatusMessage(`Saved bullet edits for '${saved.profile.name}' (v${saved.profile.version}).`);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save bullet edits");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="mx-auto max-w-7xl space-y-6 px-4 py-8 sm:px-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-foreground">
            Resume Profiles
          </h1>
          <p className="mt-1 text-sm text-muted">
            Manage up to {maxProfiles} base resumes tailored for different roles.
          </p>
        </div>
        <span className="rounded-full border border-border bg-surface px-3 py-1 font-mono text-xs text-muted">
          {profiles.length} / {maxProfiles} profiles used
        </span>
      </div>

      {unconfirmedCount > 0 && (
        <div className="rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-sm text-amber-200">
          <strong>Unconfirmed profiles ({unconfirmedCount}):</strong> Unconfirmed profiles are not
          used for production routing; <code className="font-mono">seed/master_resume.json</code>{" "}
          fallback remains active until you review bullets and click{" "}
          <strong>Confirm Ground Truth</strong>.
        </div>
      )}

      {profiles.length === 0 && !loading && (
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 px-4 py-3 text-sm text-slate-300">
          No custom resume profiles uploaded yet. Pipeline is currently using{" "}
          <code className="font-mono text-emerald-300">seed/master_resume.json</code> fallback.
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

      <section className="rounded-xl border border-border bg-surface p-5 shadow-xs">
        <h2 className="text-base font-semibold text-foreground">Upload Resume Profile</h2>
        <form onSubmit={(e) => void handleUpload(e)} className="mt-4 grid gap-4 md:grid-cols-2">
          <div>
            <label className="mb-1.5 block text-xs font-medium uppercase tracking-wider text-muted">
              Profile Name
            </label>
            <input
              type="text"
              required
              maxLength={120}
              value={uploadName}
              onChange={(e) => setUploadName(e.target.value)}
              placeholder="e.g. AI/ML Engineer"
              className="h-10 w-full rounded-lg border border-border-strong bg-background px-3 text-sm text-foreground placeholder:text-subtle focus-visible:border-accent focus-visible:outline-none"
            />
          </div>

          <div>
            <label className="mb-1.5 block text-xs font-medium uppercase tracking-wider text-muted">
              Resume File (.pdf, .docx, .txt, .json &le; 5 MB)
            </label>
            <input
              ref={uploadFileInputRef}
              type="file"
              accept=".pdf,.docx,.txt,.json"
              onChange={(e) => setUploadFile(e.target.files?.[0] ?? null)}
              className="sr-only"
            />
            <button
              type="button"
              onClick={() => uploadFileInputRef.current?.click()}
              className="flex h-10 w-full items-center rounded-lg border border-border-strong bg-background px-3 text-left text-sm transition-colors hover:border-accent focus-visible:border-accent focus-visible:outline-none cursor-pointer"
            >
              <span className={uploadFile ? "truncate text-foreground" : "text-subtle"}>
                {uploadFile ? uploadFile.name : "No file chosen"}
              </span>
            </button>
          </div>

          <div>
            <label className="mb-1.5 block text-xs font-medium uppercase tracking-wider text-muted">
              Manual Keywords (comma-separated, optional)
            </label>
            <input
              type="text"
              value={uploadKeywords}
              onChange={(e) => setUploadKeywords(e.target.value)}
              placeholder="pytorch, rag, fastapi, kubernetes"
              className="h-10 w-full rounded-lg border border-border-strong bg-background px-3 text-sm text-foreground placeholder:text-subtle focus-visible:border-accent focus-visible:outline-none"
            />
          </div>

          <div className="flex flex-wrap items-end justify-between gap-4">
            <label className="flex items-center gap-2 text-sm text-muted">
              <input
                type="checkbox"
                checked={autoGenerateKeywords}
                onChange={(e) => setAutoGenerateKeywords(e.target.checked)}
                className="h-4 w-4 rounded border-border-strong accent-emerald-600"
              />
              Auto-generate keywords
            </label>

            <button
              type="submit"
              disabled={submitting || slotsFull}
              className="h-10 rounded-lg bg-accent px-4 text-sm font-semibold text-accent-foreground shadow-sm transition hover:bg-accent-hover disabled:cursor-not-allowed disabled:opacity-50 cursor-pointer"
            >
              {slotsFull ? "5 / 5 Slots Full" : submitting ? "Uploading..." : "Upload Profile"}
            </button>
          </div>
        </form>
      </section>

      {loading ? (
        <div className="py-8 text-center text-sm text-slate-400">Loading resume profiles...</div>
      ) : (
        <div className="space-y-4">
          {profiles.map((profile) => (
            <section
              key={profile.profile_id}
              className="rounded-xl border border-slate-800 bg-slate-900/50 p-5 space-y-4"
            >
              <div className="flex flex-wrap items-start justify-between gap-4">
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <h3 className="text-lg font-semibold text-white">{profile.name}</h3>
                    <span className="rounded bg-slate-800 px-2 py-0.5 font-mono text-xs text-slate-300">
                      v{profile.version}
                    </span>
                    <span
                      className={`rounded-full border px-2.5 py-0.5 text-xs font-medium ${
                        profile.is_confirmed
                          ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                          : "border-amber-500/40 bg-amber-500/15 text-amber-300"
                      }`}
                    >
                      {profile.is_confirmed ? "Confirmed Ground Truth" : "Needs Confirmation"}
                    </span>
                    <span
                      className={`rounded-full border px-2.5 py-0.5 text-xs font-medium ${
                        profile.is_active
                          ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
                          : "border-slate-700 bg-slate-800 text-slate-400"
                      }`}
                    >
                      {profile.is_active ? "Active" : "Paused"}
                    </span>
                  </div>
                  <p className="mt-1 text-xs text-slate-400">
                    {profile.role_count} roles · {profile.bullet_count} bullets · Embeddings:{" "}
                    {profile.has_embedding_1536 ? "1536d " : ""}
                    {profile.has_embedding_768 ? "768d" : ""}
                    {!profile.has_embedding_1536 && !profile.has_embedding_768 ? "pending" : ""}
                  </p>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  {!profile.is_confirmed && (
                    <button
                      type="button"
                      disabled={submitting}
                      onClick={() => void handleToggleConfirm(profile, true)}
                      className="rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500"
                    >
                      Confirm Ground Truth
                    </button>
                  )}
                  <button
                    type="button"
                    disabled={submitting}
                    onClick={() => void handleToggleActive(profile)}
                    className="rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-xs text-slate-200 hover:bg-slate-700"
                  >
                    {profile.is_active ? "Pause" : "Activate"}
                  </button>
                  <button
                    type="button"
                    disabled={submitting}
                    onClick={() => void handleOpenEditor(profile.profile_id)}
                    className="rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-xs text-slate-200 hover:bg-slate-700"
                  >
                    Review Bullets
                  </button>
                  <label
                    className={`rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-xs text-slate-200 ${
                      submitting ? "cursor-not-allowed opacity-50" : "cursor-pointer hover:bg-slate-700"
                    }`}
                  >
                    Replace Resume
                    <input
                      type="file"
                      disabled={submitting}
                      accept=".pdf,.docx,.txt,.json"
                      className="hidden"
                      onChange={(e) => {
                        const chosen = e.target.files?.[0] ?? null;
                        e.target.value = "";
                        void handleReplace(profile.profile_id, chosen);
                      }}
                    />
                  </label>
                  <button
                    type="button"
                    disabled={submitting}
                    onClick={() => void handleDelete(profile)}
                    className="rounded-lg border border-rose-500/40 bg-rose-500/15 px-3 py-1.5 text-xs font-medium text-rose-300 hover:bg-rose-500/25"
                  >
                    Delete
                  </button>
                </div>
              </div>

              {profile.warnings.length > 0 && (
                <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-200 space-y-1">
                  {profile.warnings.map((w, idx) => (
                    <div key={idx}>Warning: {w}</div>
                  ))}
                </div>
              )}

              <div className="space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-xs font-medium uppercase tracking-wider text-slate-400">
                    Keywords ({profile.keywords.length})
                  </span>
                  <button
                    type="button"
                    disabled={submitting}
                    onClick={() => void handleRegenerateKeywords(profile.profile_id)}
                    className="rounded border border-slate-700 bg-slate-800 px-2.5 py-1 text-xs text-emerald-300 hover:bg-slate-700"
                  >
                    Auto-generate keywords
                  </button>
                </div>

                <div className="flex flex-wrap gap-1.5">
                  {profile.keywords.map((kw) => (
                    <span
                      key={kw}
                      className="inline-flex items-center gap-1 rounded border border-slate-700 bg-slate-950 px-2 py-0.5 text-xs text-slate-200"
                    >
                      {kw}
                      <button
                        type="button"
                        disabled={submitting}
                        onClick={() => void handleRemoveKeyword(profile, kw)}
                        className="text-slate-400 hover:text-rose-300 disabled:cursor-not-allowed disabled:opacity-50"
                        aria-label={`Remove ${kw}`}
                      >
                        &times;
                      </button>
                    </span>
                  ))}
                </div>

                <div className="flex gap-2 pt-1">
                  <input
                    type="text"
                    value={keywordDrafts[profile.profile_id] ?? ""}
                    onChange={(e) =>
                      setKeywordDrafts((prev) => ({
                        ...prev,
                        [profile.profile_id]: e.target.value,
                      }))
                    }
                    placeholder="Add keyword..."
                    className="w-56 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1 text-xs text-white"
                  />
                  <button
                    type="button"
                    disabled={submitting}
                    onClick={() => void handleAddKeyword(profile)}
                    className="rounded-lg border border-slate-700 bg-slate-800 px-3 py-1 text-xs text-slate-200 hover:bg-slate-700"
                  >
                    Add
                  </button>
                </div>
              </div>
            </section>
          ))}
        </div>
      )}

      {editingDetail && (
        <section className="rounded-xl border border-emerald-500/30 bg-slate-900/70 p-5 space-y-4">
          <div className="flex items-center justify-between">
            <div>
              <h2 className="text-lg font-semibold text-white">
                Review Parsed Bullets: {editingDetail.profile.name}
              </h2>
              <p className="text-xs text-slate-400">
                Verify parsed bullets and metrics before confirming ground truth.
              </p>
            </div>
            <button
              type="button"
              onClick={() => setEditingDetail(null)}
              className="rounded-lg border border-slate-700 bg-slate-800 px-3 py-1 text-xs text-slate-300"
            >
              Close
            </button>
          </div>

          {editingDetail.warnings.length > 0 && (
            <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-200">
              {editingDetail.warnings.join(" ")}
            </div>
          )}

          <div className="space-y-4">
            {editingDetail.profile.resume_json.roles.map((role) => (
              <div
                key={role.role_id}
                className="rounded-lg border border-slate-800 bg-slate-950/60 p-4 space-y-3"
              >
                <div className="text-sm font-semibold text-white">
                  {role.title} @ {role.company}{" "}
                  <span className="font-mono text-xs font-normal text-slate-400">
                    ({role.start_date} – {role.end_date ?? "Present"})
                  </span>
                </div>
                {role.bullets.map((bullet) => (
                  <div key={bullet.bullet_id} className="space-y-1">
                    <div className="font-mono text-xs text-slate-400">{bullet.bullet_id}</div>
                    <textarea
                      rows={2}
                      value={bulletDrafts[bullet.bullet_id] ?? bullet.text}
                      onChange={(e) =>
                        setBulletDrafts((prev) => ({
                          ...prev,
                          [bullet.bullet_id]: e.target.value,
                        }))
                      }
                      className="w-full rounded-lg border border-slate-700 bg-slate-950 p-2 text-sm text-slate-100"
                    />
                  </div>
                ))}
              </div>
            ))}
          </div>

          <div className="flex justify-end gap-3">
            <button
              type="button"
              disabled={submitting}
              onClick={() => void handleSaveBullets()}
              className="rounded-lg bg-emerald-600 px-4 py-2 text-sm font-semibold text-white hover:bg-emerald-500"
            >
              Save Bullet Edits
            </button>
          </div>
        </section>
      )}
    </div>
  );
}
