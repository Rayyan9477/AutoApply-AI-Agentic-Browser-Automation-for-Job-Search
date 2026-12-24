import api from './api';
import type { Features } from '@/types/features';

/** Fetch the public server capability flags. */
export async function getFeatures(): Promise<Features> {
  const { data } = await api.get<Features>('/meta/features');
  return data;
}
