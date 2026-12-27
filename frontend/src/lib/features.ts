import type { Features } from '@/types/features';

/** Fail-closed defaults used while loading or when the features fetch fails. */
export const DEFAULT_FEATURES: Features = {
  registration_mode: 'invite',
  live_apply: false,
  board_search: false,
  session_import: false,
  byo_llm_keys: false,
  support_email: '',
  terms_version: '',
  max_upload_mb: 10,
  captcha_site_key: '',
  email_verification_required: false,
};

/** Returns a trimmed email safe for mailto: links, or null when empty or malformed. */
export function normalizeSupportEmail(raw: string | null | undefined): string | null {
  const email = (raw ?? '').trim();
  if (!email || /[\s:]/.test(email) || !email.includes('@')) {
    return null;
  }
  return email;
}
