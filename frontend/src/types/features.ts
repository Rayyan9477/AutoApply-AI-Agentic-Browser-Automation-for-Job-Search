/** Server capability flags from GET /api/v1/meta/features (public). */
export type RegistrationMode = 'open' | 'invite' | 'closed';

export interface Features {
  registration_mode: RegistrationMode;
  live_apply: boolean;
  board_search: boolean;
  session_import: boolean;
  byo_llm_keys: boolean;
  support_email: string;
  terms_version: string;
  max_upload_mb: number;
  /** Cloudflare Turnstile site key; empty means CAPTCHA is disabled. */
  captcha_site_key: string;
  /** True when new accounts must verify their email before signing in. */
  email_verification_required: boolean;
}
