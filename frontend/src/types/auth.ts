/** An authenticated user account. */
export interface User {
  id: string;
  email: string;
  full_name: string | null;
  is_active: boolean;
  is_superuser?: boolean;
  accepted_terms_version?: string | null;
  /** False when the user accepted an older Terms version than the current one. */
  terms_current?: boolean;
}

/** Registration payload. */
export interface RegisterRequest {
  email: string;
  password: string;
  full_name?: string;
  /** Required by the server when registration_mode is 'invite'. */
  invite_code?: string;
  accept_terms: boolean;
  terms_version: string;
  age_confirmed: boolean;
  /** Cloudflare Turnstile token; required by the server when CAPTCHA is enabled. */
  captcha_token?: string;
}

/**
 * `POST /auth/register` response. With email verification on, the server returns
 * `{ email_verification_required: true, email }` and issues no tokens.
 */
export interface RegisterResponse extends Partial<User> {
  email_verification_required?: boolean;
  email?: string;
}

/** Access-token response (refresh token is an httpOnly cookie). */
export interface TokenResponse {
  access_token: string;
  token_type: string;
}

/** `PATCH /auth/me` payload. */
export interface UpdateProfileRequest {
  full_name: string;
}

/** `POST /auth/change-password` payload. */
export interface ChangePasswordRequest {
  current_password: string;
  new_password: string;
}
