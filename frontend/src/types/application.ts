import type { PaginatedResponse } from './api';

export type ApplicationStatus =
  | 'queued'
  | 'pending_review'
  | 'approved'
  | 'applying'
  | 'applied'
  | 'interview'
  | 'offer'
  | 'rejected'
  | 'withdrawn'
  | 'failed'
  | 'simulated'
  | 'unconfirmed';

/**
 * A single job application record.
 * Corresponds to the backend `ApplicationResponse` Pydantic schema.
 */
export interface Application {
  id: string;
  job_id: string;
  job_title: string | null;
  company: string | null;
  resume_id: string | null;
  status: ApplicationStatus | string;
  apply_mode: string;
  ats_score: number | null;
  cover_letter_path: string | null;
  applied_at: string | null;
  response_date: string | null;
  /** System note written by the worker/reaper (failure, simulated, ...). Read-only for the user. */
  notes: string | null;
  /** The user's own notes, edited through `PATCH /applications/{id}/notes`. */
  user_notes?: string | null;
  /** Posting URL from the job row; null for old rows. Always pass through `safeHref` before linking. */
  job_url?: string | null;
  job_platform?: string | null;
  /** Confirmation number the employer site showed after submission (live apply), when captured. */
  confirmation_id?: string | null;
  /** How the run ended (`submitted_confirmed`, `user_confirmed`, ...); null for manual rows. */
  outcome?: string | null;
  created_at: string;
  updated_at: string;
}

/** Alias matching the backend schema name `ApplicationResponse`. */
export type ApplicationResponse = Application;

/** Request to create a single application. */
export interface ApplicationCreate {
  job_id: string;
  resume_id?: string | null;
  apply_mode?: string;
}

/** Request to create multiple applications at once. */
export interface ApplicationBatchCreate {
  job_ids: string[];
  resume_id?: string | null;
  apply_mode?: string;
}

/** Request to update an application's status. */
export interface ApplicationStatusUpdate {
  status: string;
  notes?: string | null;
}

/** Request to set (or clear, with null) the user's own notes. */
export interface ApplicationNotesUpdate {
  user_notes: string | null;
}

/** Paginated list of applications. */
export type ApplicationListResponse = PaginatedResponse<Application>;

// ---- Interventions (human-in-the-loop requests raised mid-run) ---------------------------------

export type InterventionKind =
  | 'captcha'
  | '2fa'
  | 'verification'
  | 'question'
  | 'submit_approval'
  | 'account_verification';

export interface InterventionSummary {
  fields: { label: string; value: string }[];
  files: { name: string; size: number }[];
}

/** A pending request for the user, from WS `intervention_required` or GET `/interventions/pending`. */
export interface InterventionRequest {
  request_id: string;
  application_id: string;
  kind: InterventionKind;
  /** Sanitised server-side, at most 500 characters. Render as text only. */
  prompt: string;
  /** The site the agent is on, set by our code (never by the model). */
  host: string;
  /** Signed, tenant-scoped URL, or null. */
  screenshot_url: string | null;
  expires_at: string;
  /** Choices for the `question` kind. */
  options: string[] | null;
  /** What will be submitted, for the `submit_approval` kind. */
  summary: InterventionSummary | null;
}

export type InterventionAction = 'answer' | 'approve' | 'reject' | 'dismiss';

export interface InterventionResponseBody {
  request_id: string;
  action: InterventionAction;
  answer?: string;
}

export type InterventionResult = 'answered' | 'approved' | 'rejected' | 'dismissed' | 'expired';

/** WS `intervention_resolved` payload. */
export interface InterventionResolved {
  request_id: string;
  application_id: string;
  result: InterventionResult;
}

// ---- Run evidence (GET /applications/{id}/run) ------------------------------------------------

export type RunOutcome =
  | 'submitted_confirmed'
  | 'submitted_unconfirmed'
  | 'not_submitted'
  | 'ready_to_submit'
  | 'needs_human'
  | 'error';

export interface RunEvidence {
  outcome: RunOutcome;
  stop_reason: string | null;
  confirmation_id: string | null;
  confirmation_text: string | null;
  failure_class: string | null;
  /** User-facing explanation written by the server. */
  failure_message: string | null;
  final_url: string | null;
  /** Signed screenshot URLs, oldest first. */
  screenshots: string[];
  cost_usd: number | null;
  duration_s: number | null;
  steps: number | null;
  started_at: string | null;
  finished_at: string | null;
}
