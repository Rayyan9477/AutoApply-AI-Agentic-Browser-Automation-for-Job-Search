import { create } from 'zustand';

import type { InterventionRequest } from '@/types/application';
import type { BoardResult, BoardStatus } from '@/types/job';

interface Notification {
  id: string;
  message: string;
  severity: 'success' | 'error' | 'warning' | 'info';
}

/** Kept for callers that imported the old name; a pending request is an `InterventionRequest`. */
export type PendingIntervention = InterventionRequest;

/** A background board search: per-platform state, keyed by the backend `search_id`. */
export interface BoardSearch {
  searchId: string;
  boards: Record<string, BoardResult>;
}

/** When each request reached the browser (WebSocket or fetch); used to reconcile with the server list. */
const receivedAt = new WeakMap<InterventionRequest, number>();

interface AppStoreState {
  /** Active notification for the global toaster. */
  notification: Notification | null;
  /** Whether the backend WebSocket is connected. */
  wsConnected: boolean;
  /** Pending human-in-the-loop requests, oldest first (several applications may wait at once). */
  interventions: InterventionRequest[];
  /** The latest background board search (survives navigation), or null. */
  boardSearch: BoardSearch | null;

  showNotification: (message: string, severity?: Notification['severity']) => void;
  clearNotification: () => void;
  setWsConnected: (connected: boolean) => void;
  /** Add a request, or replace the one with the same `request_id`. */
  upsertIntervention: (iv: InterventionRequest) => void;
  /** Add the server's pending list without dropping ones that arrived over the socket meanwhile. */
  mergeInterventions: (list: InterventionRequest[]) => void;
  /**
   * Treat a fetched pending list as authoritative: replace the queue with it, keeping only
   * requests that reached us over the WebSocket after the fetch began (the server may not
   * have known about them yet). Requests that were resolved elsewhere disappear.
   */
  syncInterventions: (list: InterventionRequest[], fetchStartedAt: number) => void;
  removeIntervention: (requestId: string) => void;
  /** Drop requests whose `expires_at` has passed. */
  pruneExpiredInterventions: (now?: number) => void;
  /** Drop every request (sign-out). */
  clearIntervention: () => void;
  setBoardSearch: (searchId: string, boards: Record<string, BoardResult>) => void;
  /** Update one board; ignored when `searchId` is not the current search. */
  applyBoardProgress: (
    searchId: string,
    platform: string,
    status: BoardStatus,
    count?: number,
    error?: string | null,
  ) => void;
  clearBoardSearch: () => void;
}

export const useAppStore = create<AppStoreState>((set) => ({
  notification: null,
  wsConnected: false,
  interventions: [],
  boardSearch: null,

  showNotification: (message, severity = 'info') =>
    set({
      notification: {
        id: crypto.randomUUID(),
        message,
        severity,
      },
    }),

  clearNotification: () => set({ notification: null }),
  setWsConnected: (connected) => set({ wsConnected: connected }),
  upsertIntervention: (iv) => {
    receivedAt.set(iv, Date.now());
    set((s) => ({
      interventions: s.interventions.some((x) => x.request_id === iv.request_id)
        ? s.interventions.map((x) => (x.request_id === iv.request_id ? iv : x))
        : [...s.interventions, iv],
    }));
  },
  mergeInterventions: (list) =>
    set((s) => {
      const have = new Set(s.interventions.map((x) => x.request_id));
      const fresh = list.filter((x) => !have.has(x.request_id));
      for (const x of fresh) receivedAt.set(x, Date.now());
      return fresh.length === 0 ? s : { interventions: [...s.interventions, ...fresh] };
    }),
  syncInterventions: (list, fetchStartedAt) =>
    set((s) => {
      const server = new Set(list.map((x) => x.request_id));
      for (const x of list) receivedAt.set(x, Date.now());
      // Untracked entries (never seen through the actions above) are treated as new.
      const late = s.interventions.filter(
        (x) => !server.has(x.request_id) && (receivedAt.get(x) ?? Infinity) > fetchStartedAt,
      );
      return { interventions: [...list, ...late] };
    }),
  removeIntervention: (requestId) =>
    set((s) =>
      s.interventions.some((x) => x.request_id === requestId)
        ? { interventions: s.interventions.filter((x) => x.request_id !== requestId) }
        : s,
    ),
  pruneExpiredInterventions: (now = Date.now()) =>
    set((s) => {
      const live = s.interventions.filter((x) => {
        const t = Date.parse(x.expires_at);
        return Number.isNaN(t) || t > now;
      });
      return live.length === s.interventions.length ? s : { interventions: live };
    }),
  clearIntervention: () => set({ interventions: [] }),
  setBoardSearch: (searchId, boards) => set({ boardSearch: { searchId, boards } }),
  applyBoardProgress: (searchId, platform, status, count, error) =>
    set((s) =>
      s.boardSearch && s.boardSearch.searchId === searchId
        ? {
            boardSearch: {
              searchId,
              boards: { ...s.boardSearch.boards, [platform]: { status, count, error } },
            },
          }
        : s,
    ),
  clearBoardSearch: () => set({ boardSearch: null }),
}));
