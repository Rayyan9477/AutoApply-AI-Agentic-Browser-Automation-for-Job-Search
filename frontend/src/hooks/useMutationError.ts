import { useCallback } from 'react';
import { useQueryClient } from '@tanstack/react-query';

import { FEATURES_KEY } from '@/hooks/useFeatures';
import { budgetExceededMessage, isBudgetExceeded, isLiveApplyDisabled, LIVE_APPLY_DISABLED_MESSAGE } from '@/lib/errors';
import { useAppStore } from '@/store/useAppStore';

/**
 * Returns a mutation `onError` handler. A monthly-LLM-budget 402 shows the server's explanation
 * (it names the reset date) and refreshes the budget pill; a 409 LIVE_APPLY_DISABLED explains
 * the manual flow and refetches the feature flags; anything else shows `fallback`.
 */
export function useMutationError() {
  const notify = useAppStore((s) => s.showNotification);
  const qc = useQueryClient();
  return useCallback(
    (err: unknown, fallback: string) => {
      if (isBudgetExceeded(err)) {
        notify(budgetExceededMessage(err), 'error');
        void qc.invalidateQueries({ queryKey: ['analytics', 'llm-budget'] });
        return;
      }
      if (isLiveApplyDisabled(err)) {
        notify(LIVE_APPLY_DISABLED_MESSAGE, 'warning');
        void qc.invalidateQueries({ queryKey: FEATURES_KEY });
        return;
      }
      notify(fallback, 'error');
    },
    [notify, qc],
  );
}
