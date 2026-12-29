import { useCallback, useEffect } from 'react';
import { useQueryClient } from '@tanstack/react-query';

import type { WSMessage } from '@/hooks/useWebSocket';
import { getSearchStatus } from '@/services/jobService';
import { useAppStore } from '@/store/useAppStore';
import type { BoardResult, BoardStatus } from '@/types/job';

/** First status check; the backend budget can be longer (serial boards), so it keeps polling. */
const SAFEGUARD_MS = 125_000;
const POLL_MS = 30_000;

const JOBS_KEY = ['jobs'] as const;

interface ProgressPayload {
  search_id: string;
  platform: string;
  status: BoardStatus;
  count?: number;
  error?: string | null;
}

interface CompletePayload {
  search_id: string;
  total: number;
  warnings?: string[];
  boards?: Record<string, BoardResult>;
}

/**
 * Returns a WebSocket `onMessage` subscriber for background board-search events:
 * `job_search_progress` updates one chip, `job_search_complete` merges the full per-board
 * summary (so a lost progress frame is recovered) and shows a single toast. Both refresh the
 * cached job lists, since boards persist their listings as they finish.
 */
export function useJobSearchEvents(): (message: WSMessage) => void {
  const queryClient = useQueryClient();
  return useCallback(
    (message: WSMessage) => {
      if (message.type === 'job_search_progress') {
        const p = message.payload as unknown as ProgressPayload;
        useAppStore.getState().applyBoardProgress(p.search_id, p.platform, p.status, p.count, p.error);
        void queryClient.invalidateQueries({ queryKey: JOBS_KEY });
      } else if (message.type === 'job_search_complete') {
        const p = message.payload as unknown as CompletePayload;
        const store = useAppStore.getState();
        if (store.boardSearch?.searchId === p.search_id) {
          if (p.boards && Object.keys(p.boards).length > 0) store.setBoardSearch(p.search_id, p.boards);
          const warnings = p.warnings ?? [];
          store.showNotification(
            warnings.length > 0
              ? `Board search finished: ${p.total} new roles. Some sources couldn't be searched: ${warnings.join('; ')}`
              : `Board search finished: ${p.total} new roles`,
            warnings.length > 0 ? 'info' : 'success',
          );
        }
        void queryClient.invalidateQueries({ queryKey: JOBS_KEY });
      }
    },
    [queryClient],
  );
}

/**
 * Safeguard for a lost WebSocket: once a search has had `SAFEGUARD_MS` to finish, recover its
 * state from the status endpoint. A search the backend still reports as `running` is left
 * alone and re-polled every `POLL_MS`; only a failed lookup or a terminal status marks the
 * boards still pending as failed.
 */
export function useBoardSearchSafeguard(): void {
  const queryClient = useQueryClient();
  const searchId = useAppStore((s) => s.boardSearch?.searchId);
  const hasPending = useAppStore((s) =>
    Object.values(s.boardSearch?.boards ?? {}).some((b) => b.status === 'pending'),
  );

  useEffect(() => {
    if (!searchId || !hasPending) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    const check = async () => {
      let running = false;
      try {
        const status = await getSearchStatus(searchId);
        if (cancelled) return;
        if (useAppStore.getState().boardSearch?.searchId === searchId) {
          useAppStore.getState().setBoardSearch(searchId, status.boards);
        }
        running = status.status === 'running';
      } catch {
        // Unknown/expired search or no Redis: fall through to marking it failed.
      }
      if (cancelled) return;
      if (running) {
        timer = setTimeout(() => void check(), POLL_MS);
        return;
      }
      const current = useAppStore.getState().boardSearch;
      if (current?.searchId === searchId) {
        for (const [name, board] of Object.entries(current.boards)) {
          if (board.status === 'pending') {
            useAppStore
              .getState()
              .applyBoardProgress(searchId, name, 'failed', 0, `${name}: no response`);
          }
        }
      }
      void queryClient.invalidateQueries({ queryKey: JOBS_KEY });
    };
    timer = setTimeout(() => void check(), SAFEGUARD_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [searchId, hasPending, queryClient]);
}
