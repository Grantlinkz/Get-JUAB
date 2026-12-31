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
  source_tier: "tier_a" | "tier_b" | "tier_c";
  connector: string;
  canonical_url: string;
  ats_req_id: string | null;
  company_name: string;
  employer_entity: string;
  role_title: string;
  raw_description_sanitized: string;
  recipient_email?: string | null;
  ats_platform?: string | null;
  channel_checked_at?: string | null;
  matched_profile_id?: string | null;
  matched_keywords?: string[];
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

export interface ManualApplyKit {
  apply_url: string;
  profile_fields: Record<string, string>;
  sensitive_fields: Record<string, string>;
  custom_answers: Record<string, string>;
  notes?: string | null;
}

export interface LeadDiffResponse {
  job: JobSpec;
  geo_evaluation: GeoEvaluation | null;
  diffs: TailoredBulletDiff[];
  audits: EntailmentAudit[];
  pdf_page_count: number | null;
  ats_parse_accuracy: number | null;
  matched_profile_name?: string | null;
  matched_keywords?: string[];
  matched_profile_snapshot?: MasterResume | null;
  manual_apply_kit?: ManualApplyKit | null;
}

export interface BulletMetric {
  raw: string;
  value: number;
  unit: string;
}

export interface MasterBullet {
  bullet_id: string;
  text: string;
  metrics: BulletMetric[];
  skills: string[];
}

export interface MasterRole {
  role_id: string;
  company: string;
  title: string;
  location: string;
  start_date: string;
  end_date: string | null;
  is_recent: boolean;
  bullets: MasterBullet[];
}

export interface CandidateProfile {
  full_name: string;
  headline: string;
  location: string;
  timezone: string;
  utc_offset_hours: number;
  email: string;
  phone: string;
  github_url: string;
  linkedin_url: string;
  summary: string;
}

export interface EducationEntry {
  institution: string;
  degree: string;
  graduation_year: number;
  location: string;
}

export interface MasterResume {
  schema_version: string;
  profile: CandidateProfile;
  roles: MasterRole[];
  skills: string[];
  education: EducationEntry[];
}

export interface ResumeProfileSpec {
  profile_id: string;
  name: string;
  version: number;
  keywords: string[];
  resume_json: MasterResume;
  is_active: boolean;
  is_confirmed: boolean;
  archived_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface ResumeProfileSummary {
  profile_id: string;
  name: string;
  version: number;
  keywords: string[];
  is_active: boolean;
  is_confirmed: boolean;
  bullet_count: number;
  role_count: number;
  has_embedding_1536: boolean;
  has_embedding_768: boolean;
  warnings: string[];
  created_at: string;
  updated_at: string;
}

export interface ResumesListResponse {
  items: ResumeProfileSummary[];
  total: number;
  max_profiles: number;
}

export interface ResumeProfileDetail {
  profile: ResumeProfileSpec;
  warnings: string[];
}

export interface DeleteResumeResponse {
  profile_id: string;
  action: "archived" | "deleted";
}

export interface HealthResponse {
  status: "ok";
  service: string;
  version: string;
  candidate_country: string;
  candidate_timezone: string;
  timestamp: string;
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
  candidate_country?: string;
  candidate_timezone?: string;
}
