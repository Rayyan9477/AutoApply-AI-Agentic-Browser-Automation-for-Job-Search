import type { StorageState } from '@/types/platformSession';

export type StorageStateParse = { ok: true; value: StorageState } | { ok: false; error: string };

/**
 * Validate a pasted/uploaded Playwright `storage_state.json` before it is sent to the backend.
 * Mirrors the backend `PlatformSessionImport` check: a JSON object with a non-empty `cookies` list.
 */
export function parseStorageState(text: string): StorageStateParse {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return { ok: false, error: "That isn't valid JSON. Paste the full contents of the session file." };
  }
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    return { ok: false, error: 'The session file must be a JSON object.' };
  }
  const cookies = (parsed as Record<string, unknown>)['cookies'];
  if (!Array.isArray(cookies) || cookies.length === 0) {
    return { ok: false, error: 'The session file must include a non-empty "cookies" list. Export it again while logged in.' };
  }
  return { ok: true, value: parsed as StorageState };
}

/** Read a picked file as text (FileReader, so it also works where `Blob.text()` is missing). */
export function readFileText(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(typeof reader.result === 'string' ? reader.result : '');
    reader.onerror = () => reject(reader.error ?? new Error('Could not read the file'));
    reader.readAsText(file);
  });
}
