import type { RunOutcome } from '@/types/application';

export interface OutcomeMeta {
  label: string;
  /** Plain-language line shown with the outcome. */
  summary: string;
  color: string;
  soft: string;
}

const OUTCOMES: Record<RunOutcome, OutcomeMeta> = {
  submitted_confirmed: {
    label: 'Submitted and confirmed',
    summary: 'The employer site confirmed it received your application.',
    color: 'var(--applied)',
    soft: 'var(--applied-soft)',
  },
  submitted_unconfirmed: {
    label: 'Submitted, not confirmed',
    summary: 'We could not confirm submission - check your email or the site.',
    color: 'var(--review)',
    soft: 'var(--review-soft)',
  },
  not_submitted: {
    label: 'Not submitted',
    summary: 'Nothing was sent to the employer.',
    color: 'var(--q)',
    soft: 'var(--q-soft)',
  },
  ready_to_submit: {
    label: 'Ready to submit',
    summary: 'The form is filled in and waiting for your approval.',
    color: 'var(--accent)',
    soft: 'var(--accent-soft)',
  },
  needs_human: {
    label: 'Needs you',
    summary: 'The run stopped because it needs your help.',
    color: 'var(--review)',
    soft: 'var(--review-soft)',
  },
  error: {
    label: 'Run failed',
    summary: 'The run ended with an error. Nothing was confirmed as sent.',
    color: 'var(--failed)',
    soft: 'var(--failed-soft)',
  },
};

const FALLBACK: OutcomeMeta = {
  label: 'Unknown result',
  summary: 'We could not read how this run ended.',
  color: 'var(--q)',
  soft: 'var(--q-soft)',
};

export function outcomeMeta(outcome: string | null | undefined): OutcomeMeta {
  return (outcome && OUTCOMES[outcome as RunOutcome]) || FALLBACK;
}

const FAILURE_COPY: Record<string, string> = {
  login_failed: 'We could not sign in to the career site. Check the saved account under Settings, or apply by hand.',
  session_expired: 'The site signed us out part-way through. Re-run the application.',
  captcha_wall: 'A CAPTCHA blocked the run. Re-run and solve it when asked, or apply by hand on the site.',
  twofa_required: 'The site asked for a verification code. Re-run and enter the code when asked.',
  antibot_block: 'The site blocked automated access. Apply by hand using the posting link.',
  dom_drift: 'The application form changed in a way we could not follow. Apply by hand using the posting link.',
  field_missing: 'The form asked for something we do not have. Add it to your application answers in Settings, then re-run.',
  agent_offtrack: 'We lost track of the form. Re-run, or apply by hand.',
  loop: 'The run got stuck repeating a step. Re-run, or apply by hand.',
  llm_error: 'The AI service had a problem. Wait a moment and re-run.',
  timeout: 'The site took too long to respond. Re-run when you are ready.',
  rate_limited: 'The site or AI service asked us to slow down. Try again in a little while.',
  max_steps: 'The form was too long for one run. Apply by hand using the posting link.',
  domain_blocked: 'This site is not one we are allowed to use. Apply by hand using the posting link.',
  posting_closed: 'The posting is closed or has been removed. There is nothing more to do.',
  account_required: 'The site needs an account we could not create. Create one yourself, then apply by hand.',
  upload_failed: 'The résumé upload failed. Check the file under Résumés and re-run.',
  question_unanswered: 'The form asked a question that went unanswered. Add it to your application answers in Settings, then re-run.',
  budget_exceeded: 'The run reached its AI spending limit before it finished. Re-run it or apply by hand. If your monthly AI allowance is used up, it resets next month.',
  submit_unconfirmed: 'We could not confirm submission - check your email or the site.',
  submit_rejected: 'You chose not to submit this application, so nothing was sent. Re-run it if you change your mind, or apply by hand.',
  infra_error: 'Something went wrong on our side. Re-run in a few minutes.',
  unknown: 'The run stopped for an unknown reason. Re-run, or apply by hand.',
};

/** Actionable, user-facing wording for a failure class (server's own message wins when present). */
export function failureCopy(failureClass: string | null | undefined, serverMessage?: string | null): string | null {
  const msg = serverMessage?.trim();
  if (msg) return msg;
  if (!failureClass) return null;
  return FAILURE_COPY[failureClass] ?? FAILURE_COPY['unknown'] ?? null;
}

/** "42 s", "3 min 5 s" or null. */
export function formatDuration(seconds: number | null | undefined): string | null {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return null;
  const s = Math.round(seconds);
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  return `${m} min ${s % 60} s`;
}

/** "$0.12" (under a cent shows "<$0.01"), or null. */
export function formatCost(usd: number | null | undefined): string | null {
  if (usd == null || !Number.isFinite(usd) || usd < 0) return null;
  if (usd > 0 && usd < 0.01) return '<$0.01';
  return `$${usd.toFixed(2)}`;
}
