"use client";

import { useEffect, useState } from "react";
import { fetchHealth } from "@/lib/api";

export function CandidateTimezoneBadge() {
  const [label, setLabel] = useState<string>("Tailscale HITL");

  useEffect(() => {
    let active = true;
    fetchHealth()
      .then((health) => {
        if (active && health.candidate_timezone) {
          setLabel(`Tailscale HITL · ${health.candidate_timezone}`);
        }
      })
      .catch(() => {
        // Keep fallback label when backend is unreachable
      });
    return () => {
      active = false;
    };
  }, []);

  return (
    <span className="rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-0.5 text-xs font-medium text-emerald-300">
      {label}
    </span>
  );
}
