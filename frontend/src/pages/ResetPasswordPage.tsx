import { useEffect, useState, type FormEvent } from 'react';
import { Link, useLocation, useSearchParams } from 'react-router-dom';

import { AuthShell, AuthField } from '@/components/auth/AuthShell';
import { AuthNotice } from '@/components/auth/AuthNotice';
import { authService } from '@/services/authService';
import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import { errorDetail, validationDetail } from '@/lib/errors';
import type { ApiError } from '@/types/api';

const signInLink = (
  <>
    <Link to="/login" style={{ color: 'var(--accent)', fontWeight: 700, textDecoration: 'none' }}>
      Sign in
    </Link>{' '}
    with your new password.
  </>
);

/**
 * Set a new password using the token from the emailed reset link (`/reset-password?token=…`).
 * On success it shows a confirmation linking back to sign-in; all sessions were revoked server-side.
 */
export default function ResetPasswordPage() {
  useDocumentTitle('Reset password');
  const location = useLocation();
  const [params] = useSearchParams();
  // Emailed links carry the token in the URL fragment (#token=...); fall back to ?token for old emails.
  const [token] = useState<string | null>(
    () => new URLSearchParams(location.hash.replace(/^#/, '')).get('token') || params.get('token'),
  );

  // Never leave the token in the address bar (history, screenshots, referrers).
  useEffect(() => {
    if (window.location.hash || window.location.search.includes('token=')) {
      window.history.replaceState(window.history.state, '', window.location.pathname);
    }
  }, []);

  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [done, setDone] = useState(false);
  const [invalid, setInvalid] = useState(false);
  const [fieldError, setFieldError] = useState<string | undefined>();

  if (!token || invalid) {
    return (
      <AuthNotice
        icon="alert"
        title={invalid ? 'This link is no longer valid' : 'Invalid reset link'}
        body={invalid ? 'Password-reset links expire and work only once. Request a new one to continue.' : 'This password-reset link is invalid or missing its token. Request a new one to continue.'}
        footer={
          <Link to="/forgot-password" style={{ color: 'var(--accent)', fontWeight: 700, textDecoration: 'none' }}>
            Request a new link
          </Link>
        }
      />
    );
  }

  if (done) {
    return (
      <AuthNotice
        icon="shield"
        title="Password reset"
        body="Your password has been updated and all existing sessions were signed out."
        footer={signInLink}
      />
    );
  }

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    setFieldError(undefined);
    if (password !== confirm) {
      setError("Passwords don't match.");
      return;
    }
    setSubmitting(true);
    try {
      await authService.resetPassword(token, password);
      setDone(true);
    } catch (err) {
      const status = (err as Partial<ApiError> | null)?.status_code;
      const fields = validationDetail(err);
      const pwMessage = fields.password ?? fields.new_password;
      if (status === 400 || status === 401) {
        setInvalid(true); // used, expired or unknown token: the form can never succeed
      } else if (pwMessage) {
        setFieldError(pwMessage);
      } else {
        setError(errorDetail(err, 'Could not reset your password. Please try again.'));
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <AuthShell
      title="Choose a new password"
      subtitle="Enter a new password for your account."
      error={error}
      onSubmit={onSubmit}
      submitting={submitting}
      submitLabel={submitting ? 'Resetting…' : 'Reset password'}
      footer={
        <>
          Changed your mind?{' '}
          <Link to="/login" style={{ color: 'var(--accent)', fontWeight: 700, textDecoration: 'none' }}>
            Back to sign in
          </Link>
        </>
      }
    >
      <AuthField
        id="new-password"
        label="New password"
        type="password"
        value={password}
        onChange={(e) => setPassword(e.target.value)}
        autoComplete="new-password"
        error={fieldError}
        hint="At least 8 characters."
        required
      />
      <AuthField
        id="confirm-password"
        label="Confirm password"
        type="password"
        value={confirm}
        onChange={(e) => setConfirm(e.target.value)}
        autoComplete="new-password"
        required
      />
    </AuthShell>
  );
}
