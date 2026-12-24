import axios, { type InternalAxiosRequestConfig } from 'axios';
import type { ApiError } from '@/types/api';
import { GENERIC_ERROR_DETAIL, parseValidationDetail } from '@/lib/errors';
import { resetUserClientState } from '@/lib/session';
import { useAuthStore } from '@/store/useAuthStore';

/**
 * Timeout for LLM-heavy routes (resume generate/optimize/score, cover letter). Sits just above
 * CloudFront's 60 s origin read timeout, so the edge's 504 (not a client abort) is what users see.
 */
export const LLM_TIMEOUT_MS = 65_000;

const SLOW_MESSAGE = 'This took too long to complete. Please try again in a moment.';

/** Pre-configured Axios instance pointing at the backend API. */
const api = axios.create({
  baseURL: import.meta.env.VITE_API_BASE_URL || '/api/v1',
  headers: {
    'Content-Type': 'application/json',
  },
  timeout: 30_000,
  // Send the httpOnly refresh cookie on auth requests.
  withCredentials: true,
});

/** Attach a trace-id and the bearer token to every outgoing request. */
api.interceptors.request.use((config) => {
  config.headers['X-Trace-Id'] = crypto.randomUUID();
  const token = useAuthStore.getState().token;
  if (token) {
    config.headers['Authorization'] = `Bearer ${token}`;
  }
  return config;
});

/** Read a Blob via FileReader (jsdom's Blob has no `.text()`). */
function readBlobText(blob: Blob): Promise<string> {
  if (typeof blob.text === 'function') return blob.text();
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ''));
    reader.onerror = () => reject(reader.error);
    reader.readAsText(blob);
  });
}

/**
 * The error body as an object. Requests made with `responseType: 'blob'` deliver error bodies
 * as a Blob, so parse its JSON; anything unparseable yields `{}` (generic message).
 */
async function errorBody(raw: unknown): Promise<Record<string, unknown>> {
  let value = raw;
  if (typeof Blob !== 'undefined' && value instanceof Blob) {
    try {
      value = JSON.parse(await readBlobText(value));
    } catch {
      return {};
    }
  }
  return typeof value === 'object' && value !== null ? (value as Record<string, unknown>) : {};
}

type RetriableConfig = InternalAxiosRequestConfig & { _retried?: boolean };

/** Requests to these paths must never trigger a refresh-retry (they ARE the auth flow). */
const isAuthEntry = (url: string): boolean =>
  /\/auth\/(login|register|refresh|forgot-password|reset-password|verify-email|resend-verification)/.test(url);

// Single-flight refresh: concurrent 401s (and concurrent boot refreshes — React StrictMode's
// dev double-invoke, or several tabs) share ONE `/auth/refresh` call so we don't stampede the
// endpoint. This matters because the backend rotates the refresh token and revokes the whole
// family if the same cookie is presented twice. Reset once it settles.
let refreshPromise: Promise<string> | null = null;

export function refreshAccessToken(): Promise<string> {
  if (!refreshPromise) {
    refreshPromise = api
      .post<{ access_token: string }>('/auth/refresh')
      .then((res) => {
        const token = res.data.access_token;
        useAuthStore.setState({ token });
        return token;
      })
      .finally(() => {
        refreshPromise = null;
      });
  }
  return refreshPromise;
}

/**
 * Normalize errors. On a 401 for a non-auth request, transparently refresh the access token
 * (via the httpOnly refresh cookie) once and retry the original request; only de-authenticate
 * if the refresh itself fails. This keeps an active session alive past the 15-min access-token
 * expiry instead of bouncing the user to /login.
 */
api.interceptors.response.use(
  (response) => response,
  async (error: unknown) => {
    if (!axios.isAxiosError(error) || !error.response) {
      const timedOut =
        axios.isAxiosError(error) && (error.code === 'ECONNABORTED' || error.code === 'ETIMEDOUT');
      const fallback: ApiError = {
        detail: timedOut ? SLOW_MESSAGE : 'Network error. Please check your connection.',
        status_code: 0,
      };
      return Promise.reject(fallback);
    }

    const status = error.response.status;
    const original = error.config as RetriableConfig | undefined;
    const url = original?.url ?? '';

    if (status === 401 && original && !isAuthEntry(url)) {
      if (!original._retried) {
        original._retried = true;
        let token: string | undefined;
        try {
          token = await refreshAccessToken();
        } catch {
          // Refresh failed: fall through to de-authenticate below.
        }
        if (token !== undefined) {
          original.headers['Authorization'] = `Bearer ${token}`;
          // Only the refresh is guarded. A replay failure (409, 500, ...) has already been
          // normalized by this interceptor and must reach the caller as-is, without a logout.
          // A replay that is still 401 re-enters here with `_retried` set and de-authenticates.
          return api(original);
        }
      }
      resetUserClientState();
      useAuthStore.getState().clear();
    }

    const data = await errorBody(error.response.data);
    const validation = status === 422 ? parseValidationDetail(data['detail']) : null;
    const apiError: ApiError = {
      detail:
        typeof data['detail'] === 'string'
          ? data['detail']
          : validation?.message
            ? validation.message
            : status === 504
            ? SLOW_MESSAGE
            : GENERIC_ERROR_DETAIL,
      status_code: status,
      fields: validation && Object.keys(validation.fields).length > 0 ? validation.fields : undefined,
      code: typeof data['code'] === 'string' ? data['code'] : undefined,
      trace_id: typeof data['trace_id'] === 'string' ? data['trace_id'] : undefined,
    };
    return Promise.reject(apiError);
  },
);

export default api;
