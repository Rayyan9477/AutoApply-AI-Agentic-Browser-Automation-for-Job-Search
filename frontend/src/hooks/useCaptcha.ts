import { useCallback, useState } from 'react';
import { useFeatures } from '@/hooks/useFeatures';

/**
 * Turnstile state for a form: the site key from the server features, the current token, and a
 * `reset` that clears the token and re-arms the widget after a failed submit.
 * `blocked` is true while CAPTCHA is enabled and the user has not completed it yet.
 */
export function useCaptcha() {
  const { features, isLoaded, isError, refetch } = useFeatures();
  const siteKey = features.captcha_site_key;
  const [token, setToken] = useState<string | null>(null);
  const [resetKey, setResetKey] = useState(0);
  const reset = useCallback(() => {
    setToken(null);
    setResetKey((k) => k + 1);
  }, []);
  return {
    siteKey,
    enabled: siteKey !== '',
    token,
    setToken,
    resetKey,
    reset,
    /** Value for the request body's `captcha_token` (undefined when CAPTCHA is off). */
    bodyToken: token ?? undefined,
    blocked: siteKey !== '' && !token,
    /** False until the features loaded, so a form is never submitted before the site key is known (a failed fetch stays not-ready). */
    ready: isLoaded,
    /** The features fetch failed, so the site key is unknown: show a Retry that calls `retry`. */
    failed: isError,
    retry: refetch,
  };
}

export default useCaptcha;
