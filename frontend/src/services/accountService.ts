import api from './api';
import { exportFilename, saveBlob } from '@/lib/download';

/**
 * Exporting zips every stored file. CloudFront's origin read timeout is 60 s, so a longer client
 * timeout could never take effect in production; stay just under it.
 */
const EXPORT_TIMEOUT_MS = 55_000;

export const EXPORT_TOO_LARGE_MESSAGE =
  'Your export is taking too long to build. Please wait a few minutes before trying again, or contact support if it keeps happening.';

/**
 * Download everything we hold about the signed-in user (GDPR export) as a zip.
 * The endpoint is bearer-gated, so it is fetched as a blob through the api client.
 */
export async function downloadAccountExport(): Promise<string> {
  let data: Blob;
  try {
    ({ data } = await api.get<Blob>('/account/export', {
      responseType: 'blob',
      timeout: EXPORT_TIMEOUT_MS,
    }));
  } catch (err) {
    // A 504 means the edge gave up; retrying at once burns one of the hourly exports for nothing.
    if ((err as { status_code?: number } | null)?.status_code === 504) {
      throw { ...(err as object), detail: EXPORT_TOO_LARGE_MESSAGE };
    }
    throw err;
  }
  const filename = exportFilename();
  saveBlob(data, filename);
  return filename;
}
