"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";

const COUNTRIES: ReadonlyArray<{ code: string; label: string; tz: string; boards: string[] }> = [
  { code: "NG", label: "Nigeria (NG)", tz: "Africa/Lagos", boards: ["jobberman", "myjobmag", "trulyremote"] },
  { code: "GH", label: "Ghana (GH)", tz: "Africa/Accra", boards: ["trulyremote"] },
  { code: "KE", label: "Kenya (KE)", tz: "Africa/Nairobi", boards: ["trulyremote"] },
  { code: "ZA", label: "South Africa (ZA)", tz: "Africa/Johannesburg", boards: ["trulyremote"] },
  { code: "GB", label: "United Kingdom (GB)", tz: "Europe/London", boards: ["trulyremotework"] },
  { code: "US", label: "United States (US)", tz: "America/New_York", boards: ["trulyremotework"] },
  { code: "CA", label: "Canada (CA)", tz: "America/Toronto", boards: ["trulyremotework"] },
  { code: "DE", label: "Germany (DE)", tz: "Europe/Berlin", boards: ["trulyremotework"] },
  { code: "IN", label: "India (IN)", tz: "Asia/Kolkata", boards: ["trulyremote"] },
  { code: "BR", label: "Brazil (BR)", tz: "America/Sao_Paulo", boards: ["trulyremote"] },
];

export default function OnboardingPage() {
  const router = useRouter();
  const [country, setCountry] = useState("NG");
  const [timezone, setTimezone] = useState("Africa/Lagos");
  const [workingHours, setWorkingHours] = useState("09:00-18:00");
  const [overlapHours, setOverlapHours] = useState(3);
  const [nicheBoards, setNicheBoards] = useState<string[]>(["jobberman", "myjobmag", "trulyremote"]);
  const [visaRequired, setVisaRequired] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function handleCountryChange(nextCode: string) {
    setCountry(nextCode);
    const match = COUNTRIES.find((c) => c.code === nextCode);
    if (match) {
      setTimezone(match.tz);
      setNicheBoards(match.boards);
    }
  }

  function toggleBoard(board: string) {
    setNicheBoards((prev) =>
      prev.includes(board) ? prev.filter((b) => b !== board) : [...prev, board],
    );
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      const res = await fetch("/api/v1/me/onboarding", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          country,
          timezone,
          working_hours: workingHours,
          min_timezone_overlap_hours: overlapHours,
          enabled_niche_boards: nicheBoards,
          visa_sponsorship_required: visaRequired,
        }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.message || `HTTP ${res.status}`);
      }
      router.push("/");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save onboarding settings");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="mx-auto max-w-2xl space-y-6 px-4 py-10 sm:px-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight text-foreground">Welcome to Get JUAB</h1>
        <p className="mt-1 text-sm text-muted">
          Set your country, timezone, and working hours so we only show roles that match your schedule.
        </p>
      </div>

      <form
        onSubmit={handleSubmit}
        className="space-y-5 rounded-xl border border-slate-800 bg-slate-900/60 p-6"
      >
        <div>
          <label htmlFor="onboarding-country" className="block text-sm font-medium text-slate-200">
            Country
          </label>
          <select
            id="onboarding-country"
            value={country}
            onChange={(e) => handleCountryChange(e.target.value)}
            className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100"
          >
            {COUNTRIES.map((c) => (
              <option key={c.code} value={c.code}>
                {c.label}
              </option>
            ))}
          </select>
        </div>

        <div className="grid gap-4 sm:grid-cols-2">
          <div>
            <label
              htmlFor="onboarding-timezone"
              className="block text-sm font-medium text-slate-200"
            >
              IANA Timezone
            </label>
            <input
              id="onboarding-timezone"
              type="text"
              value={timezone}
              onChange={(e) => setTimezone(e.target.value)}
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100"
            />
          </div>
          <div>
            <label
              htmlFor="onboarding-working-hours"
              className="block text-sm font-medium text-slate-200"
            >
              Working Hours
            </label>
            <input
              id="onboarding-working-hours"
              type="text"
              value={workingHours}
              onChange={(e) => setWorkingHours(e.target.value)}
              placeholder="09:00-18:00"
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100"
            />
          </div>
        </div>

        <div>
          <label htmlFor="onboarding-overlap" className="block text-sm font-medium text-slate-200">
            Minimum Timezone Overlap: <span className="text-emerald-400">{overlapHours}h</span>
          </label>
          <input
            id="onboarding-overlap"
            type="range"
            min={0}
            max={8}
            step={0.5}
            value={overlapHours}
            onChange={(e) => setOverlapHours(Number(e.target.value))}
            className="mt-2 w-full accent-emerald-500"
          />
        </div>

        <div>
          <span className="block text-sm font-medium text-slate-200">Regional Niche Boards</span>
          <div className="mt-2 flex flex-wrap gap-2">
            {["jobberman", "myjobmag", "trulyremote", "trulyremotework"].map((board) => {
              const active = nicheBoards.includes(board);
              return (
                <button
                  key={board}
                  type="button"
                  onClick={() => toggleBoard(board)}
                  className={`rounded-full border px-3 py-1 text-xs font-medium ${
                    active
                      ? "border-emerald-500 bg-emerald-500/20 text-emerald-300"
                      : "border-slate-700 bg-slate-950 text-slate-400"
                  }`}
                >
                  {board}
                </button>
              );
            })}
          </div>
        </div>

        <label className="flex items-center gap-2 text-sm text-slate-300">
          <input
            type="checkbox"
            checked={visaRequired}
            onChange={(e) => setVisaRequired(e.target.checked)}
            className="accent-emerald-500"
          />
          I require visa sponsorship for foreign jurisdictions
        </label>

        {error && (
          <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-300">
            {error}
          </div>
        )}

        <div className="flex items-center justify-between pt-2">
          <Link href="/settings" className="text-xs text-slate-400 hover:text-emerald-400">
            Configure BYOK API keys later in Settings →
          </Link>
          <button
            type="submit"
            disabled={submitting}
            className="rounded-lg bg-emerald-500 px-4 py-2 text-sm font-semibold text-slate-950 hover:bg-emerald-400 disabled:opacity-50"
          >
            {submitting ? "Saving..." : "Complete Onboarding"}
          </button>
        </div>
      </form>
    </div>
  );
}
