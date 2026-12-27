/** Client-side rules for `POST /jobs/manual`, mirroring the API contract limits. */

export const MANUAL_JOB_LIMITS = { title: 300, company: 200, location: 200, url: 2000, description: 20000 } as const;

export type FieldKey = 'title' | 'company' | 'location' | 'url' | 'description';
export type ManualErrors = Partial<Record<FieldKey, string>>;

export const URL_MESSAGE = 'Enter a link that starts with http:// or https://';

const REQUIRED_MESSAGES = {
  title: 'Enter the job title.',
  company: 'Enter the company name.',
  location: 'Enter a location.',
  url: URL_MESSAGE,
  description: 'Paste the job description.',
} as const;

/**
 * Friendly copy for a server 422 message on a manual-job field, consistent with `validateManualJob`.
 * Any URL complaint becomes the link hint; length/required complaints reuse the client wording.
 */
export function friendlyManualJobError(field: FieldKey, serverMessage: string): string {
  const m = serverMessage.toLowerCase();
  if (/at most|too long|maximum|max /.test(m)) {
    return `Keep it under ${MANUAL_JOB_LIMITS[field].toLocaleString()} characters.`;
  }
  if (field === 'url') return URL_MESSAGE;
  if (/required|at least|empty|blank|missing/.test(m)) return REQUIRED_MESSAGES[field];
  return serverMessage;
}

/** True for an absolute http(s) URL. The server never fetches it, but only web links are stored. */
export function isHttpUrl(value: string): boolean {
  if (!/^https?:\/\/[^/\s?#]/i.test(value) || /\s/.test(value)) return false;
  try {
    const u = new URL(value);
    if (!u.hostname) return false;
    return u.protocol === 'http:' || u.protocol === 'https:';
  } catch {
    return false;
  }
}

/** Client-side checks mirroring the API limits; returns per-field messages (empty when valid). */
export function validateManualJob(v: Record<FieldKey, string>): ManualErrors {
  const errors: ManualErrors = {};
  const title = v.title.trim();
  const company = v.company.trim();
  const description = v.description.trim();
  if (!title) errors.title = 'Enter the job title.';
  else if (title.length > MANUAL_JOB_LIMITS.title) errors.title = `Keep it under ${MANUAL_JOB_LIMITS.title} characters.`;
  if (!company) errors.company = 'Enter the company name.';
  else if (company.length > MANUAL_JOB_LIMITS.company) errors.company = `Keep it under ${MANUAL_JOB_LIMITS.company} characters.`;
  if (v.location.trim().length > MANUAL_JOB_LIMITS.location) errors.location = `Keep it under ${MANUAL_JOB_LIMITS.location} characters.`;
  const url = v.url.trim();
  if (url.length > MANUAL_JOB_LIMITS.url) errors.url = `Keep it under ${MANUAL_JOB_LIMITS.url.toLocaleString()} characters.`;
  else if (url && !isHttpUrl(url)) errors.url = URL_MESSAGE;
  if (!description) errors.description = 'Paste the job description.';
  else if (description.length > MANUAL_JOB_LIMITS.description) errors.description = `Keep it under ${MANUAL_JOB_LIMITS.description.toLocaleString()} characters.`;
  return errors;
}

