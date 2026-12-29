import { useQuery } from '@tanstack/react-query';

import * as appService from '@/services/applicationService';

/** Evidence of the latest live-apply run (null when the application has none). */
export function useRunEvidence(appId: string | undefined, enabled = true) {
  return useQuery({
    queryKey: ['applications', 'run', appId],
    queryFn: () => appService.getRunEvidence(appId!),
    enabled: enabled && !!appId,
    retry: false,
  });
}
