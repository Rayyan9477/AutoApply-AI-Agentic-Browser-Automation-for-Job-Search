import { useCallback, useEffect, useRef } from 'react';
import { useQueryClient } from '@tanstack/react-query';

import type { WSMessage } from '@/hooks/useWebSocket';
import { interventionToast, parseIntervention } from '@/lib/interventions';
import { useAppStore } from '@/store/useAppStore';

/** At most one refetch of the application queries per window, however fast progress events arrive. */
export const PROGRESS_REFETCH_MS = 2000;

/**
 * Returns a stable handler for real-time WebSocket frames. Pass it to `useWebSocket`'s `onMessage`
 * so every frame is handled (the `lastMessage` state keeps only the last of several frames that
 * arrive back to back). `application_progress` refreshes the cached application queries
 * (throttled: leading plus one trailing refetch per window), `intervention_required` queues a
 * request for the user and `intervention_resolved` removes it again.
 */
export function useApplicationEventHandler(): (message: WSMessage) => void {
  const queryClient = useQueryClient();
  const lastRun = useRef(0);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(
    () => () => {
      if (timer.current) clearTimeout(timer.current);
    },
    [],
  );

  return useCallback(
    (message: WSMessage) => {
      const refetch = () => {
        lastRun.current = Date.now();
        void queryClient.invalidateQueries({ queryKey: ['applications'] });
      };
      if (message.type === 'application_progress') {
        const wait = PROGRESS_REFETCH_MS - (Date.now() - lastRun.current);
        if (wait <= 0) {
          refetch();
        } else if (!timer.current) {
          timer.current = setTimeout(() => {
            timer.current = null;
            refetch();
          }, wait);
        }
      } else if (message.type === 'intervention_required') {
        const iv = parseIntervention(message.payload);
        if (!iv) return;
        useAppStore.getState().upsertIntervention(iv);
        useAppStore.getState().showNotification(interventionToast(iv.kind), 'warning');
      } else if (message.type === 'intervention_resolved') {
        const id = message.payload['request_id'];
        if (typeof id === 'string') useAppStore.getState().removeIntervention(id);
        refetch();
        // Cancel first: invalidate alone joins a first fetch that has no data yet, and that stale
        // response would put the resolved request back in the queue.
        const key = ['interventions', 'pending'];
        void queryClient
          .cancelQueries({ queryKey: key })
          .then(() => queryClient.invalidateQueries({ queryKey: key }));
      }
    },
    [queryClient],
  );
}

/**
 * Convenience wrapper that feeds the latest message to the handler. Prefer
 * {@link useApplicationEventHandler} with `onMessage`: this one can miss frames that arrive in
 * the same render.
 */
export function useApplicationEvents(lastMessage: WSMessage | null): void {
  const handle = useApplicationEventHandler();
  useEffect(() => {
    if (lastMessage) handle(lastMessage);
  }, [lastMessage, handle]);
}
