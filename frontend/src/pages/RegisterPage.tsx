import { useState, type FormEvent, type ReactNode } from 'react';
import { Link, useNavigate } from 'react-router-dom';

import { AuthShell, AuthField } from '@/components/auth/AuthShell';
import { AuthNotice } from '@/components/auth/AuthNotice';
import ResendVerification from '@/components/auth/ResendVerification';
import TurnstileWidget from '@/components/auth/TurnstileWidget';
import { useCaptcha } from '@/hooks/useCaptcha';
import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import { authService } from '@/services/authService';
import { useAuthStore } from '@/store/useAuthStore';
import { useFeatures } from '@/hooks/useFeatures';
import { authErrorMessage, validationDetail } from '@/lib/errors';
import type { ApiError } from '@/types/api';

const REGISTER_CODE_MESSAGES: Record<string, string> = {
  INVITE_REQUIRED: 'An invite code is required to create an account. Enter the code you were given.',
  INVITE_INVALID: "That invite code isn't valid. Check it and try again.",
  REGISTRATION_CLOSED: 'Registration is closed right now. Please check back later.',
  TERMS_NOT_ACCEPTED: 'You need to agree to the Terms and Privacy Policy to create an account.',
};

function registerErrorMessage(err: unknown): string {
  const code = (err as Partial<ApiError> | null)?.code;
  if (code && REGISTER_CODE_MESSAGES[code]) return REGISTER_CODE_MESSAGES[code];
  return authErrorMessage(err, 'Registration failed');
}

const REGISTER_FIELDS = new Set(['full_name', 'email', 'password', 'invite_code']);

const linkStyle = { color: 'var(--accent)', fontWeight: 700, textDecoration: 'none' } as const;
const signInLink = <Link to="/login" style={linkStyle}>Sign in</Link>;

function CheckRow({ id, checked, onChange, children }: { id: string; checked: boolean; onChange: (v: boolean) => void; children: ReactNode }) {
  return (
    <div style={{ display: 'flex', gap: 9, alignItems: 'flex-start', marginBottom: 12, font: '500 12px/1.4 var(--font)', color: 'var(--text-2)' }}>
      <input id={id} type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} required style={{ marginTop: 2, accentColor: 'var(--accent)' }} />
      <label htmlFor={id}>{children}</label>
    </div>
  );
}

export default function RegisterPage() {
  useDocumentTitle('Create account');
  const navigate = useNavigate();
  const captcha = useCaptcha();
  const { features, isLoaded, isError, refetch } = useFeatures();
  const [fullName, setFullName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [inviteCode, setInviteCode] = useState('');
  const [acceptTerms, setAcceptTerms] = useState(false);
  const [ageConfirmed, setAgeConfirmed] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [submitting, setSubmitting] = useState(false);
  const [verifyEmail, setVerifyEmail] = useState<string | null>(null);

  const inviteOnly = features.registration_mode === 'invite';

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    setFieldErrors({});
    setSubmitting(true);
    try {
      const created = await authService.register({
        email,
        password,
        full_name: fullName || undefined,
        invite_code: inviteOnly ? inviteCode.trim() : undefined,
        accept_terms: acceptTerms,
        terms_version: features.terms_version,
        age_confirmed: ageConfirmed,
        captcha_token: captcha.bodyToken,
      });
      if (created.email_verification_required) {
        // No tokens are issued until the address is verified: show the check-your-email state.
        setVerifyEmail(created.email ?? email);
        return;
      }
      // Auto-login after successful registration.
      const { access_token } = await authService.login(email, password);
      useAuthStore.setState({ token: access_token });
      const user = await authService.me();
      useAuthStore.getState().setAuth(access_token, user);
      navigate('/onboarding', { replace: true });
    } catch (err) {
      const code = (err as Partial<ApiError> | null)?.code;
      const message = registerErrorMessage(err);
      if (captcha.enabled) captcha.reset(); // Turnstile tokens are single-use, whatever the failure
      // Cached features can be stale (mode changed since load): refetch so the invite field or
      // the closed state shows up.
      if (code === 'INVITE_REQUIRED' || code === 'REGISTRATION_CLOSED') refetch();
      if ((code === 'INVITE_REQUIRED' || code === 'INVITE_INVALID') && inviteOnly) {
        setFieldErrors({ invite_code: message });
      } else {
        const fields = validationDetail(err);
        setFieldErrors(fields);
        // A message shown at its field is announced there: only fall back to the form banner when
        // some error has no field of its own (otherwise screen readers read the same text twice).
        const keys = Object.keys(fields);
        setError(keys.length > 0 && keys.every((k) => REGISTER_FIELDS.has(k)) ? null : message);
      }
    } finally {
      setSubmitting(false);
    }
  };

  if (verifyEmail) {
    return (
      <AuthNotice
        icon="mail"
        title="Check your email"
        body={`We sent a verification link to ${verifyEmail}. Open it to finish creating your account.`}
        footer={<>Already verified? {signInLink}</>}
      >
        <ResendVerification email={verifyEmail} />
      </AuthNotice>
    );
  }

  if (isLoaded && features.registration_mode === 'closed') {
    return (
      <AuthShell
        title="Registration is closed"
        subtitle="We are not accepting new accounts right now. If you already have an account, you can sign in."
        submitLabel="Sign in"
        onSubmit={(e) => { e.preventDefault(); navigate('/login'); }}
        footer={<>Already have an account? {signInLink}</>}
      >
        {null}
      </AuthShell>
    );
  }

  return (
    <AuthShell
      title="Create your account"
      subtitle="Create your account to start your job search copilot."
      error={error ?? (isError ? "Couldn't load sign-up settings. Check your connection and try again." : null)}
      onSubmit={handleSubmit}
      submitting={submitting || !isLoaded || captcha.blocked}
      submitLabel={submitting ? 'Creating account…' : 'Create account'}
      footer={<>Already have an account? {signInLink}{isError && <> · <button type="button" onClick={refetch} style={{ ...linkStyle, background: 'none', border: 'none', padding: 0, cursor: 'pointer', font: 'inherit' }}>Retry</button></>}</>}
    >
      <AuthField id="fullName" label="Full name" value={fullName} onChange={(e) => setFullName(e.target.value)} autoComplete="name" error={fieldErrors.full_name} />
      <AuthField id="email" label="Email" type="email" value={email} onChange={(e) => setEmail(e.target.value)} autoComplete="email" error={fieldErrors.email} required />
      <AuthField id="password" label="Password" type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="new-password" error={fieldErrors.password} hint="At least 8 characters." required />
      {inviteOnly && (
        <AuthField id="inviteCode" label="Invite code" value={inviteCode} onChange={(e) => setInviteCode(e.target.value)} autoComplete="off" error={fieldErrors.invite_code} required />
      )}
      <CheckRow id="acceptTerms" checked={acceptTerms} onChange={setAcceptTerms}>
        I agree to the <Link to="/terms" target="_blank" rel="noopener noreferrer" style={linkStyle}>Terms</Link> and <Link to="/privacy" target="_blank" rel="noopener noreferrer" style={linkStyle}>Privacy Policy</Link>
      </CheckRow>
      <CheckRow id="ageConfirmed" checked={ageConfirmed} onChange={setAgeConfirmed}>
        I confirm I am 18 or older
      </CheckRow>
      <TurnstileWidget siteKey={captcha.siteKey} onToken={captcha.setToken} resetKey={captcha.resetKey} />
    </AuthShell>
  );
}
