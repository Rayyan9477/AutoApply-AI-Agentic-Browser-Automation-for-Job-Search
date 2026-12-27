/** Status + score presentation, mapped to the design's token palette. Shared by the
 *  pipeline table, status pills, and the app-detail drawer. */
import type { ApplicationStatus } from '@/types/application';

export interface StatusMeta {
  label: string;
  color: string;
  soft: string;
}

const DEFAULT_STATUS: StatusMeta = { label: 'To apply', color: 'var(--q)', soft: 'var(--q-soft)' };

const STATUS: Record<string, StatusMeta> = {
  queued: DEFAULT_STATUS,
  pending_review: { label: 'To apply', color: 'var(--review)', soft: 'var(--review-soft)' },
  approved: { label: 'To apply', color: 'var(--approved)', soft: 'var(--approved-soft)' },
  applying: { label: 'Applying', color: 'var(--accent)', soft: 'var(--accent-soft)' },
  applied: { label: 'Applied', color: 'var(--applied)', soft: 'var(--applied-soft)' },
  interview: { label: 'Interview', color: 'var(--interview)', soft: 'var(--interview-soft)' },
  offer: { label: 'Offer', color: 'var(--offer)', soft: 'var(--offer-soft)' },
  rejected: { label: 'Rejected', color: 'var(--rejected)', soft: 'var(--rejected-soft)' },
  withdrawn: { label: 'Withdrawn', color: 'var(--withdrawn)', soft: 'var(--q-soft)' },
  failed: { label: 'Failed', color: 'var(--failed)', soft: 'var(--failed-soft)' },
  simulated: { label: 'To apply', color: 'var(--q)', soft: 'var(--q-soft)' },
  unconfirmed: { label: 'Unconfirmed', color: 'var(--review)', soft: 'var(--review-soft)' },
};

/** Explains the `unconfirmed` status: the form may have gone through, so never re-run it blindly. */
export const UNCONFIRMED_COPY =
  'We could not confirm submission - check your email or the site. Then tell us what happened below.';

/**
 * Filter tabs for the applications list: one per backend `ApplicationStatus`, in pipeline order.
 * Labels here are unique (unlike the pill labels in `STATUS`, where several pre-submit states
 * share "To apply") so every tab can be told apart.
 */
export const STATUS_TABS: readonly { status: ApplicationStatus; label: string }[] = [
  { status: 'pending_review', label: 'To apply' },
  { status: 'queued', label: 'Queued' },
  { status: 'approved', label: 'Approved' },
  { status: 'applying', label: 'Applying' },
  { status: 'unconfirmed', label: 'Unconfirmed' },
  { status: 'applied', label: 'Applied' },
  { status: 'interview', label: 'Interview' },
  { status: 'offer', label: 'Offer' },
  { status: 'rejected', label: 'Rejected' },
  { status: 'withdrawn', label: 'Withdrawn' },
  { status: 'failed', label: 'Failed' },
  { status: 'simulated', label: 'Simulated' },
];

export function statusMeta(status: string): StatusMeta {
  return STATUS[status] ?? DEFAULT_STATUS;
}

/** A status is actionable (can be approved) when queued or awaiting review. */
export function isApprovable(status: string): boolean {
  return status === 'pending_review' || status === 'queued';
}

const PRE_SUBMIT_MOVES: readonly ApplicationStatus[] = ['applied', 'withdrawn'];

/**
 * Manual (user-driven) status transitions. Mirrors the backend `ALLOWED_TRANSITIONS` in
 * `services/application.py`: anything not listed here is rejected with a 409. "applied" from a
 * pre-submit state means the user applied by hand. `unconfirmed` is only ever entered by the worker; the user resolves it to applied, failed or
 * withdrawn. `applying`, `rejected` and `withdrawn` (and any unknown status) have no manual moves.
 */
export const ALLOWED_TRANSITIONS: Readonly<Partial<Record<ApplicationStatus, readonly ApplicationStatus[]>>> = {
  pending_review: PRE_SUBMIT_MOVES,
  queued: PRE_SUBMIT_MOVES,
  approved: PRE_SUBMIT_MOVES,
  failed: PRE_SUBMIT_MOVES,
  simulated: PRE_SUBMIT_MOVES,
  unconfirmed: ['applied', 'failed', 'withdrawn'],
  applied: ['interview', 'offer', 'rejected', 'withdrawn'],
  interview: ['offer', 'rejected', 'withdrawn'],
  offer: ['rejected', 'withdrawn'],
};

/** The statuses a user may manually move an application to from `status` (in display order). */
export function nextStatuses(status: string): ApplicationStatus[] {
  return [...(ALLOWED_TRANSITIONS[status as ApplicationStatus] ?? [])];
}

const RETRYABLE: ReadonlySet<string> = new Set(['failed', 'simulated', 'withdrawn']);

/** Whether `POST /applications/{id}/retry` accepts this status (backend `retry_application`). */
export function canRetry(status: string): boolean {
  return RETRYABLE.has(status);
}

/**
 * Scale a 0–1 ATS/match score (as the API returns it) to a 0–100 integer for display.
 * Use this everywhere a score is shown or passed to {@link atsColor} — the raw 0–1 value
 * would otherwise render as "0"/"1" and always land in the rejected color band.
 */
export function atsPercent(score: number | null | undefined): number {
  return Math.round((score ?? 0) * 100);
}

/** ATS-score color band (offer / applied / review / rejected). Expects a 0–100 value. */
export function atsColor(score: number): string {
  if (score >= 85) return 'var(--offer)';
  if (score >= 75) return 'var(--applied)';
  if (score >= 65) return 'var(--review)';
  return 'var(--rejected)';
}

/** Compact relative time ("just now", "5m", "3h", "2d", or a short date). */
export function relativeTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return '—';
  const secs = Math.max(0, Math.floor((Date.now() - then) / 1000));
  if (secs < 60) return 'just now';
  const mins = Math.floor(secs / 60);
  if (mins < 60) return `${mins}m`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h`;
  const days = Math.floor(hrs / 24);
  if (days < 7) return `${days}d ago`;
  return new Date(iso).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}
