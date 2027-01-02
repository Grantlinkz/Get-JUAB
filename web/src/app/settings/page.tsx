"use client";

import { motion } from "framer-motion";
import { useCallback, useEffect, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { PageTransition } from "@/components/ui/motion";
import { cn } from "@/lib/utils";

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
  { id: "openai", title: "OpenAI", placeholder: "sk-proj-..." },
  { id: "anthropic", title: "Anthropic", placeholder: "sk-ant-..." },
  { id: "gemini", title: "Google Gemini", placeholder: "AIza..." },
];

export default function SettingsPage() {
  const [tab, setTab] = useState<TabKey>("profile");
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

  const isFlexibleTier = profile?.plan === "flexible";

  const loadData = useCallback(async () => {
    try {
      const meRes = await fetch("/api/v1/me");
      let loadedProfile: MeProfile | null = null;
      const failed: string[] = [];

      if (meRes.ok) {
        loadedProfile = await meRes.json();
        setProfile(loadedProfile);
      } else {
        failed.push(`profile (${meRes.status})`);
      }

      if (loadedProfile?.plan === "flexible") {
        const keysRes = await fetch("/api/v1/api-keys");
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
      } else {
        setKeys({});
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

  // If user is not on flexible tier, ensure they can never stay on the keys tab
  useEffect(() => {
    if (!isFlexibleTier && tab === "keys") {
      setTab("profile");
    }
  }, [isFlexibleTier, tab]);

  const activeProviders = Object.values(keys).filter((k) => k.is_active).length;
  const dualFamilyReady = activeProviders >= 2;

  const visibleTabs: Array<readonly [TabKey, string]> = [
    ["profile", "Profile & Region"] as const,
    ...(isFlexibleTier ? [["keys", "API Keys (BYOK)"] as const] : []),
    ["models", "Models & Budget"] as const,
    ["billing", "Plan & Billing"] as const,
  ];

  async function saveKey(provider: Provider) {
    if (!isFlexibleTier || pendingProviders[provider]) return;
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
      setNotice(`${provider} key saved.`);
      await loadData();
    } catch {
      setError(`Network error while saving ${provider} key`);
    } finally {
      setPendingProviders((prev) => ({ ...prev, [provider]: false }));
    }
  }

  async function verifyKey(provider: Provider) {
    if (!isFlexibleTier || pendingProviders[provider]) return;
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
    if (!isFlexibleTier || pendingProviders[provider]) return;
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
      setNotice(`Removed ${provider} key.`);
    } catch {
      setError(`Network error while deleting ${provider} key`);
    } finally {
      setPendingProviders((prev) => ({ ...prev, [provider]: false }));
    }
  }

  return (
    <PageTransition className="mx-auto max-w-7xl space-y-6 px-4 py-8 sm:px-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight text-foreground">Settings</h1>
        <p className="mt-1 text-sm text-muted">
          Manage your region, preferences, and plan.
        </p>
      </div>

      <div className="flex flex-wrap gap-1 border-b border-border pb-2 text-sm">
        {visibleTabs.map(([id, label]) => {
          const isActive = tab === id;
          return (
            <button
              key={id}
              type="button"
              onClick={() => setTab(id)}
              className={cn(
                "relative rounded-lg px-3 py-1.5 font-medium transition-colors cursor-pointer",
                isActive ? "text-accent" : "text-muted hover:text-foreground",
              )}
            >
              {isActive && (
                <motion.span
                  layoutId="settings-tab-pill"
                  transition={{ type: "spring", stiffness: 420, damping: 34 }}
                  className="absolute inset-0 -z-10 rounded-lg border border-accent-border/60 bg-accent-soft"
                />
              )}
              {label}
            </button>
          );
        })}
      </div>

      {notice && (
        <div className="rounded-xl border border-accent-border bg-accent-soft px-4 py-2.5 text-xs font-medium text-accent">
          {notice}
        </div>
      )}
      {error && (
        <div className="rounded-xl border border-danger-border bg-danger-soft px-4 py-2.5 text-xs font-medium text-danger">
          {error}
        </div>
      )}

      {tab === "keys" && isFlexibleTier && (
        <div className="space-y-4">
          <div
            className={cn(
              "rounded-xl border p-4 text-sm",
              dualFamilyReady
                ? "border-accent-border bg-accent-soft text-accent"
                : "border-warning-border bg-warning-soft text-warning",
            )}
          >
            {dualFamilyReady
              ? "Ready: You have keys configured for at least two providers."
              : "Add keys for at least two providers (OpenAI, Anthropic, or Gemini) to enable resume tailoring and quality checks."}
          </div>

          <div className="grid gap-4 md:grid-cols-3">
            {PROVIDERS.map(({ id, title, placeholder }) => {
              const meta = keys[id];
              const statusLabel = meta ? meta.validation_status : "Not set";
              const variant =
                meta?.validation_status === "valid"
                  ? "success"
                  : meta?.validation_status === "invalid"
                    ? "danger"
                    : "neutral";
              return (
                <Card key={id} className="flex flex-col justify-between p-5">
                  <div>
                    <div className="flex items-center justify-between gap-2">
                      <h2 className="text-sm font-semibold text-foreground">{title}</h2>
                      <Badge variant={variant} className="uppercase text-[10px]">
                        {statusLabel}
                      </Badge>
                    </div>
                    {meta && (
                      <p className="mt-2 font-mono text-xs text-muted">
                        Saved: {meta.masked_preview}
                      </p>
                    )}
                    <Input
                      type="password"
                      value={draftKeys[id]}
                      onChange={(e) =>
                        setDraftKeys((prev) => ({ ...prev, [id]: e.target.value }))
                      }
                      placeholder={placeholder}
                      className="mt-3 text-xs"
                    />
                  </div>
                  <div className="mt-4 flex gap-2">
                    <Button
                      type="button"
                      size="sm"
                      onClick={() => void saveKey(id)}
                      disabled={draftKeys[id].trim().length < 16 || pendingProviders[id]}
                      className="flex-1"
                    >
                      Save
                    </Button>
                    {meta && (
                      <>
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          onClick={() => void verifyKey(id)}
                          disabled={pendingProviders[id]}
                        >
                          Verify
                        </Button>
                        <Button
                          type="button"
                          variant="destructive"
                          size="sm"
                          onClick={() => void deleteKey(id)}
                          disabled={pendingProviders[id]}
                        >
                          Delete
                        </Button>
                      </>
                    )}
                  </div>
                </Card>
              );
            })}
          </div>
        </div>
      )}

      {tab === "profile" && (
        <Card className="space-y-3 p-6 text-sm text-foreground">
          {profile ? (
            <>
              <div className="flex justify-between border-b border-border pb-2.5">
                <span className="text-muted">Country</span>
                <span className="font-medium">{profile.country ?? "Not set"}</span>
              </div>
              <div className="flex justify-between border-b border-border pb-2.5">
                <span className="text-muted">Timezone</span>
                <span className="font-mono text-xs">{profile.timezone}</span>
              </div>
              <div className="flex justify-between border-b border-border pb-2.5">
                <span className="text-muted">Working hours</span>
                <span className="font-mono text-xs">{profile.working_hours}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted">Minimum schedule overlap</span>
                <span className="font-mono text-xs">{profile.min_timezone_overlap_hours}h</span>
              </div>
            </>
          ) : (
            <p className="text-muted">Profile details will appear once connected.</p>
          )}
        </Card>
      )}

      {tab === "models" && (
        <Card className="space-y-3 p-6 text-sm text-foreground">
          {profile ? (
            <>
              <div className="flex items-center justify-between border-b border-border pb-2.5">
                <span className="text-muted">Matching model</span>
                <span className="rounded bg-surface-elevated px-2 py-0.5 font-mono text-xs text-accent">
                  {profile.embedding_model}
                </span>
              </div>
              <div className="flex justify-between border-b border-border pb-2.5">
                <span className="text-muted">Writing model</span>
                <span className="font-mono text-xs">{profile.tailor_model ?? "Default"}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted">Quality check model</span>
                <span className="font-mono text-xs">{profile.nli_judge_model ?? "Default"}</span>
              </div>
            </>
          ) : (
            <p className="text-muted">Model settings will appear once connected.</p>
          )}
        </Card>
      )}

      {tab === "billing" && (
        <Card className="space-y-3 p-6 text-sm text-foreground">
          {profile ? (
            <>
              <div className="flex items-center justify-between border-b border-border pb-2.5">
                <span className="text-muted">Current plan</span>
                <Badge variant="success" className="uppercase">
                  {profile.plan}
                </Badge>
              </div>
              <div className="flex justify-between border-b border-border pb-2.5">
                <span className="text-muted">Preferred currency</span>
                <span className="font-medium">{profile.preferred_currency}</span>
              </div>
              <div className="flex justify-between border-b border-border pb-2.5">
                <span className="text-muted">Daily automatic limit</span>
                <span className="font-mono text-xs">{profile.daily_playwright_limit}/day</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted">Monthly allowance</span>
                <span className="font-mono text-xs">
                  {profile.monthly_app_quota ?? "Unlimited"}
                </span>
              </div>
            </>
          ) : (
            <p className="text-muted">Plan details will appear once connected.</p>
          )}
        </Card>
      )}
    </PageTransition>
  );
}
