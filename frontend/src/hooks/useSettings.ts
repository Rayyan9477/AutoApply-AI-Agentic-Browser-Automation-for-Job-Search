import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import * as settingsService from '@/services/settingsService';
import type { ApplicationAnswers, EEOAnswers, SettingsUpdate } from '@/types/settings';

const SETTINGS_KEY = ['settings'] as const;

/** Fetch current user settings. */
export function useSettings() {
  return useQuery({
    queryKey: [...SETTINGS_KEY, 'current'],
    queryFn: () => settingsService.getSettings(),
  });
}

/** Update user settings. */
export function useUpdateSettings() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (update: SettingsUpdate) => settingsService.updateSettings(update),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: SETTINGS_KEY });
    },
  });
}

/** Fetch LLM provider statuses. */
export function useLLMProviders(enabled = true) {
  return useQuery({
    queryKey: [...SETTINGS_KEY, 'llm-providers'],
    queryFn: () => settingsService.getLLMProviders(),
    enabled,
  });
}

/** The reusable application answer sheet. */
export function useApplicationAnswers() {
  return useQuery({
    queryKey: [...SETTINGS_KEY, 'application-answers'],
    queryFn: () => settingsService.getApplicationAnswers(),
  });
}

export function useUpdateApplicationAnswers() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (answers: ApplicationAnswers) => settingsService.putApplicationAnswers(answers),
    onSuccess: (saved) => {
      queryClient.setQueryData([...SETTINGS_KEY, 'application-answers'], saved);
    },
  });
}

/** The user's EEO self-identification answers. */
export function useEeo() {
  return useQuery({
    queryKey: [...SETTINGS_KEY, 'eeo'],
    queryFn: () => settingsService.getEeo(),
  });
}

export function useUpdateEeo() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (eeo: EEOAnswers) => settingsService.putEeo(eeo),
    onSuccess: (saved) => {
      queryClient.setQueryData([...SETTINGS_KEY, 'eeo'], saved);
    },
  });
}

/** Career-site accounts the agent created for the user. */
export function useSiteAccounts() {
  return useQuery({
    queryKey: [...SETTINGS_KEY, 'site-accounts'],
    queryFn: () => settingsService.listSiteAccounts(),
  });
}

export function useForgetSiteAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (scope: string) => settingsService.forgetSiteAccount(scope),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: [...SETTINGS_KEY, 'site-accounts'] });
    },
  });
}
