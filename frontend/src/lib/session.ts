import type { QueryClient } from '@tanstack/react-query';

import queryClient from '@/lib/queryClient';
import { useAppStore } from '@/store/useAppStore';

/**
 * Drop every piece of per-user client state on sign-out, de-authentication or account deletion:
 * the server cache plus per-user UI slices (a running board search, a pending CAPTCHA/2FA
 * prompt). Without this, the next user on a shared browser could see the previous user's state.
 * The global toast is kept so a "signed out" message can still be shown.
 */
export function resetUserClientState(client: QueryClient = queryClient): void {
  client.clear();
  const app = useAppStore.getState();
  app.clearBoardSearch();
  app.clearIntervention();
}
