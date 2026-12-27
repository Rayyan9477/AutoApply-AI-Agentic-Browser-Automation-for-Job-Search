import type { ApiError } from '@/types/api';

/** True when `err` is the API's "monthly LLM budget reached" response (HTTP 402). */
export function isBudgetExceeded(err: unknown): err is ApiError {
  if (typeof err !== 'object' || err === null) return false;
  const e = err as Partial<ApiError>;
  return e.status_code === 402 && e.code === 'LLM_BUDGET_EXCEEDED';
}

/**
 * The one message for a monthly LLM budget 402, shared by every surface (mutations and search):
 * the server's detail (it names the reset date) or this fallback when there is none.
 */
export function budgetExceededMessage(err: unknown): string {
  return errorDetail(err, 'Monthly LLM budget reached.');
}

/** True when the server refused an approve/retry because automatic applying is switched off (409). */
export function isLiveApplyDisabled(err: unknown): err is ApiError {
  if (typeof err !== 'object' || err === null) return false;
  const e = err as Partial<ApiError>;
  return e.status_code === 409 && e.code === 'LIVE_APPLY_DISABLED';
}

/** Shown when automatic applying is off but a stale screen still offered an agent action. */
export const LIVE_APPLY_DISABLED_MESSAGE =
  'Automatic applying is not enabled. Open the posting, apply on the employer site, then mark it as applied.';

/**
 * Placeholder the API interceptor uses when an error response carries no `detail` (body-less
 * 500, proxy HTML page, network failure). It is not a server message, so callers' own wording wins.
 */
export const GENERIC_ERROR_DETAIL = 'An unexpected error occurred';

/** The server-provided `detail` of an ApiError, or `fallback` when there is no real one. */
export function errorDetail(err: unknown, fallback: string): string {
  const detail = (err as Partial<ApiError> | null)?.detail;
  return typeof detail === 'string' && detail && detail !== GENERIC_ERROR_DETAIL ? detail : fallback;
}

/**
 * A search warning without the internal "exa:" provider prefix ("exa: Job search is..." ->
 * "Job search is..."). Board prefixes (linkedin:, indeed:) are kept: they tell the user which
 * of several selected sources failed.
 */
export function cleanSearchWarning(warning: string): string {
  return warning.replace(/^exa:\s*/i, '').trim();
}

/** True when the daily Exa search quota is used up (HTTP 429 EXA_DAILY_LIMIT). */
export function isSearchLimitReached(err: unknown): err is ApiError {
  if (typeof err !== 'object' || err === null) return false;
  const e = err as Partial<ApiError>;
  return e.status_code === 429 && e.code === 'EXA_DAILY_LIMIT';
}

/** True when the requested feature (e.g. board search) is switched off on the server (403). */
export function isFeatureDisabled(err: unknown): err is ApiError {
  if (typeof err !== 'object' || err === null) return false;
  const e = err as Partial<ApiError>;
  return e.status_code === 403 && e.code === 'FEATURE_DISABLED';
}

export const SEARCH_LIMIT_MESSAGE = "You've reached today's search limit. It resets at midnight UTC.";
export const FEATURE_DISABLED_SEARCH_MESSAGE =
  "That search source isn't available right now. Try searching with Exa instead.";

/** Result of reading a FastAPI/Pydantic 422 `detail`. */
export interface ParsedValidation {
  /** `{fieldName: message}`, keyed by the last element of each item's `loc`. First message wins. */
  fields: Record<string, string>;
  /** One readable, form-level message ("Password: Must be at least 8 characters."). */
  message: string;
}

const upperFirst = (s: string) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : s);
const withPeriod = (s: string) => (/[.!?]$/.test(s) ? s : `${s}.`);

/** Turn a Pydantic validation message into plain, user-facing wording. */
function humaniseMessage(msg: string): string {
  const m = msg.replace(/^value error,\s*/i, '').trim();
  const tooShort = /^string should have at least (\d+) characters?/i.exec(m);
  if (tooShort) return `Must be at least ${tooShort[1]} characters.`;
  const tooLong = /^string should have at most (\d+) characters?/i.exec(m);
  if (tooLong) return `Must be at most ${tooLong[1]} characters.`;
  if (/^field required$/i.test(m)) return 'This field is required.';
  if (/not a valid email/i.test(m)) return 'Enter a valid email address.';
  return withPeriod(upperFirst(m));
}

/** `full_name` -> `Full name`. */
const fieldLabel = (name: string) => upperFirst(name.replace(/_/g, ' '));

/**
 * Read a 422 `detail` (a Pydantic item array or a plain string) into a field map plus a form-level
 * message. Unknown shapes yield an empty result so callers can fall back to their own wording.
 */
export function parseValidationDetail(detail: unknown): ParsedValidation {
  if (typeof detail === 'string') return { fields: {}, message: detail };
  if (!Array.isArray(detail)) return { fields: {}, message: '' };
  const fields: Record<string, string> = {};
  const lines: string[] = [];
  for (const item of detail) {
    if (typeof item !== 'object' || item === null) continue;
    const { loc, msg } = item as { loc?: unknown; msg?: unknown };
    if (typeof msg !== 'string' || !msg) continue;
    const text = humaniseMessage(msg);
    const last = Array.isArray(loc) ? loc[loc.length - 1] : undefined;
    if (typeof last === 'string' && last !== 'body') {
      if (last in fields) continue;
      fields[last] = text;
      lines.push(`${fieldLabel(last)}: ${text}`);
    } else {
      lines.push(text);
    }
  }
  return { fields, message: lines.join(' ') };
}

/** The per-field messages carried by an ApiError from a 422 (empty when there are none). */
export function validationDetail(err: unknown): Record<string, string> {
  const fields = (err as Partial<ApiError> | null)?.fields;
  return fields ?? {};
}

/** The upload failure message for an ApiError (413, 415, 409 RESUME_LIMIT, 422 RESUME_PARSE_FAILED). */
export function resumeUploadErrorMessage(err: unknown, maxMb: number): string {
  const e = (err ?? {}) as Partial<ApiError>;
  if (e.status_code === 413 || e.code === 'PAYLOAD_TOO_LARGE') {
    return `That file is too large. The limit is ${maxMb} MB.`;
  }
  if (e.status_code === 415 || e.code === 'UNSUPPORTED_FILE') {
    return errorDetail(err, '').trim() === 'This file does not look like a valid PDF or DOCX.'
      ? "We couldn't read this file. Make sure it is a real PDF or DOCX, not a renamed file."
      : 'That file type is not supported. Upload a PDF or DOCX.';
  }
  if (e.status_code === 409 && e.code === 'RESUME_LIMIT') {
    return 'You have reached the résumé limit. Delete one to upload another.';
  }
  if (e.status_code === 422 && e.code === 'RESUME_PARSE_FAILED') {
    // The server detail already says it was unreadable; do not repeat that in our own prefix.
    const reason = errorDetail(err, '').trim().replace(/[.\s]+$/, '');
    return reason ? `${reason}. It was not saved.` : RESUME_PARSE_FAILED_MESSAGE;
  }
  return errorDetail(err, 'Upload failed. Please try again.');
}

/** Message for the 402/503 budget responses on search, or null when `err` is not one of them. */
export function searchBudgetMessage(err: unknown): string | null {
  const e = (err ?? {}) as Partial<ApiError>;
  if (e.status_code === 402 && e.code === 'LLM_BUDGET_EXCEEDED') {
    return budgetExceededMessage(err);
  }
  if (e.status_code === 402 && e.code === 'PLATFORM_BUDGET_EXCEEDED') {
    return "The service's shared AI budget is used up for now. Please try again later.";
  }
  if (e.status_code === 503 && e.code === 'BUDGET_CHECK_UNAVAILABLE') {
    return "We couldn't check your usage budget right now. Please try again in a moment.";
  }
  return null;
}

const codeOf = (err: unknown): string | undefined => (err as Partial<ApiError> | null)?.code;

/** Shown when sign-in is refused because the email address has not been verified (403 EMAIL_NOT_VERIFIED). */
export const EMAIL_NOT_VERIFIED_MESSAGE = 'Verify your email first. Check your inbox or request a new link.';
export const RATE_LIMITED_MESSAGE = 'Too many attempts from this device. Wait a minute and try again.';
export const ACCOUNT_LOCKED_MESSAGE = 'Too many sign-in attempts. Try again in about 15 minutes or reset your password.';
export const CAPTCHA_FAILED_MESSAGE = "We couldn't verify that you're human. Please try the check again.";
export const VERIFICATION_TOKEN_INVALID_MESSAGE = 'This verification link is invalid or has expired. Request a new one below.';
export const RESUME_PARSE_FAILED_MESSAGE = 'We could not read this résumé. It was not saved.';
export const CAPTCHA_UNAVAILABLE_MESSAGE = 'Verification service is unavailable, please try again shortly.';
export const LOCKOUT_UNAVAILABLE_MESSAGE = 'Sign-in protection is temporarily unavailable. Please try again in a minute.';
export const CURRENT_PASSWORD_INVALID_MESSAGE = 'Your current password is incorrect.';
export const PASSWORD_UNCHANGED_MESSAGE = 'Your new password must be different from your current one.';
export const MANUAL_JOB_LIMIT_MESSAGE = 'You have reached the limit of 500 manually added jobs.';

/** True when sign-in was refused because the email is not verified yet. */
export function isEmailNotVerified(err: unknown): boolean {
  return codeOf(err) === 'EMAIL_NOT_VERIFIED';
}

/** True when the Turnstile token was missing or rejected (400 CAPTCHA_FAILED). */
export function isCaptchaFailed(err: unknown): boolean {
  return codeOf(err) === 'CAPTCHA_FAILED';
}

/** True when a verification token is expired, used or unknown (400 VERIFICATION_TOKEN_INVALID). */
export function isVerificationTokenInvalid(err: unknown): boolean {
  return codeOf(err) === 'VERIFICATION_TOKEN_INVALID';
}

/** True when the account is temporarily locked after repeated failed sign-ins (429). */
export function isAccountLocked(err: unknown): boolean {
  return codeOf(err) === 'ACCOUNT_TEMPORARILY_LOCKED';
}

/**
 * Actionable copy for the auth-related error codes, or the server detail / `fallback` otherwise.
 * The login page can use this for its error line (and link EMAIL_NOT_VERIFIED to a resend form).
 */
export function authErrorMessage(err: unknown, fallback: string): string {
  switch (codeOf(err)) {
    case 'EMAIL_NOT_VERIFIED':
      return EMAIL_NOT_VERIFIED_MESSAGE;
    case 'ACCOUNT_TEMPORARILY_LOCKED':
      return ACCOUNT_LOCKED_MESSAGE;
    case 'RATE_LIMIT':
      // The bare server string has no guidance; a more specific detail (e.g. export throttle) is kept.
      return errorDetail(err, '') === 'Too many requests' ? RATE_LIMITED_MESSAGE : errorDetail(err, fallback);
    case 'CAPTCHA_FAILED':
      return CAPTCHA_FAILED_MESSAGE;
    case 'VERIFICATION_TOKEN_INVALID':
      return VERIFICATION_TOKEN_INVALID_MESSAGE;
    case 'RESUME_PARSE_FAILED':
      return RESUME_PARSE_FAILED_MESSAGE;
    case 'CAPTCHA_UNAVAILABLE':
      return CAPTCHA_UNAVAILABLE_MESSAGE;
    case 'MANUAL_JOB_LIMIT':
      return MANUAL_JOB_LIMIT_MESSAGE;
    case 'LOCKOUT_UNAVAILABLE':
      return LOCKOUT_UNAVAILABLE_MESSAGE;
    case 'CURRENT_PASSWORD_INVALID':
      return CURRENT_PASSWORD_INVALID_MESSAGE;
    case 'PASSWORD_UNCHANGED':
      return PASSWORD_UNCHANGED_MESSAGE;
    default:
      return errorDetail(err, fallback);
  }
}
