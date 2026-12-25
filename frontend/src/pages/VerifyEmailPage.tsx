import { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useLocation } from 'react-router-dom';

import { AuthNotice } from '@/components/auth/AuthNotice';
import ResendVerification from '@/components/auth/ResendVerification';
import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import { authService } from '@/services/authService';
import { authErrorMessage } from '@/lib/errors';

type Phase = 'verifying' | 'done' | 'invalid' | 'error' | 'none';

const linkStyle = { color: 'var(--accent)', fontWeight: 700, textDecoration: 'none' } as const;

const retryStyle: React.CSSProperties = {
  marginTop: 16, width: '100%', height: 42, borderRadius: 'var(--r-md)', background: 'var(--accent)',
  border: '1px solid var(--accent)', color: 'var(--accent-ink)', font: '700 13px/1 var(--font)', cursor: 'pointer',
};

/** The `token` value from a URL fragment such as `#token=abc`, or null. */
function tokenFromHash(hash: string): string | null {
  const value = new URLSearchParams(hash.replace(/^#/, '')).get('token');
  return value && value.trim() ? value : null;
}

/**
 * Landing page for the emailed verification link (`/verify-email#token=...`). Reads the token from
 * the fragment, removes it from the address bar right away, redeems it once and reports the
 * result. Works whether or not the user is signed in.
 */
export default function VerifyEmailPage() {
  useDocumentTitle('Verify email');
  const location = useLocation();
  const stateEmail = (location.state as { email?: unknown } | null)?.email;
  const initialEmail = typeof stateEmail === 'string' ? stateEmail : '';
  const [token, setToken] = useState(() => tokenFromHash(location.hash));
  const [phase, setPhase] = useState<Phase>(token ? 'verifying' : 'none');
  const [message, setMessage] = useState('');
  const redeemed = useRef<string | null>(null);

  const verify = useCallback((value: string) => {
    setPhase('verifying');
    authService
      .verifyEmail(value)
      .then(() => setPhase('done'))
      .catch((err: unknown) => {
        const e = err as { code?: string; status_code?: number } | null;
        setMessage(authErrorMessage(err, 'We could not verify your email. Please try again.'));
        // A truncated or malformed link fails validation (400/422): treat it like an expired one.
        const bad = e?.code === 'VERIFICATION_TOKEN_INVALID' || e?.status_code === 400 || e?.status_code === 422;
        setPhase(bad ? 'invalid' : 'error');
      });
  }, []);

  // Runs for the first load and for a link pasted into the same tab (a fragment-only navigation
  // that does not remount the page): redeem each token once and never leave it in the URL.
  useEffect(() => {
    const next = tokenFromHash(location.hash);
    if (window.location.hash) {
      window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search);
    }
    if (!next || redeemed.current === next) return;
    redeemed.current = next;
    setToken(next);
    verify(next);
  }, [location.hash, verify]);

  if (phase === 'verifying') {
    return (
      <AuthNotice icon="mail" title="Verifying your email…" body="One moment while we confirm your address." footer={null} />
    );
  }

  if (phase === 'done') {
    return (
      <AuthNotice
        icon="check"
        title="Email verified"
        body="Thanks. Your email address is confirmed and you can sign in."
        footer={<Link to="/login" style={linkStyle}>Sign in</Link>}
      />
    );
  }

  if (phase === 'error') {
    return (
      <AuthNotice
        icon="alert"
        title="Something went wrong"
        body={message}
        footer={<Link to="/login" style={linkStyle}>Back to sign in</Link>}
      >
        {token && (
          <button type="button" onClick={() => verify(token)} style={retryStyle}>Try again</button>
        )}
      </AuthNotice>
    );
  }

  if (phase === 'none') {
    return (
      <AuthNotice
        icon="mail"
        title="Verify your email"
        body="Enter your email and we will send a new link."
        footer={<Link to="/login" style={linkStyle}>Back to sign in</Link>}
      >
        <ResendVerification initialEmail={initialEmail} />
      </AuthNotice>
    );
  }

  return (
    <AuthNotice
      icon="alert"
      title="This link is no longer valid"
      body="Verification links expire and work once. Enter your email and we will send a new one."
      footer={<Link to="/login" style={linkStyle}>Back to sign in</Link>}
    >
      <ResendVerification />
    </AuthNotice>
  );
}
