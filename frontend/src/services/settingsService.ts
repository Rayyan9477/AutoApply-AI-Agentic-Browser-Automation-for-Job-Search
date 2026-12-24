import api from './api';
import type {
  ApplicationAnswers,
  EEOAnswers,
  LLMProviderStatus,
  Settings,
  SettingsUpdate,
  SiteAccount,
} from '@/types/settings';

/** Get the current user settings. */
export async function getSettings(): Promise<Settings> {
  const { data } = await api.get<Settings>('/settings/');
  return data;
}

/** Update user settings. Only provided fields are changed. */
export async function updateSettings(update: SettingsUpdate): Promise<Settings> {
  const { data } = await api.put<Settings>('/settings/', update);
  return data;
}

/** List configured LLM providers and their status. */
export async function getLLMProviders(): Promise<LLMProviderStatus[]> {
  const { data } = await api.get<LLMProviderStatus[]>('/settings/llm-providers');
  return data;
}

/** The reusable application answer sheet. */
export async function getApplicationAnswers(): Promise<ApplicationAnswers> {
  const { data } = await api.get<ApplicationAnswers>('/settings/application-answers');
  return data;
}

export async function putApplicationAnswers(answers: ApplicationAnswers): Promise<ApplicationAnswers> {
  const { data } = await api.put<ApplicationAnswers>('/settings/application-answers', answers);
  return data;
}

/** The user's own EEO self-identification answers (unanswered = "decline"). */
export async function getEeo(): Promise<EEOAnswers> {
  const { data } = await api.get<EEOAnswers>('/settings/eeo');
  return data;
}

export async function putEeo(eeo: EEOAnswers): Promise<EEOAnswers> {
  const { data } = await api.put<EEOAnswers>('/settings/eeo', eeo);
  return data;
}

/** Career-site accounts the agent created for the user (never carries passwords). */
export async function listSiteAccounts(): Promise<SiteAccount[]> {
  const { data } = await api.get<SiteAccount[]>('/settings/site-accounts');
  return data;
}

/** Reveal one vaulted password after re-entering the AutoApply password. Never cached. */
export async function revealSiteAccount(scope: string, currentPassword: string): Promise<string> {
  const { data } = await api.post<{ password: string }>(
    `/settings/site-accounts/${encodeURIComponent(scope)}/reveal`,
    { current_password: currentPassword },
  );
  return data.password;
}

export async function forgetSiteAccount(scope: string): Promise<void> {
  await api.delete(`/settings/site-accounts/${encodeURIComponent(scope)}`);
}
