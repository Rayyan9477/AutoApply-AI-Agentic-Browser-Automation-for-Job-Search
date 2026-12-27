import type { InterventionKind, InterventionRequest, InterventionSummary } from '@/types/application';

const KINDS: readonly InterventionKind[] = [
  'captcha', '2fa', 'verification', 'question', 'submit_approval', 'account_verification',
];

function parseSummary(raw: unknown): InterventionSummary | null {
  if (typeof raw !== 'object' || raw === null) return null;
  const r = raw as Record<string, unknown>;
  if (!Array.isArray(r['fields']) || !Array.isArray(r['files'])) return null;
  const fields: InterventionSummary['fields'] = [];
  for (const f of r['fields']) {
    const o = f as Record<string, unknown> | null;
    if (!o || typeof o['label'] !== 'string' || typeof o['value'] !== 'string') return null;
    fields.push({ label: o['label'], value: o['value'] });
  }
  const files: InterventionSummary['files'] = [];
  for (const f of r['files']) {
    const o = f as Record<string, unknown> | null;
    if (!o || typeof o['name'] !== 'string' || typeof o['size'] !== 'number') return null;
    files.push({ name: o['name'], size: o['size'] });
  }
  return { fields, files };
}

/** Parse a WS/REST intervention payload; null when it lacks the fields we rely on. */
export function parseIntervention(raw: unknown): InterventionRequest | null {
  if (typeof raw !== 'object' || raw === null) return null;
  const r = raw as Record<string, unknown>;
  if (typeof r['request_id'] !== 'string' || !r['request_id']) return null;
  if (typeof r['application_id'] !== 'string' || !r['application_id']) return null;
  const kind = r['kind'];
  if (typeof kind !== 'string' || !KINDS.includes(kind as InterventionKind)) return null;
  const options = Array.isArray(r['options']) ? r['options'].filter((o): o is string => typeof o === 'string') : null;
  return {
    request_id: r['request_id'],
    application_id: r['application_id'],
    kind: kind as InterventionKind,
    prompt: typeof r['prompt'] === 'string' ? r['prompt'] : '',
    host: typeof r['host'] === 'string' ? r['host'] : '',
    screenshot_url: typeof r['screenshot_url'] === 'string' ? r['screenshot_url'] : null,
    expires_at: typeof r['expires_at'] === 'string' ? r['expires_at'] : '',
    options: options && options.length > 0 ? options : null,
    summary: parseSummary(r['summary']),
  };
}

/** Toast text raised when a request arrives. */
export function interventionToast(kind: InterventionKind): string {
  switch (kind) {
    case 'submit_approval':
      return 'An application is ready to submit and needs your approval.';
    case 'question':
      return 'An application has a question for you.';
    case 'account_verification':
      return 'A career site needs you to verify a new account.';
    default:
      return 'A job application needs your input.';
  }
}

export interface InterventionCopy {
  title: string;
  label: string;
  /** Explanation under the prompt; `host` comes from the payload. */
  help: string;
  placeholder: string;
  submit: string;
}

/** Kind-specific wording for the answer modal (submit_approval has its own dialog). */
export function interventionCopy(kind: InterventionKind, host: string): InterventionCopy {
  const site = host || 'this site';
  switch (kind) {
    case '2fa':
      return {
        title: 'Verification code needed',
        label: 'Verification code',
        help: `Only enter a code you received for ${site}. Never share a code someone else asked you for.`,
        placeholder: 'Enter the code',
        submit: 'Submit code',
      };
    case 'verification':
    case 'account_verification':
      return {
        title: 'Verify your account',
        label: 'Verification code or link result',
        help: `Only enter a code you received for ${site}. If an email asks you to confirm, do that first and then type the code here.`,
        placeholder: 'Enter the code',
        submit: 'Submit',
      };
    case 'question':
      return {
        title: 'A question needs your answer',
        label: 'Your answer',
        help: `This question came up on ${site}. Your answer is used only for this application.`,
        placeholder: 'Type your answer',
        submit: 'Send answer',
      };
    case 'captcha':
    default:
      return {
        title: 'Solve the challenge',
        label: 'Your response',
        help: `${site} is showing a challenge. Enter what the screenshot asks for.`,
        placeholder: 'Enter your response',
        submit: 'Submit response',
      };
  }
}
