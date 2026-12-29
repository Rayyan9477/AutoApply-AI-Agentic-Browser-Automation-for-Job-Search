import { useQuery, useMutation, useQueryClient, keepPreviousData } from '@tanstack/react-query';
import * as appService from '@/services/applicationService';
import type { ApplicationCreate, ApplicationStatus } from '@/types/application';

const APPS_KEY = ['applications'] as const;

/** Fetch paginated application listings. */
export function useApplications(page = 1, pageSize = 20, status?: string) {
  return useQuery({
    queryKey: [...APPS_KEY, 'list', page, pageSize, status],
    queryFn: () => appService.listApplications(page, pageSize, status),
    placeholderData: keepPreviousData,
  });
}

/** Fetch a single application by ID. */
export function useApplication(appId: string | undefined) {
  return useQuery({
    queryKey: [...APPS_KEY, 'detail', appId],
    queryFn: () => appService.getApplication(appId!),
    enabled: !!appId,
  });
}

/** Create a single application. */
export function useCreateApplication() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (data: ApplicationCreate) => appService.createApplication(data),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: APPS_KEY });
    },
  });
}

/** Approve a pending application. */
export function useApproveApplication() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (appId: string) => appService.approveApplication(appId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: APPS_KEY });
    },
  });
}

/** Approve a set of staged applications together (batch flow). */
export function useBulkApprove() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (ids: string[]) => appService.bulkApprove(ids),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: APPS_KEY });
    },
  });
}

/** Manually move an application to an allowed next status (see `nextStatuses`). */
export function useUpdateStatus() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ appId, status, notes }: { appId: string; status: ApplicationStatus; notes?: string | null }) =>
      appService.updateStatus(appId, status, notes),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: APPS_KEY });
    },
  });
}

/** Save the user's own notes (separate from the system note; no status involved). */
export function useUpdateNotes() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ appId, userNotes }: { appId: string; userNotes: string | null }) =>
      appService.updateNotes(appId, userNotes),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: APPS_KEY });
    },
  });
}

/** Re-queue a failed / simulated / withdrawn application via the retry endpoint. */
export function useRetryApplication() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (appId: string) => appService.retryApplication(appId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: APPS_KEY });
    },
  });
}

/** Generate (or regenerate) the cover letter for an application. */
export function useGenerateCoverLetter() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (appId: string) => appService.generateCoverLetter(appId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: APPS_KEY });
    },
  });
}
