"use client";

import { Globe } from "lucide-react";
import { useEffect, useState } from "react";
import { fetchHealth } from "@/lib/api";

export function CandidateTimezoneBadge() {
  const [timezone, setTimezone] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    fetchHealth()
      .then((health) => {
        if (active && health.candidate_timezone) {
          setTimezone(health.candidate_timezone);
        }
      })
      .catch(() => {
        // Hide badge silently when backend is unreachable
      });
    return () => {
      active = false;
    };
  }, []);

  if (!timezone) {
    return null;
  }

  return (
    <span className="inline-flex items-center gap-1.5 rounded-full border border-border bg-surface-elevated px-2.5 py-1 text-xs font-medium text-muted">
      <Globe className="h-3.5 w-3.5 text-accent" />
      <span>{timezone}</span>
    </span>
  );
}
