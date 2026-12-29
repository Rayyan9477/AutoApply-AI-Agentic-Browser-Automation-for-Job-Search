import { useEffect, useRef } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import * as appService from '@/services/applicationService';
import { errorDetail } from '@/lib/errors';
import { useAppStore } from '@/store/useAppStore';
import type {
  InterventionAction,
  InterventionRequest,
  InterventionResponseBody,
} from '@/types/application';

const PENDING_KEY = ['interventions', 'pending'] as const;

type PendingCache = { items: InterventionRequest[]; startedAt: number };

/**
 * Loads the pending interventions into the store (GET `/applications/interventions/pending`) so a
 * reload or WebSocket reconnect never loses a request the worker is still waiting on. Mount once
 * (the global modal does). `wsConnected` re-runs the fetch after a reconnect.
 */
export function usePendingInterventions(enabled = true): void {
  const wsConnected = useAppStore((s) => s.wsConnected);
  const query = useQuery({
    queryKey: PENDING_KEY,
    queryFn: async () => {
      const startedAt = Date.now();
      return { items: await appService.listPendingInterventions(), startedAt };
    },
    enabled,
    retry: false,
    staleTime: 0,
    refetchOnWindowFocus: true,
  });
  const { data, refetch } = query;
  // A fresh list is authoritative: it adds new requests and removes ones resolved elsewhere.
  useEffect(() => {
    if (data) useAppStore.getState().syncInterventions(data.items, data.startedAt);
  }, [data]);
  // A (re)connect may follow missed frames, so ask the server again.
  const first = useRef(true);
  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    if (enabled && wsConnected) void refetch();
  }, [wsConnected, enabled, refetch]);
}

/** Send the user's answer/approval/rejection/dismissal for one request. */
export function useRespondToIntervention() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ appId, body }: { appId: string; body: InterventionResponseBody }) =>
      appService.respondToIntervention(appId, body),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ['applications'] });
    },
  });
}

const GONE = new Set([404, 409]);

/**
 * Responder for one request: sends the action, then drops the request from the queue. A 404 (it
 * expired) or 409 (the application is no longer applying) also drops it, with an explanation,
 * because the worker is no longer waiting for an answer.
 */
export function useInterventionResponder(iv: InterventionRequest) {
  const respond = useRespondToIntervention();
  const queryClient = useQueryClient();
  const forget = () => {
    useAppStore.getState().removeIntervention(iv.request_id);
    queryClient.setQueryData<PendingCache>(PENDING_KEY, (old) =>
      old ? { ...old, items: old.items.filter((x) => x.request_id !== iv.request_id) } : old,
    );
  };
  const notify = useAppStore((s) => s.showNotification);
  const send = (
    action: InterventionAction,
    opts: { answer?: string; successMessage?: string; onDone?: () => void } = {},
  ) => {
    const body: InterventionResponseBody = { request_id: iv.request_id, action };
    if (opts.answer !== undefined) body.answer = opts.answer;
    respond.mutate(
      { appId: iv.application_id, body },
      {
        onSuccess: () => {
          forget();
          if (opts.successMessage) notify(opts.successMessage, 'success');
          opts.onDone?.();
        },
        onError: (err) => {
          const status = (err as { status_code?: number } | null)?.status_code ?? 0;
          if (GONE.has(status)) {
            forget();
            notify(
              status === 404
                ? 'That request has expired. The application moved on without it.'
                : 'That application is no longer waiting for you.',
              'warning',
            );
            opts.onDone?.();
          } else {
            // Keep the request so the user can retry: the worker is still waiting for it.
            notify(
              errorDetail(
                err,
                action === 'dismiss' ? 'Could not dismiss this request. Try again.' : 'Could not deliver your response. Try again.',
              ),
              'error',
            );
          }
        },
      },
    );
  };
  return { send, isPending: respond.isPending };
}
