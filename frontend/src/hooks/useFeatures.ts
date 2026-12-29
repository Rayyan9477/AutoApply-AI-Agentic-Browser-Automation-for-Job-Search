import { useContext } from 'react';
import { QueryClient, QueryClientContext, useQuery } from '@tanstack/react-query';
import * as metaService from '@/services/metaService';
import { DEFAULT_FEATURES } from '@/lib/features';
import type { Features } from '@/types/features';

export const FEATURES_KEY = ['meta', 'features'] as const;

const NO_PROVIDER_CLIENT = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});

/** Server capability flags; falls back to fail-closed defaults while loading or on error. */
export function useFeatures(): {
  features: Features;
  isLoaded: boolean;
  isError: boolean;
  refetch: () => void;
} {
  const contextClient = useContext(QueryClientContext);
  const hasProvider = Boolean(contextClient);
  const query = useQuery(
    {
      queryKey: FEATURES_KEY,
      queryFn: () => metaService.getFeatures(),
      staleTime: 60_000,
      retry: 1,
      enabled: hasProvider,
    },
    contextClient ?? NO_PROVIDER_CLIENT,
  );
  return {
    features: query.data ? { ...DEFAULT_FEATURES, ...query.data } : DEFAULT_FEATURES,
    isLoaded: hasProvider && query.isSuccess,
    isError: hasProvider && query.isError,
    refetch: () => void query.refetch(),
  };
}
