import type {
  JobSpec,
  LeadDiffResponse,
  LeadsListResponse,
  ObservabilitySummary,
} from "./types";

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`/api${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers ?? {}),
    },
    cache: "no-store",
  });

  if (!res.ok) {
    let message = `Request failed (${res.status})`;
    try {
      const errBody = (await res.json()) as { message?: string; detail?: string };
      message = errBody.message ?? errBody.detail ?? message;
    } catch {
      // ignore non-JSON error body
    }
    throw new Error(message);
  }
  return (await res.json()) as T;
}

export async function fetchLeads(params: {
  state?: string;
  channel?: string;
  archetype?: string;
  limit?: number;
  offset?: number;
}): Promise<LeadsListResponse> {
  const query = new URLSearchParams();
  if (params.state) query.set("state", params.state);
  if (params.channel) query.set("channel", params.channel);
  if (params.archetype) query.set("archetype", params.archetype);
  query.set("limit", String(params.limit ?? 25));
  query.set("offset", String(params.offset ?? 0));
  return requestJson<LeadsListResponse>(`/v1/leads?${query.toString()}`);
}

export async function fetchLeadDiff(jobId: string): Promise<LeadDiffResponse> {
  return requestJson<LeadDiffResponse>(`/v1/leads/${jobId}/diff`);
}

export async function approveLead(
  jobId: string,
  payload: {
    edited_bullets?: Record<string, string>;
    approve_sensitive_fields: boolean;
    dwell_seconds: number;
  },
): Promise<JobSpec> {
  return requestJson<JobSpec>(`/v1/leads/${jobId}/approve`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function rejectLead(jobId: string, reason: string): Promise<JobSpec> {
  return requestJson<JobSpec>(`/v1/leads/${jobId}/reject`, {
    method: "POST",
    body: JSON.stringify({ reason }),
  });
}

export async function adjudicateGeoReview(
  jobId: string,
  decision: "GEO_APPROVED" | "GEO_REJECTED",
  notes?: string,
): Promise<JobSpec> {
  return requestJson<JobSpec>(`/v1/leads/${jobId}/geo-review`, {
    method: "POST",
    body: JSON.stringify({ decision, notes: notes || null }),
  });
}

export async function supplyLeadChannel(
  jobId: string,
  payload: { ats_url?: string | null; recruiter_email?: string | null },
): Promise<JobSpec> {
  return requestJson<JobSpec>(`/v1/leads/${jobId}/channel`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function supplyScreeningAnswer(
  jobId: string,
  payload: { question_key: string; answer: string; persist_to_facts: boolean },
): Promise<JobSpec> {
  return requestJson<JobSpec>(`/v1/leads/${jobId}/screening-answer`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function reconcileLead(
  jobId: string,
  payload: {
    target_state: "SUBMITTED" | "CONFIRMED" | "FAILED";
    confirmation_id?: string | null;
    notes?: string | null;
  },
): Promise<JobSpec> {
  return requestJson<JobSpec>(`/v1/leads/${jobId}/reconcile`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function fetchObservabilitySummary(): Promise<ObservabilitySummary> {
  return requestJson<ObservabilitySummary>("/v1/observability/summary");
}
