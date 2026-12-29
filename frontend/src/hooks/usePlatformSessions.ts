import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import * as sessionService from '@/services/platformSessionService';
import type { PlatformSessionImport } from '@/types/platformSession';

const SESSIONS_KEY = ['platform-sessions'] as const;

/** Fetch the user's connected platform sessions. */
export function usePlatformSessions() {
  return useQuery({
    queryKey: SESSIONS_KEY,
    queryFn: () => sessionService.listPlatformSessions(),
  });
}

/** Import a platform session from a storage_state. */
export function useImportPlatformSession() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: PlatformSessionImport) => sessionService.importPlatformSession(body),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: SESSIONS_KEY });
    },
  });
}

/** Disconnect (delete) a platform session. */
export function useDisconnectPlatformSession() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (platform: string) => sessionService.deletePlatformSession(platform),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: SESSIONS_KEY });
    },
  });
}
