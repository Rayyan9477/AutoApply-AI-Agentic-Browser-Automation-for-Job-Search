import { listResumes } from '@/services/resumeService';
import type { User } from '@/types/auth';

const KEY_PREFIX = 'autoapply.onboarded.';

/** True once this browser has shown the user the onboarding flow (or they already have a résumé). */
export function hasOnboarded(userId: string): boolean {
  try {
    return localStorage.getItem(KEY_PREFIX + userId) === '1';
  } catch {
    return true; // storage unavailable: never nag
  }
}

/** Remember that onboarding was shown, so later sign-ins go straight to the app. */
export function markOnboarded(userId: string): void {
  try {
    localStorage.setItem(KEY_PREFIX + userId, '1');
  } catch {
    /* storage unavailable: nothing to remember */
  }
}

/**
 * A same-origin path to return to after sign-in, or null. Rejects anything that is not a plain
 * absolute path (protocol-relative `//host`, full URLs) and the auth screens themselves.
 */
export function safeReturnPath(from: unknown): string | null {
  if (typeof from !== 'string' || !from.startsWith('/') || from.startsWith('//') || from.includes('\\')) return null;
  if (/^\/(login|register|forgot-password|reset-password|verify-email)(\/|\?|#|$)/.test(from)) return null;
  return from;
}

/**
 * Where to send a user who just signed in. A brand-new user (never onboarded in this browser and
 * no résumé yet) lands on /onboarding; everyone else returns to the page they asked for, or the
 * dashboard. Must run with the access token already set so the résumé lookup is authorised.
 */
export async function postLoginDestination(user: Pick<User, 'id'>, from?: unknown): Promise<string> {
  const back = safeReturnPath(from) ?? '/dashboard';
  if (hasOnboarded(user.id)) return back;
  try {
    const { items } = await listResumes();
    if (items.length === 0) return '/onboarding';
  } catch {
    return back; // cannot tell: do not block sign-in on it
  }
  markOnboarded(user.id); // already has a résumé (e.g. signing in on a new device)
  return back;
}

let pendingDestination: string | null = null;

/**
 * Record where a just-signed-in user is headed. LoginPage stores the auth state before it navigates,
 * and the PublicOnly guard on /login reacts to that state change first; without this it would send
 * everyone to /dashboard and override the onboarding / return-to destination.
 */
export function setPostLoginDestination(path: string): void {
  pendingDestination = path;
}

export function peekPostLoginDestination(): string | null {
  return pendingDestination;
}

export function clearPostLoginDestination(): void {
  pendingDestination = null;
}
