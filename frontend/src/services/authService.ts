import api from '@/services/api';
import type { RegisterRequest, RegisterResponse, TokenResponse, User } from '@/types/auth';

/** Authentication API calls. */
export const authService = {
  async register(data: RegisterRequest): Promise<RegisterResponse> {
    const res = await api.post<RegisterResponse>('/auth/register', data);
    return res.data;
  },

  /** Log in via the OAuth2 password flow (form-encoded username/password). */
  async login(email: string, password: string): Promise<TokenResponse> {
    const form = new URLSearchParams();
    form.append('username', email);
    form.append('password', password);
    const res = await api.post<TokenResponse>('/auth/login', form, {
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    });
    return res.data;
  },

  async me(): Promise<User> {
    const res = await api.get<User>('/auth/me');
    return res.data;
  },

  /** Update the signed-in user's display name. */
  async updateProfile(fullName: string): Promise<User> {
    const res = await api.patch<User>('/auth/me', { full_name: fullName });
    return res.data;
  },

  /** Change the password; other devices are signed out and a fresh token for this one is returned. */
  async changePassword(currentPassword: string, newPassword: string): Promise<TokenResponse> {
    const res = await api.post<TokenResponse>('/auth/change-password', {
      current_password: currentPassword,
      new_password: newPassword,
    });
    return res.data;
  },

  /** Record acceptance of the given Terms/Privacy version. */
  async acceptTerms(termsVersion: string): Promise<void> {
    await api.post('/auth/accept-terms', { terms_version: termsVersion });
  },

  /** Request a password-reset link. Always resolves the same way (no account enumeration). */
  async forgotPassword(email: string, captchaToken?: string): Promise<void> {
    await api.post('/auth/forgot-password', captchaToken ? { email, captcha_token: captchaToken } : { email });
  },

  /** Redeem an emailed verification token. Rejects with VERIFICATION_TOKEN_INVALID. Does not sign in. */
  async verifyEmail(token: string): Promise<void> {
    await api.post('/auth/verify-email', { token });
  },

  /** Ask for a new verification link. Always resolves the same way (no account enumeration). */
  async resendVerification(email: string, captchaToken?: string): Promise<void> {
    await api.post('/auth/resend-verification', captchaToken ? { email, captcha_token: captchaToken } : { email });
  },

  /** Redeem a reset token and set a new password. Rejects on an invalid/expired token. */
  async resetPassword(token: string, password: string): Promise<void> {
    await api.post('/auth/reset-password', { token, password });
  },

  /** Silent refresh via the httpOnly refresh cookie. Endpoint lands in Phase 1. */
  async refresh(): Promise<TokenResponse> {
    const res = await api.post<TokenResponse>('/auth/refresh');
    return res.data;
  },

  /** Short-lived ticket for authenticating the WebSocket handshake. */
  async getWsTicket(): Promise<string> {
    const res = await api.get<{ ticket: string }>('/auth/ws-ticket');
    return res.data.ticket;
  },

  /** Soft-delete the current user account. Deactivated immediately, permanently purged after 30 days. */
  async deleteAccount(): Promise<void> {
    await api.delete('/auth/account');
  },
};
