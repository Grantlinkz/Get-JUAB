export const ALL_JOB_STATES = [
  "DISCOVERED",
  "DEDUPED",
  "LIVE_VERIFIED",
  "GEO_REVIEW",
  "GEO_APPROVED",
  "GEO_REJECTED",
  "TAILORED",
  "VERIFIED",
  "AWAITING_APPROVAL",
  "NO_CHANNEL",
  "PAUSED_QUESTION",
  "CAPTCHA_PAUSED",
  "SUBMITTING",
  "SUBMIT_UNKNOWN",
  "SENDING",
  "SUBMITTED",
  "CONFIRMED",
  "RETRY",
  "FAILED",
  "EXPIRED",
  "DUPLICATE_APPLIED",
] as const;

export type JobState = (typeof ALL_JOB_STATES)[number];

export const HITL_ATTENTION_STATES: ReadonlySet<JobState> = new Set([
  "AWAITING_APPROVAL",
  "GEO_REVIEW",
  "NO_CHANNEL",
  "PAUSED_QUESTION",
  "CAPTCHA_PAUSED",
  "SUBMIT_UNKNOWN",
]);

export interface JobSpec {
  job_id: string;
  source_tier: "tier_a" | "tier_b";
  connector: string;
  canonical_url: string;
  ats_req_id: string | null;
  company_name: string;
  employer_entity: string;
  role_title: string;
  raw_description_sanitized: string;
  state: JobState;
  missing_question?: string | null;
  discovered_at: string;
  trace_id: string;
}

export interface LeadsListResponse {
  items: JobSpec[];
  total: number;
}

export interface GeoEvaluation {
  eligible: boolean;
  authorization_verdict: "ELIGIBLE" | "INELIGIBLE" | "AMBIGUOUS";
  timezone_overlap_hours: number;
  evidence_span: string;
  confidence_method: string;
  calibrated_score: number;
}

export interface TailoredBulletDiff {
  bullet_id: string;
  original_text: string;
  tailored_text: string;
  entailment_verdict: "ENTAILED" | "EXAGGERATED" | "UNSUPPORTED";
  relevance_score: number;
}

export interface EntailmentAudit {
  verdict: "ENTAILED" | "EXAGGERATED" | "UNSUPPORTED";
  claim_text: string;
  source_bullet_id: string;
  numeric_check_passed: boolean;
  retry_count: number;
}

export interface LeadDiffResponse {
  job: JobSpec;
  geo_evaluation: GeoEvaluation | null;
  diffs: TailoredBulletDiff[];
  audits: EntailmentAudit[];
  pdf_page_count: number | null;
  ats_parse_accuracy: number | null;
}

export interface ObservabilitySummary {
  funnel_counts: Record<string, number>;
  monthly_spend_usd: number;
  daily_spend_usd: number;
  daily_tier_b_throttled: boolean;
  cost_per_confirmed_app_usd: number | null;
  nli_false_rejection_rate: number;
  fallback_to_master_rate: number;
  median_dwell_seconds: number | null;
  connector_health: Record<string, Record<string, number>>;
}
