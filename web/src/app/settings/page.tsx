"use client";

import { useCallback, useEffect, useState } from "react";

type Provider = "openai" | "anthropic" | "gemini";
type TabKey = "profile" | "keys" | "models" | "billing";

interface ApiKeyMeta {
  provider: Provider;
  label: string;
  masked_preview: string;
  is_active: boolean;
  validation_status: "unverified" | "valid" | "invalid";
  last_validation_error?: string | null;
}

interface MeProfile {
  country: string | null;
  preferred_currency: string;
  plan: "free" | "flexible" | "managed";
  timezone: string;
  working_hours: string;
  min_timezone_overlap_hours: number;
  tailor_model: string | null;
  nli_judge_model: string | null;
  embedding_model: string;
  monthly_app_quota: number | null;
  daily_playwright_limit: number;
}

const PROVIDERS: ReadonlyArray<{ id: Provider; title: string; placeholder: string }> = [
  { id: "openai", title: "OpenAI (OPENAI_API_KEY)", placeholder: "sk-proj-..." },
  { id: "anthropic", title: "Anthropic (ANTHROPIC_API_KEY)", placeholder: "sk-ant-..." },
  { id: "gemini", title: "Google Gemini (GEMINI_API_KEY)", placeholder: "AIza..." },
];

export default function SettingsPage() {
  const [tab, setTab] = useState<TabKey>("keys");
  const [profile, setProfile] = useState<MeProfile | null>(null);
  const [keys, setKeys] = useState<Record<string, ApiKeyMeta>>({});
  const [draftKeys, setDraftKeys] = useState<Record<Provider, string>>({
    openai: "",
    anthropic: "",
    gemini: "",
  });
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pendingProviders, setPendingProviders] = useState<Record<string, boolean>>({});

  const loadData = useCallback(async () => {
    try {
      const [meRes, keysRes] = await Promise.all([
        fetch("/api/v1/me"),
        fetch("/api/v1/api-keys"),
      ]);
      const failed: string[] = [];
      if (meRes.ok) {
        setProfile(await meRes.json());
      } else {
        failed.push(`profile (${meRes.status})`);
      }
      if (keysRes.ok) {
        const list: ApiKeyMeta[] = await keysRes.json();
        const mapped: Record<string, ApiKeyMeta> = {};
        for (const item of list) {
          mapped[item.provider] = item;
        }
        setKeys(mapped);
      } else {
        failed.push(`API keys (${keysRes.status})`);
      }
      if (failed.length > 0) {
        setError(`Failed to load ${failed.join(" and ")}. Please retry.`);
      }
    } catch {
      setError("Failed to load account settings");
    }
  }, []);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  const activeProviders = Object.values(keys).filter((k) => k.is_active).length;
  const dualFamilyReady = activeProviders >= 2;

  async function saveKey(provider: Provider) {
    if (pendingProviders[provider]) return;
    const submittedValue = draftKeys[provider];
    setNotice(null);
    setError(null);
    setPendingProviders((prev) => ({ ...prev, [provider]: true }));
    try {
      const res = await fetch(`/api/v1/api-keys/${provider}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ api_key: submittedValue, is_active: true }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        setError(body.message || `Failed to save ${provider} key`);
        return;
      }
      setDraftKeys((prev) =>
        prev[provider] === submittedValue ? { ...prev, [provider]: "" } : prev,
      );
      setNotice(`${provider} key encrypted and stored (write-only).`);
      await loadData();
    } catch {
      setError(`Network error while saving ${provider} key`);
    } finally {
      setPendingProviders((prev) => ({ ...prev, [provider]: false }));
    }
  }

  async function verifyKey(provider: Provider) {
    if (pendingProviders[provider]) return;
    setNotice(null);
    setError(null);
    setPendingProviders((prev) => ({ ...prev, [provider]: true }));
    try {
      const res = await fetch(`/api/v1/api-keys/${provider}/verify`, { method: "POST" });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        setError(body.message || `Verification failed for ${provider}`);
        return;
      }
      await loadData();
      setNotice(`Verification completed for ${provider}.`);
    } catch {
      setError(`Network error while verifying ${provider} key`);
    } finally {
      setPendingProviders((prev) => ({ ...prev, [provider]: false }));
    }
  }

  async function deleteKey(provider: Provider) {
    if (pendingProviders[provider]) return;
    setNotice(null);
    setError(null);
    setPendingProviders((prev) => ({ ...prev, [provider]: true }));
    try {
      const res = await fetch(`/api/v1/api-keys/${provider}`, { method: "DELETE" });
      if (!res.ok) {
        setError(`Failed to delete ${provider} key`);
        return;
      }
      await loadData();
      setNotice(`Deleted ${provider} key from vault.`);
    } catch {
      setError(`Network error while deleting ${provider} key`);
    } finally {
      setPendingProviders((prev) => ({ ...prev, [provider]: false }));
    }
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-semibold text-white">Settings</h1>
        <p className="mt-1 text-sm text-slate-400">
          Manage your region, encrypted BYOK LLM keys, model selection, and billing plan.
        </p>
      </div>

      <div className="flex gap-2 border-b border-slate-800 pb-2 text-sm">
        {(
          [
            ["profile", "Profile & Region"],
            ["keys", "API Keys (BYOK)"],
            ["models", "Models & Budget"],
            ["billing", "Plan & Billing"],
          ] as ReadonlyArray<[TabKey, string]>
        ).map(([id, label]) => (
          <button
            key={id}
            onClick={() => setTab(id)}
            className={`rounded-lg px-3 py-1.5 font-medium ${
              tab === id
                ? "bg-emerald-500/20 text-emerald-300"
                : "text-slate-400 hover:bg-slate-800 hover:text-white"
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {notice && (
        <div className="rounded-lg border border-emerald-500/40 bg-emerald-500/10 px-4 py-2 text-xs text-emerald-300">
          {notice}
        </div>
      )}
      {error && (
        <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-4 py-2 text-xs text-rose-300">
          {error}
        </div>
      )}

      {tab === "keys" && (
        <div className="space-y-4">
          <div
            className={`rounded-xl border p-4 text-sm ${
              dualFamilyReady
                ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-200"
                : "border-amber-500/40 bg-amber-500/10 text-amber-200"
            }`}
          >
            {dualFamilyReady
              ? "ADR-002 Cross-Family Ready: You have keys configured for at least two distinct model families."
              : "ADR-002 Cross-Family Required (Flexible Tier): Add keys for at least two providers (OpenAI, Anthropic, or Gemini) to enable tailoring + NLI verification."}
          </div>

          <div className="grid gap-4 md:grid-cols-3">
            {PROVIDERS.map(({ id, title, placeholder }) => {
              const meta = keys[id];
              const statusLabel = meta ? meta.validation_status : "not set";
              return (
                <div
                  key={id}
                  className="flex flex-col justify-between rounded-xl border border-slate-800 bg-slate-900/60 p-4"
                >
                  <div>
                    <div className="flex items-center justify-between">
                      <h2 className="text-sm font-semibold text-white">{title}</h2>
                      <span
                        className={`rounded-full px-2 py-0.5 text-[11px] font-medium uppercase ${
                          meta?.validation_status === "valid"
                            ? "bg-emerald-500/20 text-emerald-300"
                            : meta?.validation_status === "invalid"
                              ? "bg-rose-500/20 text-rose-300"
                              : "bg-slate-800 text-slate-300"
                        }`}
                      >
                        {statusLabel}
                      </span>
                    </div>
                    {meta && (
                      <p className="mt-2 font-mono text-xs text-slate-400">
                        Stored: {meta.masked_preview}
                      </p>
                    )}
                    <input
                      type="password"
                      value={draftKeys[id]}
                      onChange={(e) =>
                        setDraftKeys((prev) => ({ ...prev, [id]: e.target.value }))
                      }
                      placeholder={placeholder}
                      className="mt-3 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-100"
                    />
                  </div>
                  <div className="mt-4 flex gap-2">
                    <button
                      type="button"
                      onClick={() => void saveKey(id)}
                      disabled={draftKeys[id].trim().length < 16}
                      className="flex-1 rounded-lg bg-emerald-500 px-3 py-1.5 text-xs font-semibold text-slate-950 disabled:opacity-40"
                    >
                      Save
                    </button>
                    {meta && (
                      <>
                        <button
                          type="button"
                          onClick={() => void verifyKey(id)}
                          className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-200 hover:bg-slate-800"
                        >
                          Verify
                        </button>
                        <button
                          type="button"
                          onClick={() => void deleteKey(id)}
                          className="rounded-lg border border-rose-500/40 px-3 py-1.5 text-xs text-rose-300 hover:bg-rose-500/10"
                        >
                          Delete
                        </button>
                      </>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
          <p className="text-xs text-slate-500">
            Keys are AES-256-GCM encrypted at rest and never returned in plaintext. Serper search
            and Resend email remain platform-managed.
          </p>
        </div>
      )}

      {tab === "profile" && profile && (
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-6 text-sm text-slate-300">
          <p>Country: {profile.country ?? "Not set"}</p>
          <p className="mt-1">Timezone: {profile.timezone}</p>
          <p className="mt-1">Working Hours: {profile.working_hours}</p>
          <p className="mt-1">Minimum Overlap: {profile.min_timezone_overlap_hours}h</p>
        </div>
      )}

      {tab === "models" && profile && (
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-6 text-sm text-slate-300">
          <p>
            Pinned Embedding Model:{" "}
            <span className="rounded bg-slate-800 px-2 py-0.5 font-mono text-xs text-emerald-300">
              {profile.embedding_model} (1536 dims)
            </span>
          </p>
          <p className="mt-2">Tailor Model: {profile.tailor_model ?? "Default (openai/gpt-4o-mini)"}</p>
          <p className="mt-1">
            NLI Judge Model: {profile.nli_judge_model ?? "Default (anthropic/claude-3-5-haiku-latest)"}
          </p>
        </div>
      )}

      {tab === "billing" && profile && (
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-6 text-sm text-slate-300">
          <p>
            Current Plan:{" "}
            <span className="font-semibold uppercase text-emerald-400">{profile.plan}</span>
          </p>
          <p className="mt-1">Preferred Currency: {profile.preferred_currency}</p>
          <p className="mt-1">Daily Playwright Limit: {profile.daily_playwright_limit}/day</p>
          <p className="mt-1">
            App Quota: {profile.monthly_app_quota ?? "Unlimited (BYOK)"}
          </p>
        </div>
      )}
    </div>
  );
}
