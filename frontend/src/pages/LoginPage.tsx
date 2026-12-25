import { useState, type FormEvent } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';

import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import { AuthShell, AuthField } from '@/components/auth/AuthShell';
import { authService } from '@/services/authService';
import { useAuthStore } from '@/store/useAuthStore';
import { postLoginDestination, setPostLoginDestination } from '@/lib/postLogin';
import { ACCOUNT_LOCKED_MESSAGE, authErrorMessage, isAccountLocked, isEmailNotVerified } from '@/lib/errors';

const actionLink = { color: 'var(--accent)', fontWeight: 700 } as const;

export default function LoginPage() {
  useDocumentTitle('Sign in');
  const navigate = useNavigate();
  const from = (useLocation().state as { from?: unknown } | null)?.from;
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [action, setAction] = useState<'verify' | 'reset' | null>(null);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    setAction(null);
    setSubmitting(true);
    try {
      const { access_token } = await authService.login(email, password);
      useAuthStore.setState({ token: access_token });
      const user = await authService.me();
      const destination = await postLoginDestination(user, from);
      setPostLoginDestination(destination);
      useAuthStore.getState().setAuth(access_token, user);
      navigate(destination, { replace: true });
    } catch (err) {
      if (isAccountLocked(err)) {
        setError(ACCOUNT_LOCKED_MESSAGE);
        setAction('reset');
      } else {
        setError(authErrorMessage(err, 'Login failed'));
        setAction(isEmailNotVerified(err) ? 'verify' : null);
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <AuthShell
      title="Welcome back"
      subtitle="Sign in to your job-search copilot."
      error={error}
      errorAction={
        action === 'verify' ? (
          <Link to="/verify-email" state={{ email: email.trim() }} style={actionLink}>Resend verification email</Link>
        ) : action === 'reset' ? (
          <Link to="/forgot-password" state={{ email: email.trim() }} style={actionLink}>Reset your password</Link>
        ) : null
      }
      onSubmit={handleSubmit}
      submitting={submitting}
      submitLabel={submitting ? 'Signing in…' : 'Sign in'}
      footer={<>No account? <Link to="/register" style={{ color: 'var(--accent)', fontWeight: 700, textDecoration: 'none' }}>Create one</Link></>}
    >
      <AuthField id="email" label="Email" type="email" value={email} onChange={(e) => setEmail(e.target.value)} autoComplete="email" required />
      <AuthField id="password" label="Password" type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" required />
      <div style={{ textAlign: 'right', margin: '-4px 0 10px' }}>
        <Link to="/forgot-password" state={{ email: email.trim() }} style={{ font: '600 12px/1 var(--font)', color: 'var(--accent)', textDecoration: 'none' }}>Forgot password?</Link>
      </div>
    </AuthShell>
  );
}
